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

Drive reçoit les dépôts ordinaires. Le pilote copie les vidéos validées
sur Cloud Storage et conserve les originaux. Une référence Drive reste
opaque. Une référence Cloud Storage ``gsv:`` contient la génération et le
nom d’objet. Le lecteur accepte aussi les anciennes références ``gs:``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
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
PORTEE_GCS = "https://www.googleapis.com/auth/devstorage.read_write"
GCS_ENVOI_URL = "https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o"
GCS_OBJETS_URL = "https://storage.googleapis.com/storage/v1/b/{bucket}/o"
# Devant le nom d'un objet GCS dans ``jobs.video_file_id`` : un identifiant
# Drive n'a jamais de deux-points.
PREFIXE_GCS = "gs:"  # Existing name-only references.
VERSIONED_GCS = "gsv:"  # Early pilot references only recorded the generation.
BUCKET_GCS = "gsb:"


def is_gcs_reference(value: str) -> bool:
    return value.startswith((PREFIXE_GCS, VERSIONED_GCS, BUCKET_GCS))

# Drive exige des morceaux multiples de 256 Kio (sauf le dernier). 16 Mio
# passe sous la limite de corps de Cloudflare et reste modeste pour un
# conteneur à 256 Mo.
MORCEAU = 16 * 1024 * 1024


class StockageIndisponible(RuntimeError):
    """Le stockage vidéo n'est pas configuré ou ne répond pas."""


class PurgeOutcomeUnknown(StockageIndisponible):
    """A Drive removal may have happened. Confirm it before allowing a restore."""


class ArchiveRetentionPending(StockageIndisponible):
    """The pilot cannot confirm permanent removal under its reader/creator grants."""


class ArchiveExcluded(StockageIndisponible):
    """Drive metadata does not qualify this reference for the archive pilot."""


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


class _ClientGoogle:
    """La plomberie HTTP commune à Drive et à Cloud Storage."""

    NOM = "Google"

    def __init__(self, jeton: Callable[[], str], opener: Callable[..., Any] | None) -> None:
        """``jeton`` rend un jeton d'accès valide : c'est
        ``identite.IdentiteGoogle``, qui le renouvelle seul. Le stockage
        n'a pas à savoir comment le serveur prouve qui il est."""
        self._jeton_acces = jeton
        self._ouvrir = opener or (lambda req, timeout=120: urllib.request.urlopen(req, timeout=timeout))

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
                f"{self.NOM} a refusé {methode} ({exc.code})."
            ) from exc
        except urllib.error.URLError as exc:
            raise StockageIndisponible(f"{self.NOM} injoignable : {exc.reason}.") from exc

    @staticmethod
    def _flux(reponse) -> Iterator[bytes]:
        with reponse:
            while True:
                bloc = reponse.read(1024 * 1024)
                if not bloc:
                    return
                yield bloc

    def _plage(self, reponse) -> Plage:
        entetes = {
            cle: reponse.headers[cle]
            for cle in ("Content-Type", "Content-Length", "Content-Range")
            if reponse.headers.get(cle)
        }
        entetes["Accept-Ranges"] = "bytes"
        return Plage(statut=getattr(reponse, "status", 200), entetes=entetes, flux=self._flux(reponse))

    def upload_chunk(self, session: str, start: int, data: bytes, total: int) -> UploadProgress:
        end = start + len(data) - 1
        return self._upload_receipt(session, data, f"bytes {start}-{end}/{total}", total)

    def upload_progress(self, session: str, total: int) -> UploadProgress:
        """Check storage after an interrupted request, including a lost final response."""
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
                        raise StockageIndisponible(f"Plage d’envoi {self.NOM} incohérente.")
                    return UploadProgress(int(match[1]) + 1)
                if status not in (200, 201):
                    raise StockageIndisponible(f"Réponse d’envoi {self.NOM} inattendue ({status}).")
                metadata = json.load(response)
            if not isinstance(metadata, dict):
                raise StockageIndisponible(f"Accusé de réception {self.NOM} illisible.")
            return UploadProgress(total, self._completed_file_id(metadata, total, probe=not data))
        except (OSError, HTTPException, ValueError) as exc:
            raise StockageIndisponible(f"Accusé de réception {self.NOM} illisible.") from exc

    def _completed_file_id(self, metadata: dict, total: int, *, probe: bool) -> str:
        raise NotImplementedError

    def envoyer_morceau(self, session: str, debut: int, octets: bytes, total: int) -> str | None:
        return self.upload_chunk(session, debut, octets, total).file_id


