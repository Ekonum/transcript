"""Stockage des vidéos compressées, hors du serveur.

Le serveur n'a ni la place ni la vocation de garder des vidéos : 47 Go
libres sur le VPS, 95 Mo par heure de réunion. Elles vont dans un **Drive
partagé dédié**, dont le seul membre est un compte de service. Personne ne
le voit dans son Drive ; transcript est la seule porte d'entrée.

Deux partis pris :

**Le serveur relaie, il ne garde rien.** L'envoi arrive par morceaux de
16 Mio et repart aussitôt vers Drive par une session d'envoi reprenable ;
la lecture est un flux, plage par plage. Aucun fichier ne touche le disque,
et la mémoire ne voit jamais plus d'un morceau.

**Une interface étroite**, parce que ce stockage est provisoire : GCS le
remplacera (voir docs/BACKLOG.md), et Odoo saura alors lire les mêmes
fichiers. Ouvrir un envoi, envoyer un morceau, lire une plage, supprimer —
rien d'autre ne doit dépendre de Drive.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Callable, Iterator

log = logging.getLogger("ekovideo.web")

UA = "transcript-stockage/1.0"
PORTEE = "https://www.googleapis.com/auth/drive"
ENVOI_URL = "https://www.googleapis.com/upload/drive/v3/files"
FICHIERS_URL = "https://www.googleapis.com/drive/v3/files"

# Drive exige des morceaux multiples de 256 Kio (sauf le dernier). 16 Mio
# passe sous la limite de corps de Cloudflare et reste modeste pour un
# conteneur à 256 Mo.
MORCEAU = 16 * 1024 * 1024


class StockageIndisponible(RuntimeError):
    """Le stockage vidéo n'est pas configuré ou ne répond pas."""


@dataclass(frozen=True, slots=True)
class UploadProgress:
    """Total bytes accepted by storage; the final receipt also identifies the file."""

    offset: int
    file_id: str | None = None


@dataclass(slots=True)
class Plage:
    """Une réponse de lecture : statut, en-têtes à relayer, et le flux."""

    statut: int
    entetes: dict[str, str]
    flux: Iterator[bytes]

    @property
    def file_size(self) -> int | None:
        """Recover the full object size from a normal media read, without an extra request."""
        headers = {key.lower(): value.strip() for key, value in self.entetes.items()}
        length = headers.get("content-length")
        if self.statut == 200 and "content-range" not in headers:
            if not length or not re.fullmatch(r"[0-9]{1,19}", length):
                return None
            size = int(length)
        elif self.statut == 206:
            match = re.fullmatch(r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})",
                                 headers.get("content-range", ""), re.IGNORECASE)
            if not match:
                return None
            start, end, size = map(int, match.groups())
            if not start <= end < size or (length is not None and length != str(end - start + 1)):
                return None
        else:
            return None
        return size if 0 < size < 2**63 else None


