"""Read vault fields and the managed Transcript Gemini grant from the broker."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from cloud_http import direct_opener
from cloud_transcription import GEMINI_API_BASE
from .settings import Settings

USER_AGENT = "EkoVideoWeb/1.0 (+https://ekonum.fr)"
GEMINI_GRANT = "ai:transcript:gemini"


class SecretError(RuntimeError):
    """La clé n'a pas pu être obtenue — message destiné à l'utilisateur."""


def _header_token(value: object) -> bool:
    # Reject invalid credentials here so an HTTP library cannot echo the
    # offending header in an encoding or validation exception.
    return isinstance(value, str) and re.fullmatch(r"[!-~]+", value) is not None


class BrokerAuth:
    """How transcript proves who it is to the broker.

    Two paths, the first that is configured wins:
    - the portal path: a Keycloak `client_credentials` token for the app's own
      client, with the `app-secret-broker` scope. The broker then knows the app
      as `app:<client>` and applies the read grants the portal publishes;
    - the legacy path: the static `EKONUM_TOKEN` minted on the broker dashboard.

    The client secret is delivered by an administrator (portal docs,
    « Le secret du client ») into `EKONUM_CLIENT_SECRET`.
    """

    def __init__(
        self,
        *,
        static_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        token_url: str = "",
        opener=None,
        clock=time.monotonic,
    ) -> None:
        self._static = (static_token or "").strip()
        self._client_id = (client_id or "").strip()
        self._client_secret = (client_secret or "").strip()
        self._token_url = (token_url or "").strip()
        self._opener = opener or direct_opener()
        self._clock = clock
        self._token = ""
        self._expires = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, config: Settings) -> BrokerAuth:
        return cls(static_token=config.broker_token, client_id=config.broker_client_id,
                   client_secret=config.broker_client_secret, token_url=config.broker_token_url)

    @property
    def mode(self) -> str:
        if self._client_id and self._client_secret and self._token_url:
            return "keycloak"
        return "static" if self._static else "none"

    @property
    def service_client(self) -> str:
        return self._client_id if self.mode == "keycloak" else ""

    def bearer(self) -> str:
        mode = self.mode
        if mode == "static":
            return self._static
        if mode == "none":
            raise SecretError(
                "Aucun accès au broker configuré (EKONUM_CLIENT_SECRET ou "
                "EKONUM_TOKEN) : impossible de lire le coffre."
            )
        with self._lock:
            if not self._token or self._clock() >= self._expires:
                self._token, lifetime = self._request_token()
                # Renewed a little early: a token that expires on the way to
                # the broker would come back as a 401.
                self._expires = self._clock() + max(0.0, lifetime - 30)
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = ""

    def _request_token(self) -> tuple[str, float]:
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "scope": "app-secret-broker",
        }).encode("utf-8")
        request = urllib.request.Request(
            self._token_url, data=body, method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with self._opener(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raise SecretError(
                f"Keycloak a refusé le jeton du broker ({exc.code}). Vérifiez "
                "EKONUM_CLIENT_SECRET et l'accès au broker approuvé dans le portail."
            ) from exc
        except (urllib.error.URLError, OSError):
            raise SecretError("Keycloak injoignable pour la remise du jeton du broker.") from None
        except (ValueError, UnicodeError):
            raise SecretError("Réponse de Keycloak illisible.") from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not _header_token(token):
            raise SecretError("Keycloak a répondu sans jeton d'accès.")
        try:
            lifetime = float(payload.get("expires_in") or 60)
        except (ValueError, TypeError, OverflowError):
            raise SecretError("Durée du jeton Keycloak invalide.") from None
        return token, lifetime


def _read_broker(url: str, data: dict, auth: BrokerAuth, opener) -> dict:
    """Retry a refused service token once, with the same request and identity."""
    for attempt in range(2):
        bearer = auth.bearer()
        request = urllib.request.Request(
            url, data=json.dumps(data).encode(), method="POST",
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
                     "User-Agent": USER_AGENT},
        )
        try:
            with opener(request, timeout=15) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0 and auth.mode == "keycloak":
                auth.invalidate()
                continue
            raise SecretError(f"Le broker de secrets a refusé la demande ({exc.code}). "
                              "Vérifiez l’accès accordé dans le Portail.") from None
        except (urllib.error.URLError, OSError):
            raise SecretError("Broker de secrets injoignable.") from None
        except (ValueError, UnicodeError):
            raise SecretError("Réponse du broker illisible.") from None
        if not isinstance(payload, dict):
            raise SecretError("Réponse du broker invalide.")
        return payload


class GeminiKey:
    """A vault field, cached until explicitly invalidated."""

    def __init__(
        self,
        *,
        url: str,
        item: str,
        field: str,
        token: str = "",
        auth: BrokerAuth | None = None,
        static_key: str = "",
        opener=None,
    ) -> None:
        self._url = url
        self._auth = auth or BrokerAuth(static_token=token)
        self._item = item
        self._field = field
        self._static = (static_key or "").strip()
        self._opener = opener or urllib.request.urlopen
        self._cached = ""
        self._lock = threading.Lock()

    def get(self) -> str:
        if self._static:
            return self._static
        with self._lock:
            if not self._cached:
                self._cached = self._fetch()
            return self._cached

    def invalidate(self) -> None:
        """À appeler sur un 401 : la prochaine lecture repassera au broker."""
        with self._lock:
            self._cached = ""

    def _fetch(self) -> str:
        payload = _read_broker(self._url, {"item": self._item, "field": self._field},
                               self._auth, self._opener)
        key = str(payload.get("value") or payload.get("secret") or "").strip()
        if not key:
            raise SecretError(
                "Le broker a répondu sans valeur exploitable pour "
                f"« {self._item} / {self._field} »."
            )
        return key


class GeminiGrantKey:
    """The Gemini grant belongs to the Transcript service account only."""

    def __init__(self, *, url: str, auth: BrokerAuth, opener=None, clock=time.monotonic):
        # EKONUM_BROKER_URL names the secret endpoint, including any reverse proxy prefix.
        parts = urllib.parse.urlsplit(url)
        internal = parts.scheme == "http" and parts.netloc == "ekonum-secret-broker:8710"
        if ((parts.scheme != "https" and not internal) or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or not parts.path.endswith("/v1/secret")):
            raise SecretError("L’adresse du broker ne désigne pas le service configuré.")
        self._url = parts._replace(path=parts.path.removesuffix("/v1/secret") + "/v1/ai/key").geturl()
        self._auth = auth
        self._opener = opener or direct_opener()
        self._clock = clock
        self._cached = ""
        self._expires = 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        if self._auth.service_client != "transcript":
            raise SecretError("La remise Gemini exige l’identité de service Keycloak de Transcript.")
        with self._lock:
            if self._cached and self._clock() < self._expires:
                return self._cached
            self._cached = ""
            payload = _read_broker(self._url, {"grant_id": GEMINI_GRANT}, self._auth, self._opener)
            if payload.get("grant_id") != GEMINI_GRANT or payload.get("base_url") != GEMINI_API_BASE + "/v1beta":
                raise SecretError("La réponse du broker ne correspond pas à l’accord Gemini de Transcript.")
            key = payload.get("api_key")
            if not _header_token(key):
                raise SecretError("Le broker a répondu sans clé pour l’accord Gemini de Transcript.")
            self._cached = key
            self._expires = self._clock() + 300
            return self._cached