class DriveStockage(_ClientGoogle):
    """Drive partagé, piloté par un compte de service."""

    NOM = "Google Drive"

    def __init__(
        self,
        jeton: Callable[[], str],
        dossier_id: str,
        *,
        opener: Callable[..., Any] | None = None,
        lecture_seule: bool = False,
    ) -> None:
        """Sans dossier partagé, seule la lecture des médias Drive reste possible."""
        if jeton is None or not (dossier_id or lecture_seule):
            raise StockageIndisponible("Stockage vidéo non configuré.")
        super().__init__(jeton, opener)
        self._dossier = dossier_id

    @property
    def ecriture(self) -> bool:
        """Un Drive partagé où écrire ; sans lui, on ne fait que lire."""
        return bool(self._dossier)

    # -- l'interface ---------------------------------------------------------

    def ouvrir_envoi(self, nom: str, taille: int, type_: str = "video/mp4") -> str:
        """Ouvre une session d'envoi reprenable ; rend son adresse.

        L'adresse vaut autorisation d'écrire *ce* fichier : elle reste
        côté serveur, le navigateur ne la voit jamais.
        """
        if not self._dossier:
            raise StockageIndisponible("Plus d'envoi vers Drive : le stockage est dans GCS.")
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

    def _completed_file_id(self, metadata: dict, total: int, *, probe: bool) -> str:
        if not isinstance(metadata.get("id"), str) or not metadata["id"]:
            raise StockageIndisponible("Drive n’a pas confirmé le fichier enregistré.")
        file_id = self._file_id(metadata["id"])
        if probe and "size" not in metadata:
            # A status probe can finalize an older session that did not request size.
            url = f"{FICHIERS_URL}/{file_id}?supportsAllDrives=true&fields=size"
            with self._requete("GET", url) as response:
                size_metadata = json.load(response)
            if not isinstance(size_metadata, dict) or "size" not in size_metadata:
                raise StockageIndisponible("Drive n’a pas confirmé la taille du fichier.")
            metadata["size"] = size_metadata["size"]
        if "size" in metadata and str(metadata["size"]) != str(total):
            raise StockageIndisponible("La taille du fichier enregistré ne correspond pas à l’envoi.")
        return file_id

    @staticmethod
    def _file_id(file_id: str) -> str:
        # Never route a Cloud Storage reference to Drive when its bucket is absent.
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", file_id):
            raise ArchiveExcluded("Référence de fichier Drive invalide.")
        return file_id

    def lire(self, fichier_id: str, plage: str = "") -> Plage:
        """Flux d'une plage du fichier — le lecteur vidéo demande des
        plages pour se déplacer dans la réunion sans tout télécharger."""
        return self._plage(self._requete(
            "GET",
            f"{FICHIERS_URL}/{self._file_id(fichier_id)}?alt=media&supportsAllDrives=true",
            entetes={"Range": plage} if plage else None,
        ))

    def metadonnees(self, fichier_id: str) -> dict[str, Any]:
        """Métadonnées de qualification de l’archive, sans le nom du fichier."""
        reponse = self._requete(
            "GET",
            f"{FICHIERS_URL}/{self._file_id(fichier_id)}?"
            + urllib.parse.urlencode({"supportsAllDrives": "true",
                                      "fields": "id,size,mimeType,md5Checksum,parents,driveId,trashed"}),
        )
        with reponse:
            return json.loads(reponse.read().decode("utf-8") or "{}")

    def managed_drive_id(self) -> str:
        if not self._dossier:
            raise StockageIndisponible("Le dossier partagé Transcript est requis pour la migration.")
        folder = self.metadonnees(self._dossier)
        if (folder.get("id") != self._dossier or not folder.get("driveId")
                or folder.get("mimeType") != "application/vnd.google-apps.folder"
                or folder.get("trashed") is not False):
            raise StockageIndisponible("Le dossier partagé Transcript n’a pas pu être confirmé.")
        return folder["driveId"]

    def managed_video_metadata(self, file_id: str, expected_bytes: int, drive_id: str) -> dict[str, Any]:
        """Only media already stored directly in the verified shared folder."""
        try:
            data = self.metadonnees(file_id)
        except StockageIndisponible as exc:
            if isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code in (404, 410):
                raise ArchiveExcluded("Fichier Drive absent ou inaccessible.") from None
            raise
        if data.get("id") != file_id:
            raise StockageIndisponible("La réponse Drive porte sur un autre fichier.")
        parents = data.get("parents")
        if (data.get("driveId") != drive_id or not isinstance(parents, list) or self._dossier not in parents
                or data.get("trashed") is not False
                or not re.fullmatch(r"video/[a-zA-Z0-9.+-]+", str(data.get("mimeType") or ""))
                or str(data.get("size")) != str(expected_bytes)
                or not re.fullmatch(r"[a-fA-F0-9]{32}", str(data.get("md5Checksum") or ""))):
            raise ArchiveExcluded("La vidéo ne correspond pas à une archive gérée vérifiable.")
        return data

    def copy_from(self, file_id: str, name: str) -> dict[str, Any]:
        """Copie un fichier du Drive de quelqu'un dans le stockage, sans
        qu'un octet passe par le serveur : Google copie chez lui. Le compte
        de service doit avoir été autorisé à lire le fichier."""
        if not self._dossier:
            raise StockageIndisponible("Plus de copie vers Drive : le stockage est dans GCS.")
        reponse = self._requete(
            "POST",
            f"{FICHIERS_URL}/{self._file_id(file_id)}/copy?"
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
                f"{FICHIERS_URL}/{self._file_id(fichier_id)}?supportsAllDrives=true",
            ).close()
        except StockageIndisponible as exc:
            # Un fichier déjà absent ne doit pas empêcher de purger la
            # réunion ; le reste se journalise pour qu'on le voie.
            cause = exc.__cause__
            if isinstance(cause, urllib.error.HTTPError):
                if cause.code == 404:
                    return
                if cause.code < 500 and cause.code != 408:
                    raise
            if isinstance(cause, urllib.error.URLError):
                raise PurgeOutcomeUnknown("La suppression Drive reste à confirmer. Relance la suppression définitive.") from exc
            raise
        except (OSError, HTTPException) as exc:
            raise PurgeOutcomeUnknown("La suppression Drive reste à confirmer. Relance la suppression définitive.") from exc