class DriveStockage:
    """Drive partagé, piloté par un compte de service."""

    def __init__(
        self,
        jeton: Callable[[], str],
        dossier_id: str,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        """``jeton`` rend un jeton d'accès Drive valide : c'est
        ``identite.IdentiteGoogle``, qui le renouvelle seul. Le stockage
        n'a pas à savoir comment le serveur prouve qui il est."""
        if jeton is None or not dossier_id:
            raise StockageIndisponible("Stockage vidéo non configuré.")
        self._jeton_acces = jeton
        self._dossier = dossier_id
        self._ouvrir = opener or (lambda req, timeout=120: urllib.request.urlopen(req, timeout=timeout))

    # -- plomberie HTTP ----------------------------------------------------

    def _requete(
        self,
        methode: str,
        url: str,
        *,
        corps: bytes | None = None,
        type_: str = "",
        entetes: dict[str, str] | None = None,
        auth: bool = True,
    ) -> Any:
        requete = urllib.request.Request(url, data=corps, method=methode)
        requete.add_header("User-Agent", UA)
        if type_:
            requete.add_header("Content-Type", type_)
        if auth:
            try:
                jeton = self._jeton_acces()
            except RuntimeError as exc:
                # Un refus d'identité (pool, condition, JWKS périmé) est,
                # pour qui envoie ou lit une vidéo, un stockage indisponible
                # — avec le motif de Google, pour qu'on sache quoi réparer.
                raise StockageIndisponible(str(exc)) from exc
            requete.add_header("Authorization", f"Bearer {jeton}")
        for cle, valeur in (entetes or {}).items():
            requete.add_header(cle, valeur)
        try:
            return self._ouvrir(requete, timeout=120)
        except urllib.error.HTTPError as exc:
            # 308 n'est pas une erreur : c'est « morceau reçu, continue ».
            if exc.code == 308:
                return exc
            raise StockageIndisponible(
                f"Google Drive a refusé {methode} ({exc.code})."
            ) from exc
        except urllib.error.URLError as exc:
            raise StockageIndisponible(f"Google Drive injoignable : {exc.reason}.") from exc

    # -- l'interface ---------------------------------------------------------

    def ouvrir_envoi(self, nom: str, taille: int, type_: str = "video/mp4") -> str:
        """Ouvre une session d'envoi reprenable ; rend son adresse.

        L'adresse vaut autorisation d'écrire *ce* fichier : elle reste
        côté serveur, le navigateur ne la voit jamais.
        """
        metadonnees = json.dumps({"name": nom, "parents": [self._dossier]}).encode()
        reponse = self._requete(
            "POST",
            f"{ENVOI_URL}?uploadType=resumable&supportsAllDrives=true&fields=id,size",
            corps=metadonnees,
            type_="application/json; charset=UTF-8",
            entetes={
                "X-Upload-Content-Type": type_,
                "X-Upload-Content-Length": str(int(taille)),
            },
        )
        with reponse:
            session = reponse.headers.get("Location", "")
        if not session:
            raise StockageIndisponible("Drive n'a pas ouvert de session d'envoi.")
        return session

    def envoyer_morceau(
        self, session: str, debut: int, octets: bytes, total: int
    ) -> str | None:
        """Relaie un morceau. Rend l'identifiant du fichier une fois le
        dernier morceau reçu, ``None`` tant qu'il en manque."""
        return self.upload_chunk(session, debut, octets, total).file_id

    def upload_chunk(self, session: str, start: int, data: bytes, total: int) -> UploadProgress:
        end = start + len(data) - 1
        return self._upload_receipt(session, data, f"bytes {start}-{end}/{total}", total)

    def upload_progress(self, session: str, total: int) -> UploadProgress:
        """Ask Drive what survived an interrupted request, including a lost final response."""
        return self._upload_receipt(session, b"", f"bytes */{total}", total)

    def _upload_receipt(self, session: str, data: bytes, content_range: str, total: int) -> UploadProgress:
        try:
            with self._requete("PUT", session, corps=data, entetes={"Content-Range": content_range},
                               auth=False) as response:
                status = response.status
                if status == 308:
                    accepted = response.headers.get("Range")
                    if accepted is None:
                        return UploadProgress(0)
                    match = re.fullmatch(r"bytes=0-([0-9]{1,19})", accepted.strip(), re.IGNORECASE)
                    if not match or int(match[1]) + 1 >= total:
                        raise StockageIndisponible("Plage d’envoi Drive incohérente.")
                    return UploadProgress(int(match[1]) + 1)
                if status not in (200, 201):
                    raise StockageIndisponible(f"Réponse d’envoi Drive inattendue ({status}).")
                metadata = json.load(response)
            if not isinstance(metadata, dict) or not isinstance(metadata.get("id"), str) or not metadata["id"]:
                raise StockageIndisponible("Drive n’a pas confirmé le fichier enregistré.")
            file_id = metadata["id"]
            if not data and "size" not in metadata:
                # Older sessions did not request size. A status probe can
                # finalize an upload locally, so verify its length first.
                url = f"{FICHIERS_URL}/{urllib.parse.quote(file_id, safe='')}?supportsAllDrives=true&fields=size"
                with self._requete("GET", url) as response:
                    size_metadata = json.load(response)
                if not isinstance(size_metadata, dict) or "size" not in size_metadata:
                    raise StockageIndisponible("Drive n’a pas confirmé la taille du fichier.")
                metadata["size"] = size_metadata["size"]
        except (OSError, HTTPException, ValueError) as exc:
            raise StockageIndisponible("Accusé de réception Drive illisible.") from exc
        if "size" in metadata and str(metadata["size"]) != str(total):
            raise StockageIndisponible("La taille du fichier enregistré ne correspond pas à l’envoi.")
        return UploadProgress(total, file_id)

    def lire(self, fichier_id: str, plage: str = "") -> Plage:
        """Flux d'une plage du fichier — le lecteur vidéo demande des
        plages pour se déplacer dans la réunion sans tout télécharger."""
        reponse = self._requete(
            "GET",
            f"{FICHIERS_URL}/{urllib.parse.quote(fichier_id)}?alt=media&supportsAllDrives=true",
            entetes={"Range": plage} if plage else None,
        )
        statut = getattr(reponse, "status", 200)
        entetes = {
            cle: reponse.headers[cle]
            for cle in ("Content-Type", "Content-Length", "Content-Range")
            if reponse.headers.get(cle)
        }
        entetes["Accept-Ranges"] = "bytes"

        def flux() -> Iterator[bytes]:
            with reponse:
                while True:
                    bloc = reponse.read(1024 * 1024)
                    if not bloc:
                        return
                    yield bloc

        return Plage(statut=statut, entetes=entetes, flux=flux())

    def copy_from(self, file_id: str, name: str) -> dict[str, Any]:
        """Copie un fichier du Drive de quelqu'un dans le stockage, sans
        qu'un octet passe par le serveur : Google copie chez lui. Le compte
        de service doit avoir été autorisé à lire le fichier."""
        reponse = self._requete(
            "POST",
            f"{FICHIERS_URL}/{urllib.parse.quote(file_id)}/copy?"
            + urllib.parse.urlencode({"supportsAllDrives": "true", "fields": "id,size,md5Checksum"}),
            corps=json.dumps({"name": name, "parents": [self._dossier]}).encode(),
            type_="application/json; charset=UTF-8",
        )
        with reponse:
            return json.loads(reponse.read().decode("utf-8") or "{}")

    def supprimer(self, fichier_id: str) -> None:
        """Suppression définitive — le Drive partagé n'a pas de corbeille
        à vider après coup : c'est la corbeille de transcript qui en tient
        lieu."""
        try:
            self._requete(
                "DELETE",
                f"{FICHIERS_URL}/{urllib.parse.quote(fichier_id)}?supportsAllDrives=true",
            ).close()
        except StockageIndisponible as exc:
            # Un fichier déjà absent ne doit pas empêcher de purger la
            # réunion ; le reste se journalise pour qu'on le voie.
            if "(404)" not in str(exc):
                raise