class GcsStockage(_ClientGoogle):
    """Un bucket Cloud Storage, piloté par un compte de service dédié.

    Le Portail porte la région, les règles de conservation et les
    droits de création et de lecture des objets du pilote.
    """

    NOM = "Cloud Storage"

    def __init__(
        self,
        jeton: Callable[[], str],
        bucket: str,
        *,
        prefixe: str = "reunions/",
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if jeton is None or not bucket:
            raise StockageIndisponible("Stockage vidéo non configuré.")
        super().__init__(jeton, opener)
        self._bucket = bucket
        self._prefixe = prefixe

    def object_location(self, object_name: str) -> str:
        return f"gs://{self._bucket}/{object_name}"

    def _object_url(self, file_id: str, **query: str) -> str:
        if file_id.startswith(BUCKET_GCS):
            bucket, _, version = file_id[len(BUCKET_GCS):].partition(":")
            if bucket != self._bucket:
                raise StockageIndisponible("Cette vidéo appartient à un autre bucket d’archives.")
            file_id = VERSIONED_GCS + version
        if file_id.startswith(VERSIONED_GCS):
            generation, _, name = file_id[len(VERSIONED_GCS):].partition(":")
            if not name or not re.fullmatch(r"[1-9][0-9]*", generation):
                raise StockageIndisponible("Référence de génération Cloud Storage invalide.")
            query["generation"] = generation
        elif file_id.startswith(PREFIXE_GCS):
            name = file_id[len(PREFIXE_GCS):]
        else:
            raise StockageIndisponible("Référence Cloud Storage invalide.")
        path = f"{GCS_OBJETS_URL.format(bucket=self._bucket)}/{urllib.parse.quote(name, safe='')}"
        return f"{path}?{urllib.parse.urlencode(query)}" if query else path

    def migration_object(self, job_id: int, drive_id: str, md5: str) -> str:
        # A retry after a lost response must find the same immutable object.
        digest = hashlib.sha256(f"{drive_id}:{md5}".encode()).hexdigest()
        return f"{self._prefixe}pilote/{job_id}/{digest}"

    def _open_upload(self, objet: str, taille: int, type_: str) -> str:
        pilot_path = re.escape(self._prefixe) + r"pilote/[1-9][0-9]*/[0-9a-f]{64}"
        if not type_.startswith("video/") or not re.fullmatch(pilot_path, objet):
            raise StockageIndisponible("Cloud Storage accepte uniquement les vidéos sélectionnées pour le pilote.")
        reponse = self._requete(
            "POST",
            GCS_ENVOI_URL.format(bucket=self._bucket) + "?"
            + urllib.parse.urlencode({"uploadType": "resumable", "name": objet, "ifGenerationMatch": "0"}),
            corps=json.dumps({"name": objet, "contentType": type_}).encode(),
            type_="application/json; charset=UTF-8",
            entetes={
                "X-Upload-Content-Type": type_,
                "X-Upload-Content-Length": str(int(taille)),
            },
        )
        with reponse:
            session = reponse.headers.get("Location", "")
        if not session:
            raise StockageIndisponible("Cloud Storage n'a pas ouvert de session d'envoi.")
        return session

    def _completed_file_id(self, metadata: dict, total: int, *, probe: bool) -> str:
        nom = str(metadata.get("name") or "")
        generation = str(metadata.get("generation") or "")
        if not nom or not re.fullmatch(r"[1-9][0-9]*", generation) or str(metadata.get("size")) != str(total):
            raise StockageIndisponible("Cloud Storage n'a pas confirmé la version et la taille de l'objet.")
        return f"{BUCKET_GCS}{self._bucket}:{generation}:{nom}"

    def lire(self, fichier_id: str, plage: str = "") -> Plage:
        return self._plage(self._requete(
            "GET",
            self._object_url(fichier_id, alt="media"),
            entetes={"Range": plage} if plage else None,
        ))

    def metadonnees(self, fichier_id: str) -> dict[str, Any]:
        """Taille et empreinte MD5 (en hexadécimal, comme Drive)."""
        reponse = self._requete(
            "GET",
            self._object_url(fichier_id, fields="name,generation,size,contentType,md5Hash,storageClass"),
        )
        with reponse:
            objet = json.loads(reponse.read().decode("utf-8") or "{}")
        generation = str(objet.get("generation") or "")
        name = objet.get("name")
        if not name or not re.fullmatch(r"[1-9][0-9]*", generation):
            raise StockageIndisponible("Métadonnées de génération Cloud Storage incomplètes.")
        version = f"{BUCKET_GCS}{self._bucket}:{generation}:{name}"
        if fichier_id not in (version, f"{VERSIONED_GCS}{generation}:{name}", PREFIXE_GCS + name):
            raise StockageIndisponible("Cloud Storage a rendu une autre version de l’objet.")
        try:
            digest = base64.b64decode(objet.get("md5Hash") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            digest = b""
        if len(digest) != 16:
            raise StockageIndisponible("Empreinte MD5 Cloud Storage absente ou invalide.")
        return {
            "id": version,
            "size": objet.get("size"),
            "mimeType": objet.get("contentType"),
            "md5Checksum": digest.hex(),
            "storageClass": objet.get("storageClass"),
        }

    def _send_buffer(self, session: str, pending: bytearray, start: int, total: int) -> UploadProgress:
        data = bytes(pending[:MORCEAU])
        receipt = self.upload_chunk(session, start, data, total)
        if not start < receipt.offset <= start + len(data):
            raise StockageIndisponible("Cloud Storage n’a pas confirmé la progression de la copie.")
        del pending[:receipt.offset - start]
        return receipt

    def copier_depuis(self, source: DriveStockage, file_id: str, job_id: int,
                      *, metadata: dict[str, Any]) -> dict[str, Any]:
        """Copie un fichier Drive dans le bucket. Google ne sait pas copier
        de l'un à l'autre : le serveur relaie, morceau par morceau, sans
        rien poser sur le disque. L'empreinte MD5 de Drive est vérifiée
        sur ce qui est passé, puis sur ce que GCS dit avoir reçu."""
        meta = metadata
        if (job_id <= 0 or meta.get("id") != file_id or not str(meta.get("mimeType") or "").startswith("video/")
                or not re.fullmatch(r"[a-fA-F0-9]{32}", str(meta.get("md5Checksum") or ""))):
            raise ArchiveExcluded("La vidéo sélectionnée pour le pilote n’a pas été confirmée.")
        object_name = self.migration_object(job_id, file_id, meta["md5Checksum"])
        total = int(meta.get("size") or 0)
        if total <= 0:
            raise StockageIndisponible("Fichier Drive vide ou sans taille.")
        try:
            existing = self.metadonnees(PREFIXE_GCS + object_name)
        except StockageIndisponible as exc:
            if not isinstance(exc.__cause__, urllib.error.HTTPError) or exc.__cause__.code != 404:
                raise
        else:
            if str(existing["size"]) != str(total) or existing["md5Checksum"] != meta["md5Checksum"]:
                raise StockageIndisponible("La copie conservée demande une vérification par le Portail.")
            return existing
        session = self._open_upload(object_name, total, meta["mimeType"])
        empreinte = hashlib.md5()
        pending = bytearray()
        receipt = UploadProgress(0)
        for block in source.lire(file_id).flux:
            if receipt.offset + len(pending) + len(block) > total:
                raise StockageIndisponible("La taille de l’original a changé pendant la copie.")
            pending.extend(block)
            empreinte.update(block)
            # If a receipt acknowledges only part of the block, keep the tail.
            # The next write is again aligned unless it ends the whole file.
            while len(pending) >= MORCEAU:
                receipt = self._send_buffer(session, pending, receipt.offset, total)
        if receipt.offset + len(pending) != total:
            raise StockageIndisponible("La taille de l’original a changé pendant la copie.")
        while pending:
            receipt = self._send_buffer(session, pending, receipt.offset, total)
        attendu = meta["md5Checksum"]
        fichier_id = receipt.file_id
        if not fichier_id or receipt.offset != total or empreinte.hexdigest() != attendu:
            raise StockageIndisponible("La copie ne correspond pas à l'original.")
        # Independently resolve the intended object; the final receipt must name
        # that exact object generation as well as confirm the bytes.
        recu = self.metadonnees(PREFIXE_GCS + object_name)
        if (recu["id"] != fichier_id or str(recu.get("size")) != str(total)
                or recu.get("md5Checksum") != empreinte.hexdigest()):
            raise StockageIndisponible("Cloud Storage n'a pas reçu le même fichier.")
        return {"id": fichier_id, "size": total, "md5Checksum": attendu or empreinte.hexdigest()}


class StockageMixte:
    """Drive et GCS ensemble, le temps de la migration.

    Les nouveaux envois vont dans Drive pendant le pilote. Les objets
    Cloud Storage du lot validé restent accessibles par le lecteur.
    """

    def __init__(self, gcs: GcsStockage | None, drive: DriveStockage | None = None) -> None:
        self.gcs = gcs
        self.drive = drive

    def _pour(self, fichier_id: str):
        if is_gcs_reference(fichier_id):
            if self.gcs is None:
                raise StockageIndisponible("Le compte d’archives Cloud Storage reste à configurer.")
            return self.gcs
        if self.drive is None:
            raise StockageIndisponible("Cette vidéo est restée dans le Drive, qui n'est plus configuré.")
        return self.drive

    def ouvrir_envoi(self, nom: str, taille: int, type_: str = "video/mp4") -> str:
        if self.drive is None:
            raise StockageIndisponible("Un Drive est requis pour cet envoi.")
        return self.drive.ouvrir_envoi(nom, taille, type_)

    def _session_store(self, session: str):
        if session.startswith("https://storage.googleapis.com/") and self.gcs is not None:
            return self.gcs
        if session.startswith("https://www.googleapis.com/") and self.drive is not None:
            return self.drive
        raise StockageIndisponible("Le stockage de cette session d’envoi est indisponible.")

    def upload_chunk(self, session: str, start: int, data: bytes, total: int) -> UploadProgress:
        return self._session_store(session).upload_chunk(session, start, data, total)

    def upload_progress(self, session: str, total: int) -> UploadProgress:
        return self._session_store(session).upload_progress(session, total)

    def envoyer_morceau(self, session: str, debut: int, octets: bytes, total: int) -> str | None:
        return self._session_store(session).envoyer_morceau(session, debut, octets, total)

    def lire(self, fichier_id: str, plage: str = "") -> Plage:
        return self._pour(fichier_id).lire(fichier_id, plage)

    def metadonnees(self, fichier_id: str) -> dict[str, Any]:
        return self._pour(fichier_id).metadonnees(fichier_id)

    def copy_from(self, file_id: str, name: str) -> dict[str, Any]:
        """La récupération Meet crée une copie gérée dans le Drive partagé."""
        if self.drive is None:
            raise StockageIndisponible("Lire un Drive demande l'accès Drive du compte de service.")
        if self.drive.ecriture:
            return self.drive.copy_from(file_id, name)
        raise StockageIndisponible("Un dossier Drive partagé est requis pour la récupération des Meet.")

    def supprimer(self, fichier_id: str) -> None:
        if is_gcs_reference(fichier_id):
            raise ArchiveRetentionPending("Le responsable de conservation doit retirer cette archive pilote.")
        self._pour(fichier_id).supprimer(fichier_id)


def stockage_depuis(config, *, allow_drive_fallback: bool = False) -> DriveStockage | StockageMixte:
    """Le stockage que la configuration décrit.

    Le Drive reste le stockage des nouveaux envois pendant le pilote.
    Un compte distinct permet de lire et de vérifier les vidéos pilotes.
    """
    from .identite import IdentiteGoogle

    def identite(compte: str, portee: str) -> IdentiteGoogle:
        return IdentiteGoogle(
            chemin_cle=config.gcp_cle,
            fournisseur=config.gcp_fournisseur,
            compte=compte,
            emetteur=config.public_url,
            portee=portee,
        )

    drive = DriveStockage(identite(config.gcp_compte, PORTEE), config.video_dossier,
                          lecture_seule=bool(config.gcs_bucket))
    if not config.gcs_bucket:
        return drive
    drive_account = config.gcp_compte.strip().lower()
    archive_account = config.gcs_service_account.strip().lower()
    # Numeric IDs and alternate spellings could identify the same principal.
    account_email = r"[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com"
    if (not re.fullmatch(account_email, drive_account)
            or not re.fullmatch(account_email, archive_account)
            or archive_account == drive_account):
        message = "Cloud Storage exige l’adresse d’un compte de service distinct du compte Drive."
        if allow_drive_fallback:
            log.error(message)
            return StockageMixte(None, drive)
        raise StockageIndisponible(message)
    return StockageMixte(GcsStockage(identite(archive_account, PORTEE_GCS), config.gcs_bucket), drive)
