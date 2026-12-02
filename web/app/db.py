"""Schéma et accès SQLite.

Migrations à la main, façon sync-hub : ``CREATE TABLE IF NOT EXISTS``
plus un ``_ensure_column`` idempotent. Pas d'ORM — les requêtes sont
peu nombreuses et le VPS est à 256 Mo.

Écarts assumés par rapport à la base de l'app macOS : ``jobs`` gagne un
``owner_id``, ``source_path`` devient un simple nom de fichier (le
serveur ne voit jamais le média), et ``speaker_profiles`` disparaît avec
pyannote.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from .user_identity import IdentityConflict, VerifiedKeycloakIdentity

PARIS = ZoneInfo("Europe/Paris")


class TrashPurgeConflict(RuntimeError):
    """The meeting cannot be changed while its confirmed removal is in progress."""


class PilotRetentionRequired(TrashPurgeConflict):
    """A retained copy still needs a decision from the retention operator."""


def meeting_date_utc(value: str | None) -> str | None:
    """Une date de réunion, toujours rangée de la même façon : en UTC, à
    la minute, fuseau écrit.

    Une date sans fuseau est une heure de Paris : celle qu'on lit dans le
    nom d'un fichier, « 21 mai à 09-11 ». La ranger telle quelle la
    ferait lire comme de l'UTC, deux heures plus tôt l'été."""
    if not value:
        return None
    lu = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if lu.tzinfo is None:
        lu = lu.replace(tzinfo=PARIS)
    return lu.astimezone(timezone.utc).isoformat(timespec="minutes")


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email      TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Other team-wide settings chosen by an administrator (key → value).
CREATE TABLE IF NOT EXISTS team_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS transcription_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    provider TEXT NOT NULL CHECK (provider IN ('gemini', 'hydrogen', 'openai')),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Ajout compatible avec les comptes et owner_id historiques.
CREATE TABLE IF NOT EXISTS user_keycloak_identities (
    user_id        INTEGER PRIMARY KEY REFERENCES users(id),
    issuer         TEXT NOT NULL,
    subject        TEXT NOT NULL,
    legacy_email   TEXT UNIQUE,
    storage_owner  TEXT NOT NULL UNIQUE,
    linked_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (issuer, subject)
);

CREATE TABLE IF NOT EXISTS jobs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id             INTEGER NOT NULL REFERENCES users(id),
    filename             TEXT NOT NULL,
    duration_seconds     REAL NOT NULL DEFAULT 0,
    model                TEXT NOT NULL,
    language             TEXT NOT NULL DEFAULT 'fr',
    status               TEXT NOT NULL DEFAULT 'en_attente',
    error_message        TEXT,
    chunk_count          INTEGER NOT NULL DEFAULT 1,
    context_json         TEXT,
    title                TEXT,
    transcript           TEXT,
    speaker_map_json     TEXT,
    technical_terms_json TEXT,
    cloud_cost_usd       REAL NOT NULL DEFAULT 0,
    compressed_bytes     INTEGER,
    previous_versions_json TEXT,
    created_at           TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_id, id DESC);

CREATE TABLE IF NOT EXISTS client_errors (
    id         INTEGER PRIMARY KEY,
    owner_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_id     INTEGER REFERENCES jobs(id) ON DELETE CASCADE,
    stage      TEXT NOT NULL,
    message    TEXT NOT NULL,
    browser    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_client_errors_created ON client_errors(created_at);
CREATE INDEX IF NOT EXISTS idx_client_errors_owner ON client_errors(owner_id, id DESC);

CREATE TABLE IF NOT EXISTS job_chunks (
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    idx          INTEGER NOT NULL,
    start_second REAL NOT NULL,
    end_second   REAL NOT NULL,
    status       TEXT NOT NULL DEFAULT 'attendu',
    error        TEXT,
    result_json  TEXT,
    updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (job_id, idx)
);

CREATE TABLE IF NOT EXISTS transcription_segments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    start_second REAL NOT NULL,
    end_second   REAL NOT NULL,
    speaker      TEXT,
    text         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_segments_job ON transcription_segments(job_id, start_second);

CREATE TABLE IF NOT EXISTS api_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    step          TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_usage_created ON api_usage(created_at);

-- Le cours de référence de la BCE, un par mois : les coûts sont payés en
-- dollars, le tableau de bord les montre en euros. Un ordre de grandeur,
-- pas une comptabilité.
CREATE TABLE IF NOT EXISTS fx_rates (
    month       TEXT PRIMARY KEY,
    usd_per_eur REAL NOT NULL,
    published   TEXT NOT NULL
);

-- Jetons d'API, pour les appels machine : un script, une intégration
-- Odoo, un serveur MCP. Seule l'empreinte est stockée — un vol de base
-- ne doit pas rendre les jetons utilisables, et personne (pas même
-- l'interface) ne peut réafficher un jeton après sa création.
-- Enrôlement d'un appareil : l'app macOS obtient un jeton sans qu'on
-- ait à recopier quoi que ce soit à la main. Le code appareil est
-- stocké haché, comme un jeton ; le code humain, court et lisible, ne
-- vaut que le temps de la validation.
CREATE TABLE IF NOT EXISTS enrolements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    appareil          TEXT NOT NULL DEFAULT '',
    code_appareil_sha TEXT NOT NULL UNIQUE,
    code_humain       TEXT NOT NULL UNIQUE,
    owner_id          INTEGER REFERENCES users(id),
    statut            TEXT NOT NULL DEFAULT 'en_attente',
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id     INTEGER NOT NULL REFERENCES users(id),
    name         TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at TEXT,
    revoked_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_tokens_owner ON api_tokens(owner_id, id DESC);

-- Vocabulaire métier, **partagé par toute l'équipe** : « Odoo »,
-- « Ekonum » et les noms de clients sont communs. C'est un gain net sur
-- l'app macOS, où le glossaire était cloisonné par machine.
CREATE TABLE IF NOT EXISTS vocabulary (
    term       TEXT PRIMARY KEY,
    usages     INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used  TEXT
);

-- Co-occurrences, stockées dans les deux sens comme le fait l'app macOS.
-- C'est ce qui fait remonter « CVR Contrôle » dès qu'on saisit
-- « Acritec », alors que CVR est globalement plus rare que Odoo ou
-- Ekonum : la suggestion place la co-occurrence avant l'usage brut.
CREATE TABLE IF NOT EXISTS vocabulary_pairs (
    term  TEXT NOT NULL,
    peer  TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (term, peer)
);

-- Recherche plein texte. Table FTS5 autonome plutôt qu'en contenu
-- externe : les segments sont réécrits en bloc à chaque finalisation,
-- et des déclencheurs sur un DELETE massif coûteraient plus qu'ils ne
-- rapportent. Les colonnes UNINDEXED évitent qu'un identifiant de job
-- ressorte comme un résultat de recherche.
-- Connexion Google de chacun, pour retrouver ses anciens enregistrements
-- dans son Drive. Le jeton de rafraîchissement est chiffré comme les clés
-- Odoo : il agit au nom de son propriétaire.
CREATE TABLE IF NOT EXISTS google_accounts (
    user_id           INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    email             TEXT NOT NULL,
    refresh_token_enc TEXT NOT NULL,
    scope             TEXT NOT NULL DEFAULT '',
    connected_at      TEXT NOT NULL
);

-- Une connexion OAuth en cours : l'état lie le retour de Google à la
-- personne qui l'a demandé, le vérificateur PKCE à cette demande-là.
CREATE TABLE IF NOT EXISTS oauth_states (
    state      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    verifier   TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Portal sign-in in progress: binds Keycloak's answer to this browser's
-- request (state), the ID token to it (nonce), the code to it (PKCE).
CREATE TABLE IF NOT EXISTS oidc_logins (
    state      TEXT PRIMARY KEY,
    nonce      TEXT NOT NULL,
    verifier   TEXT NOT NULL,
    next_path  TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Browser sessions opened by a portal sign-in. Only the cookie's hash is kept.
CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- D'où vient chaque enregistrement récupéré. Commune à toute l'équipe :
-- un fichier du Drive partagé récupéré par l'un ne se récupère pas une
-- seconde fois par l'autre.
CREATE TABLE IF NOT EXISTS recovered_sources (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL,
    external_id         TEXT NOT NULL,
    checksum            TEXT,
    size_bytes          INTEGER,
    name                TEXT,
    job_id              INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    user_id             INTEGER NOT NULL REFERENCES users(id),
    recovered_at        TEXT NOT NULL,
    original_trashed_at TEXT,
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_recovered_checksum ON recovered_sources (checksum);

-- A durable intent precedes each upload. Keep unclaimed and interrupted
-- attempts visible to the retention operator, including across restarts.
CREATE TABLE IF NOT EXISTS storage_archive_attempts (
    object_name TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL,
    drive_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS storage_archive_attempts_job ON storage_archive_attempts(job_id);

-- Verified pointers and their Drive originals survive an application rollback.
CREATE TABLE IF NOT EXISTS storage_migrations (
    job_id           INTEGER NOT NULL,  -- sans clé étrangère : une réunion purgée laisse encore un original Drive à effacer
    drive_id         TEXT NOT NULL,
    gcs_id           TEXT NOT NULL,
    size_bytes       INTEGER,
    md5              TEXT,
    migrated_at      TEXT NOT NULL,
    drive_deleted_at TEXT,
    restored_at      TEXT,
    PRIMARY KEY (job_id, drive_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
    text,
    job_id       UNINDEXED,
    start_second UNINDEXED,
    speaker      UNINDEXED
);
"""


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self._local = threading.local()
        self._read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn) -> None:
        """Migrations additives, jouées à chaque démarrage.

        La base de production porte déjà l'historique repris : les
        nouvelles colonnes s'ajoutent, la table ne se recrée pas.
        """
        self._ensure_column(conn, "storage_migrations", "restored_at", "TEXT")
        self._ensure_column(conn, "storage_archive_attempts", "drive_id", "TEXT")
        for colonne, ddl in (
            ("odoo_login", "TEXT"),
            ("odoo_key_chiffree", "TEXT"),
            # L'invitation à récupérer son historique ne revient pas une
            # fois écartée.
            ("recovery_dismissed_at", "TEXT"),
            # L'accueil des nouveaux venus, une fois masqué, ne revient pas.
            ("onboarding_dismissed_at", "TEXT"),
        ):
            self._ensure_column(conn, "users", colonne, ddl)

        for colonne, ddl in (
            ("odoo_model", "TEXT"),
            ("odoo_record_id", "INTEGER"),
            ("odoo_message_id", "INTEGER"),
            ("odoo_published_at", "TEXT"),
            # The record's display_name, so the page shows what the record
            # is rather than its id. Cached: Odoo is not asked on every view.
            ("odoo_record_name", "TEXT"),
            # Corbeille et archives : une réunion ne disparaît pas d'un
            # clic, et une réunion close n'encombre pas la bibliothèque.
            # Ce dont le modèle n'était pas sûr : l'app macOS l'écrivait
            # dans un fichier « à vérifier », le serveur le jetait.
            ("uncertain_json", "TEXT"),
            # Vidéo compressée, hors du serveur. La session d'envoi vaut
            # autorisation d'écrire : elle ne quitte jamais la base.
            # Ce qu'est devenu le dépôt automatique dans Odoo : la
            # finalisation se fait en tâche de fond, personne n'est là
            # pour lire la réponse sur le moment.
            ("odoo_depot_json", "TEXT"),
            ("meeting_date", "TEXT"),
            ("video_file_id", "TEXT"),
            ("video_bytes", "INTEGER"),
            # video_bytes is also the promised size of an active upload.
            # Keep the size of the still-readable file separately.
            ("video_stored_bytes", "INTEGER"),
            ("video_session", "TEXT"),
            # Last committed storage receipt shared by phone and browser.
            ("video_received", "INTEGER"),
            # Public correlation ID, independent of the private storage URL.
            ("video_upload_id", "TEXT"),
            ("video_uploaded_at", "TEXT"),
            ("video_lectures", "INTEGER NOT NULL DEFAULT 0"),
            ("archived_at", "TEXT"),
            ("deleted_at", "TEXT"),
            ("purge_pending", "INTEGER NOT NULL DEFAULT 0"),
        ):
            self._ensure_column(conn, "jobs", colonne, ddl)

        # Quand Gemini a pris la fenêtre, pas quand elle est arrivée :
        # l'écart, c'est l'attente derrière les autres. La barre
        # d'avancement s'en sert, et l'historique des durées aussi.
        self._ensure_column(conn, "job_chunks", "started_at", "TEXT")

        # Les réunions récupérées avant le 11/10/2026 portaient leur date
        # sans fuseau, à l'heure de Paris : on les range comme les autres.
        for row in conn.execute(
            "SELECT id, meeting_date FROM jobs WHERE meeting_date IS NOT NULL "
            "AND meeting_date NOT LIKE '%+%' AND meeting_date NOT LIKE '%Z'"
        ).fetchall():
            conn.execute(
                "UPDATE jobs SET meeting_date = ? WHERE id = ?",
                (meeting_date_utc(row["meeting_date"]), row["id"]),
            )

        # A previous version already overwrote video_bytes for a replacement
        # in progress. Only completed archives are safe to backfill locally.
        conn.execute(
            """UPDATE jobs SET video_stored_bytes = video_bytes
               WHERE video_file_id IS NOT NULL AND video_session IS NULL
                 AND video_bytes > 0 AND video_stored_bytes IS NULL"""
        )

    def _ensure_column(self, conn, table: str, column: str, ddl: str) -> None:
        """Ajout de colonne idempotent — le pendant du helper de sync-hub.

        SQLite n'a pas d'``ADD COLUMN IF NOT EXISTS`` : on lit le schéma
        courant plutôt que d'avaler une exception, qui masquerait une
        vraie erreur de DDL."""
        existing = {
            row["name"] for row in conn.execute(f"PRAGMA table_info({table})")
        }
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self._read_only:
                conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30,
                                       check_same_thread=False)
                conn.execute("PRAGMA query_only=ON")
            else:
                conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
                conn.execute("PRAGMA journal_mode=WAL")
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        with conn:
            yield conn

    def record_client_error(self, owner_id: int, job_id: int | None, stage: str,
                            message: str, browser: str) -> int | None:
        with self.connect() as conn:
            # The browser may report before a job exists. It can only attach
            # a diagnostic to its own job, even while a job is being deleted.
            linked = conn.execute(
                """INSERT INTO client_errors(owner_id, job_id, stage, message, browser)
                   VALUES (?, (SELECT id FROM jobs WHERE id = ? AND owner_id = ?), ?, ?, ?)
                   RETURNING job_id""",
                (owner_id, job_id, owner_id, stage, message, browser),
            ).fetchone()["job_id"]
            conn.execute(
                """DELETE FROM client_errors WHERE owner_id = ? AND id <= (
                     SELECT id FROM client_errors WHERE owner_id = ?
                     ORDER BY id DESC LIMIT 1 OFFSET 200
                   )""", (owner_id, owner_id),
            )
            return linked

    def purge_client_errors(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM client_errors WHERE created_at <= datetime('now', '-30 days')")

    # -- utilisateurs --------------------------------------------------

    def user_id_for_email(self, email: str) -> int:
        """Crée l'utilisateur à la volée : Access a déjà fait le tri."""
        normalized = email.strip().lower()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE email = ?", (normalized,)
            ).fetchone()
            if row:
                return int(row["id"])
            cursor = conn.execute("INSERT INTO users (email) VALUES (?)", (normalized,))
            return int(cursor.lastrowid)

    def user_id_for_access_email(self, email: str) -> int:
        """Access reste transitoire ; il ne réadopte jamais un compte déjà lié."""
        normalized = email.strip().lower()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            reserved = conn.execute(
                "SELECT 1 FROM user_keycloak_identities WHERE legacy_email = ?",
                (normalized,),
            ).fetchone()
            matches = [row for row in conn.execute("SELECT id, email FROM users")
                       if row["email"].strip().lower() == normalized]
            if len(matches) > 1:
                raise IdentityConflict("Rapprochement ambigu : aucun compte modifié.")
            row = matches[0] if matches else None
            bound = row and conn.execute(
                "SELECT 1 FROM user_keycloak_identities WHERE user_id = ?", (row["id"],),
            ).fetchone()
            if reserved or bound:
                raise IdentityConflict("Une connexion Keycloak est requise pour ce compte.")
            if row:
                return int(row["id"])
            return int(conn.execute("INSERT INTO users (email) VALUES (?)", (normalized,)).lastrowid)

    def user_id_for_keycloak(self, identity: VerifiedKeycloakIdentity, *, link_legacy: bool) -> int:
        """Lien unique sous transaction : jamais de fusion ni réattribution d'un owner_id."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            linked = conn.execute(
                "SELECT user_id FROM user_keycloak_identities WHERE issuer = ? AND subject = ?",
                (identity.issuer, identity.subject),
            ).fetchone()
            matches = [row for row in conn.execute("SELECT id, email FROM users")
                       if row["email"].strip().lower() == identity.email]
            if linked:
                user_id = int(linked["user_id"])
                if any(row["id"] != user_id for row in matches):
                    raise IdentityConflict("Changement d'adresse ambigu : aucun compte modifié.")
                conn.execute("UPDATE users SET email = ? WHERE id = ?", (identity.email, user_id))
                return user_id
            if len(matches) > 1:
                raise IdentityConflict("Rapprochement ambigu : aucun compte modifié.")
            if matches:
                row = matches[0]
                user_id = int(row["id"])
                if not link_legacy or conn.execute(
                    "SELECT 1 FROM user_keycloak_identities WHERE user_id = ?", (user_id,),
                ).fetchone() or conn.execute(
                    "SELECT 1 FROM user_keycloak_identities WHERE legacy_email = ?",
                    (identity.email,),
                ).fetchone():
                    raise IdentityConflict("Ce compte ne peut pas être rapproché automatiquement.")
                legacy_email, storage_owner = identity.email, row["email"]
            else:
                user_id = int(conn.execute("INSERT INTO users (email) VALUES (?)", (identity.email,)).lastrowid)
                legacy_email, storage_owner = None, f"transcript-user:{user_id}"
            conn.execute(
                "INSERT INTO user_keycloak_identities (user_id, issuer, subject, legacy_email, storage_owner) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, identity.issuer, identity.subject, legacy_email, storage_owner),
            )
            conn.execute("UPDATE users SET email = ? WHERE id = ?", (identity.email, user_id))
            return user_id

    def user_profile(self, owner_id: int) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT u.email, COALESCE(k.storage_owner, u.email) AS storage_owner "
                "FROM users u LEFT JOIN user_keycloak_identities k ON k.user_id = u.id "
                "WHERE u.id = ?", (owner_id,),
            ).fetchone()
            return dict(row) if row else {"email": "", "storage_owner": ""}

    def keycloak_subject_for_user(self, owner_id: int, issuer: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT subject FROM user_keycloak_identities WHERE user_id = ? AND issuer = ?",
                (owner_id, issuer),
            ).fetchone()
            return row["subject"] if row else None

    def team_setting(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM team_settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_team_setting(self, key: str, value: str, owner_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO team_settings (key, value, updated_by) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_by = excluded.updated_by, updated_at = CURRENT_TIMESTAMP",
                (key, value, owner_id),
            )

    def transcription_provider(self) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT provider FROM transcription_settings WHERE id = 1").fetchone()
            return row["provider"] if row else None

    def set_transcription_provider(self, provider: str, owner_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO transcription_settings (id, provider, updated_by) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET provider = excluded.provider, "
                "updated_by = excluded.updated_by, updated_at = CURRENT_TIMESTAMP",
                (provider, owner_id),
            )

    def email_for_user(self, owner_id: int) -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT email FROM users WHERE id = ?", (owner_id,)
            ).fetchone()
            return str(row["email"]) if row else ""

    def set_odoo_credentials(
        self, owner_id: int, *, login: str, key_chiffree: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET odoo_login = ?, odoo_key_chiffree = ? WHERE id = ?",
                (login.strip(), key_chiffree, owner_id),
            )

    def odoo_credentials(self, owner_id: int) -> tuple[str, str]:
        """Identifiant et clé **chiffrée**. Le déchiffrement est ailleurs :
        la base ne doit jamais rendre un secret en clair."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT odoo_login, odoo_key_chiffree FROM users WHERE id = ?",
                (owner_id,),
            ).fetchone()
            if not row:
                return "", ""
            return str(row["odoo_login"] or ""), str(row["odoo_key_chiffree"] or "")

    def clear_odoo_credentials(self, owner_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET odoo_login = NULL, odoo_key_chiffree = NULL "
                "WHERE id = ?",
                (owner_id,),
            )

    # -- jobs ----------------------------------------------------------

    def create_job(
        self,
        *,
        owner_id: int,
        filename: str,
        duration_seconds: float,
        model: str,
        language: str,
        context: dict[str, Any],
        chunks: list[tuple[float, float]],
    ) -> int:
        with self.connect() as conn:
            cursor = conn.execute(
                "INSERT INTO jobs (owner_id, filename, duration_seconds, model, "
                "language, chunk_count, context_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    owner_id,
                    filename,
                    float(duration_seconds),
                    model,
                    language,
                    len(chunks),
                    json.dumps(context, ensure_ascii=False),
                ),
            )
            job_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO job_chunks (job_id, idx, start_second, end_second) "
                "VALUES (?, ?, ?, ?)",
                [(job_id, i, start, end) for i, (start, end) in enumerate(chunks)],
            )
            return job_id

    def reprocess_job(
        self,
        job_id: int,
        *,
        duration_seconds: float,
        model: str,
        language: str,
        context: dict[str, Any],
        chunks: list[tuple[float, float]],
    ) -> None:
        """Repart de zéro sur une réunion qui n'a pas de transcription — une
        récupérée, ou une qui a échoué.

        Sur place plutôt qu'une réunion neuve : sa vidéo, sa date et ce qui
        dit d'où elle vient restent attachés, et le navigateur lit sa vidéo
        à la même adresse pendant tout le traitement. Le contexte s'ajoute
        à l'ancien, qui garde par exemple `recovered_from`."""
        job = self.get_job(job_id) or {}
        ancien = json.loads(job.get("context_json") or "{}")
        with self.connect() as conn:
            conn.execute("DELETE FROM job_chunks WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM transcription_segments WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM segments_fts WHERE job_id = ?", (job_id,))
            conn.execute(
                "UPDATE jobs SET duration_seconds = ?, model = ?, language = ?, "
                "chunk_count = ?, context_json = ?, status = 'en_attente', "
                "error_message = NULL, title = NULL, transcript = NULL, "
                "uncertain_json = NULL, updated_at = ? WHERE id = ?",
                (
                    float(duration_seconds),
                    model,
                    language,
                    len(chunks),
                    json.dumps({**ancien, **context}, ensure_ascii=False),
                    datetime.now().isoformat(timespec="seconds"),
                    job_id,
                ),
            )
            conn.executemany(
                "INSERT INTO job_chunks (job_id, idx, start_second, end_second) "
                "VALUES (?, ?, ?, ?)",
                [(job_id, i, start, end) for i, (start, end) in enumerate(chunks)],
            )

    def import_job(self, *, owner_id: int, payload: dict[str, Any]) -> tuple[int, bool]:
        """Reprend une réunion déjà transcrite ailleurs.

        Idempotent sur (propriétaire, nom de fichier, date de création) :
        une reprise de plusieurs années de bibliothèque ne réussit jamais
        du premier coup, il faut pouvoir relancer sans doubler.
        """
        nom = str(payload.get("filename") or "").strip() or "sans nom"
        cree = str(payload.get("created_at") or "").strip() or datetime.now().isoformat(timespec="seconds")

        with self.connect() as conn:
            existant = conn.execute(
                "SELECT id FROM jobs WHERE owner_id = ? AND filename = ? AND created_at = ?",
                (owner_id, nom, cree),
            ).fetchone()
            if existant:
                return int(existant["id"]), False

            cursor = conn.execute(
                "INSERT INTO jobs (owner_id, filename, duration_seconds, model, "
                "language, status, chunk_count, context_json, title, transcript, "
                "speaker_map_json, technical_terms_json, cloud_cost_usd, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'fr', 'termine', 1, '{}', ?, ?, ?, ?, ?, ?, ?)",
                (
                    owner_id,
                    nom,
                    float(payload.get("duration_seconds") or 0),
                    str(payload.get("model") or ""),
                    str(payload.get("title") or ""),
                    str(payload.get("transcript") or ""),
                    json.dumps(payload.get("speakers") or {}, ensure_ascii=False),
                    json.dumps(payload.get("technical_terms") or [], ensure_ascii=False),
                    float(payload.get("cost_usd") or 0),
                    cree,
                    cree,
                ),
            )
            job_id = int(cursor.lastrowid)

        segments = payload.get("segments") or []
        if segments:
            self.replace_segments(job_id, segments)
        termes = payload.get("technical_terms") or []
        if termes:
            # Le vocabulaire d'équipe hérite de tout l'historique : à la
            # bascule, les suggestions ne partent pas de zéro.
            self.record_vocabulary([str(t) for t in termes])
        return job_id, True

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    # États d'une réunion dans la bibliothèque. « actif » est le défaut :
    # une archive ou une corbeille qu'on voit par accident n'aide
    # personne.
    ETATS = {
        "actif": "deleted_at IS NULL AND archived_at IS NULL",
        "archive": "deleted_at IS NULL AND archived_at IS NOT NULL",
        "corbeille": "deleted_at IS NOT NULL",
        "tout": "1 = 1",
    }

    # Les colonnes par lesquelles la bibliothèque se trie. La date qui compte
    # est celle de la réunion ; à défaut, celle du dépôt. Une liste fermée :
    # le nom de colonne vient de la requête, il ne doit pas pouvoir être
    # autre chose.
    SORTS = {
        "date": "COALESCE(meeting_date, created_at)",
        "title": "COALESCE(NULLIF(title, ''), filename) COLLATE NOCASE",
        "duration": "duration_seconds",
        "status": "status",
        "cost": "cloud_cost_usd",
    }

    def list_jobs(
        self,
        owner_id: int,
        limit: int = 100,
        etat: str = "actif",
        *,
        sort: str = "date",
        descending: bool = True,
        offset: int = 0,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Une page de la bibliothèque, triée par le serveur.

        Trier côté navigateur ne marchait qu'en apparence : le serveur ne
        rendait que les 100 dernières réunions *créées*, et cent fichiers
        récupérés d'un coup suffisaient à faire disparaître tout le reste.
        """
        filtre, valeurs = self._filtre(owner_id, etat, status)
        ordre = self.SORTS.get(sort, self.SORTS["date"])
        sens = "DESC" if descending else "ASC"
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE {filtre} "
                f"ORDER BY {ordre} {sens}, id {sens} LIMIT ? OFFSET ?",
                (*valeurs, limit, max(0, offset)),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_jobs(self, owner_id: int, etat: str = "actif", status: str | None = None) -> int:
        filtre, valeurs = self._filtre(owner_id, etat, status)
        with self.connect() as conn:
            return int(conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE {filtre}", valeurs
            ).fetchone()[0])

    def _filtre(self, owner_id: int, etat: str, status: str | None) -> tuple[str, tuple]:
        """Le WHERE d'une page de la bibliothèque. Le statut, s'il y en a
        un, resserre l'état : « Récupérées » se lit dans la bibliothèque,
        pas à côté."""
        filtre = f"owner_id = ? AND {self.ETATS.get(etat, self.ETATS['actif'])}"
        if not status:
            return filtre, (owner_id,)
        return f"{filtre} AND status = ?", (owner_id, status)

    # -- corbeille et archives -------------------------------------------

    def _marquer(self, job_id: int, champ: str, valeur: str | None) -> None:
        with self.connect() as conn:
            conn.execute(
                f"UPDATE jobs SET {champ} = ?, updated_at = ? WHERE id = ?",
                (valeur, datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def jeter_job(self, job_id: int) -> None:
        """À la corbeille : réversible, et purgée après le délai."""
        self._marquer(job_id, "deleted_at", datetime.now().isoformat(timespec="seconds"))

    def archiver_job(self, job_id: int) -> None:
        """Hors de la bibliothèque, mais intacte et cherchable."""
        self._marquer(job_id, "archived_at", datetime.now().isoformat(timespec="seconds"))

    def restaurer_job(self, job_id: int) -> None:
        """Ressort d'archive comme de corbeille : un seul geste à retenir."""
        with self.connect() as conn:
            changed = conn.execute(
                "UPDATE jobs SET deleted_at = NULL, archived_at = NULL, "
                "updated_at = ? WHERE id = ? AND purge_pending = 0",
                (datetime.now().isoformat(timespec="seconds"), job_id),
            ).rowcount
        if not changed:
            raise TrashPurgeConflict("La suppression définitive empêche de restaurer cette réunion.")

    @contextmanager
    def reserve_trash_purge(self, job_id: int) -> Iterator[tuple[str | None, bool]]:
        """Reserve the media before contacting storage. Never hold SQLite during network I/O.

        Only purges share the process lock. A retry can recover a durable marker
        after a worker crash, without racing a worker still removing the media.
        """
        with self.path.with_name(self.path.name + ".purge.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise TrashPurgeConflict("Une suppression est déjà en cours. Réessaie dans un instant.") from exc
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                job = conn.execute("SELECT video_file_id, deleted_at, purge_pending FROM jobs WHERE id = ?",
                                   (job_id,)).fetchone()
                if not job or not job["deleted_at"]:
                    raise TrashPurgeConflict("Cette réunion a quitté la corbeille.")
                if self.has_archive_copy(job_id):
                    raise PilotRetentionRequired(
                        "Réunion conservée dans la corbeille. Le responsable de conservation doit retirer ses copies pilotes."
                    )
                conn.execute("UPDATE jobs SET purge_pending = 1 WHERE id = ?", (job_id,))
            yield job["video_file_id"], bool(job["purge_pending"])

    def release_trash_purge(self, job_id: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE jobs SET purge_pending = 0 WHERE id = ?", (job_id,))

    def supprimer_job(self, job_id: int) -> None:
        """Suppression définitive, index de recherche compris.

        `ON DELETE CASCADE` emporte les fenêtres et les segments, mais
        pas la table FTS, qui est virtuelle et ignore les clés
        étrangères : l'oublier laisserait la réunion trouvable après sa
        suppression."""
        with self.connect() as conn:
            conn.execute("DELETE FROM segments_fts WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def ouvrir_envoi_video(self, job_id: int, session: str, taille: int) -> str:
        """La vidéo déjà là, s'il y en a une, reste lisible jusqu'à ce que
        la nouvelle soit entière : un envoi abandonné ne la perd pas."""
        upload_id = secrets.token_hex(16)
        with self.connect() as conn:
            changed = conn.execute(
                "UPDATE jobs SET video_session = ?, video_bytes = ?, video_received = 0, "
                "video_upload_id = ? WHERE id = ? AND purge_pending = 0", (session, int(taille), upload_id, job_id),
            ).rowcount
        if not changed:
            raise TrashPurgeConflict("Cette réunion est en cours de suppression.")
        return upload_id

    # -- migration Drive → Cloud Storage --------------------------------

    def videos_a_migrer(self) -> list[dict]:
        """Références Drive actives dont le transfert est terminé."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, video_file_id, video_stored_bytes AS video_bytes FROM jobs "
                "WHERE trim(video_file_id) != '' AND deleted_at IS NULL AND video_uploaded_at IS NOT NULL "
                "AND video_stored_bytes > 0 AND COALESCE(video_session, '') = '' "
                "AND instr(video_file_id, ':') = 0 ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def prepare_archive_copy(self, job: dict, object_name: str) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE id = ? AND video_file_id = ? AND video_stored_bytes = ? "
                "AND deleted_at IS NULL AND COALESCE(video_session, '') = '' AND video_uploaded_at IS NOT NULL",
                (job["id"], job["video_file_id"], job["video_bytes"]),
            ).fetchone()
            if not active:
                return False
            conn.execute(
                "INSERT INTO storage_archive_attempts (object_name, job_id, drive_id, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(object_name) DO UPDATE SET drive_id = excluded.drive_id "
                "WHERE storage_archive_attempts.job_id = excluded.job_id AND storage_archive_attempts.drive_id IS NULL",
                (object_name, job["id"], job["video_file_id"], datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        return True

    def has_archive_copy(self, job_id: int) -> bool:
        # Keep the caller's write reservation when reading inside a transaction.
        return self._conn().execute(
            "SELECT 1 FROM storage_migrations WHERE job_id = ? "
            "UNION ALL SELECT 1 FROM storage_archive_attempts WHERE job_id = ? LIMIT 1",
            (job_id, job_id),
        ).fetchone() is not None

    def media_in_use(self, file_id: str, *, excluding_job: int = 0) -> bool:
        """Check current media and both pilot ledgers in the same snapshot."""
        with self.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM jobs WHERE video_file_id = ? AND id != ? "
                "UNION ALL SELECT 1 FROM storage_migrations WHERE drive_id = ? OR gcs_id = ? "
                "UNION ALL SELECT 1 FROM storage_archive_attempts WHERE drive_id = ? LIMIT 1",
                (file_id, excluding_job, file_id, file_id, file_id),
            ).fetchone() is not None

    def basculer_video(self, job_id: int, drive_id: str, gcs_id: str, taille: int, md5: str, object_name: str) -> bool:
        """Remplace l'identifiant Drive par l'objet GCS, si personne n'a
        changé la vidéo entre-temps. ``False`` : la copie est orpheline."""
        with self.connect() as conn:
            changed = conn.execute(
                "UPDATE jobs SET video_file_id = ? WHERE id = ? AND video_file_id = ? "
                "AND COALESCE(video_session, '') = '' AND deleted_at IS NULL "
                "AND video_uploaded_at IS NOT NULL AND video_stored_bytes = ?",
                (gcs_id, job_id, drive_id, taille),
            ).rowcount
            if changed:
                conn.execute("DELETE FROM storage_archive_attempts WHERE object_name = ? AND job_id = ?",
                             (object_name, job_id))
                conn.execute(
                    "INSERT OR REPLACE INTO storage_migrations "
                    "(job_id, drive_id, gcs_id, size_bytes, md5, migrated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (job_id, drive_id, gcs_id, taille, md5,
                     datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
        return bool(changed)

    def video_migration(self, job_id: int, file_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM storage_migrations WHERE job_id = ? AND (drive_id = ? OR gcs_id = ?)",
                (job_id, file_id, file_id),
            ).fetchone()
        return dict(row) if row else None

    def restore_drive_video(self, migration: dict) -> bool:
        with self.connect() as conn:
            changed = conn.execute(
                "UPDATE jobs SET video_file_id = ? WHERE id = ? AND video_file_id = ? "
                "AND video_stored_bytes = ? AND deleted_at IS NULL AND COALESCE(video_session, '') = '' "
                "AND EXISTS (SELECT 1 FROM storage_migrations WHERE job_id = ? AND gcs_id = ? "
                "AND drive_id = ? AND drive_deleted_at IS NULL)",
                (migration["drive_id"], migration["job_id"], migration["gcs_id"], migration["size_bytes"],
                 migration["job_id"], migration["gcs_id"], migration["drive_id"]),
            ).rowcount
            if changed:
                conn.execute(
                    "UPDATE storage_migrations SET restored_at = ? WHERE job_id = ? AND gcs_id = ?",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), migration["job_id"], migration["gcs_id"]),
                )
        return bool(changed)

    def attach_recovered_video(self, job_id: int, file_id: str, size: int) -> bool:
        """Publish a server-side copy only while the meeting still has no recording."""
        with self.connect() as conn:
            result = conn.execute(
                "UPDATE jobs SET video_file_id = ?, video_stored_bytes = NULLIF(?, 0), "
                "video_bytes = ?, video_session = NULL, video_received = NULL, video_upload_id = NULL, "
                "video_uploaded_at = ? WHERE id = ? AND purge_pending = 0 AND video_file_id IS NULL AND video_session IS NULL",
                (file_id, size, size, datetime.now().isoformat(timespec="seconds"), job_id),
            )
            return result.rowcount == 1

    def remember_stored_size(self, job_id: int, file_id: str, size: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE jobs SET video_stored_bytes = ?
                   WHERE id = ? AND video_file_id = ? AND video_stored_bytes IS NULL""",
                (size, job_id, file_id),
            )

    def compter_lecture_video(self, job_id: int) -> None:
        """Chaque lecture est comptée : en stockage froid, c'est elle qui
        coûte. Le chiffre servira le jour où GCS la facturera vraiment."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET video_lectures = video_lectures + 1 WHERE id = ?",
                (job_id,),
            )

    def corbeille_perimee(self, jours: int) -> list[int]:
        """Les réunions jetées depuis plus de ``jours`` jours."""
        if jours <= 0:
            return []
        limite = (datetime.now() - timedelta(days=jours)).isoformat(timespec="seconds")
        with self.connect() as conn:
            return [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM jobs WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                    (limite,),
                )
            ]

    def renommer_interlocuteurs(self, job_id: int, carte: dict[str, str]) -> dict[str, str]:
        """Applique les noms choisis aux répliques, pas seulement à la carte.

        Enregistrer « Intervenant 2 → Steeve Ouinet » ne changeait que la
        table de correspondance : les répliques gardaient leur étiquette,
        et rien ne semblait s'être passé. Les segments, l'index de
        recherche et le texte sont réécrits ; la carte redevient
        l'identité des noms actuels, pour qu'un second renommage parte de
        ce qu'on voit.

        Le texte est corrigé en place plutôt que régénéré : celui des
        réunions reprises du Mac ne vient pas des segments.
        """
        renommages = {
            ancien: nouveau.strip()
            for ancien, nouveau in (carte or {}).items()
            if nouveau and nouveau.strip() and nouveau.strip() != ancien
        }
        job = self.get_job(job_id) or {}
        if renommages:
            segments = [
                {"start": s["start_second"], "end": s["end_second"],
                 "speaker": renommages.get(s["speaker"] or "", s["speaker"] or ""),
                 "text": s["text"]}
                for s in self.segments_for_job(job_id)
            ]
            self.replace_segments(job_id, segments)
            texte = job.get("transcript") or ""
            for ancien, nouveau in renommages.items():
                # En tête de ligne, après un éventuel horodatage entre
                # crochets : « Intervenant 2 : » comme « [00:12] Intervenant 2: ».
                motif = re.compile(
                    r"(^|\n)((?:\[[^\]\n]*\]\s*)?)" + re.escape(ancien) + r"(\s*:)"
                )
                texte = motif.sub(lambda m: f"{m.group(1)}{m.group(2)}{nouveau}{m.group(3)}", texte)
            with self.connect() as conn:
                conn.execute("UPDATE jobs SET transcript = ? WHERE id = ?", (texte, job_id))
        noms = [
            (nouveau.strip() or ancien)
            for ancien, nouveau in (carte or {}).items()
        ]
        nouvelle_carte = {nom: nom for nom in dict.fromkeys(noms)}
        self.update_job_context(job_id, speakers=nouvelle_carte)
        return nouvelle_carte

    def set_meeting_date(self, job_id: int, date_iso: str | None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET meeting_date = ?, updated_at = ? WHERE id = ?",
                (meeting_date_utc(date_iso), datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def noter_depot_odoo(self, job_id: int, issue: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET odoo_depot_json = ? WHERE id = ?",
                (json.dumps(issue or {}, ensure_ascii=False), job_id),
            )

    def reserver_finalisation(self, job_id: int) -> bool:
        """Réserve la fusion finale, atomiquement.

        Vrai pour le premier qui demande, faux pour les suivants : deux
        fenêtres qui terminent ensemble ne doivent pas fusionner deux
        fois (et déposer deux notes dans Odoo)."""
        with self.connect() as conn:
            curseur = conn.execute(
                "UPDATE jobs SET status = 'finalisation', updated_at = ? "
                "WHERE id = ? AND status NOT IN ('finalisation', 'termine')",
                (datetime.now().isoformat(timespec="seconds"), job_id),
            )
            return curseur.rowcount == 1

    def set_job_status(
        self, job_id: int, status: str, *, error: str | None = None
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, error_message = ?, updated_at = ? "
                "WHERE id = ?",
                (status, error, datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def finish_job(
        self,
        job_id: int,
        *,
        title: str,
        transcript: str,
        speakers: dict[str, str],
        technical_terms: list[str],
        uncertain: list[dict[str, Any]] | None = None,
        cost_usd: float,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'termine', title = ?, transcript = ?, "
                "speaker_map_json = ?, technical_terms_json = ?, "
                "uncertain_json = ?, cloud_cost_usd = ?, "
                "error_message = NULL, updated_at = ? WHERE id = ?",
                (
                    title,
                    transcript,
                    json.dumps(speakers, ensure_ascii=False),
                    json.dumps(technical_terms, ensure_ascii=False),
                    json.dumps(uncertain or [], ensure_ascii=False),
                    float(cost_usd),
                    datetime.now().isoformat(timespec="seconds"),
                    job_id,
                ),
            )

    # -- segments (fenêtres) -------------------------------------------

    def chunks_for_job(self, job_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_chunks WHERE job_id = ? ORDER BY idx", (job_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def set_chunk_status(
        self,
        job_id: int,
        idx: int,
        status: str,
        *,
        error: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE job_chunks SET status = ?, error = ?, result_json = "
                "COALESCE(?, result_json), updated_at = ? WHERE job_id = ? AND idx = ?",
                (
                    status,
                    error,
                    json.dumps(result, ensure_ascii=False) if result else None,
                    datetime.now().isoformat(timespec="seconds"),
                    job_id,
                    idx,
                ),
            )

    def mark_chunk_started(self, job_id: int, idx: int, started: bool = True) -> None:
        """Horodate la prise en charge par Gemini — ou l'efface quand la
        fenêtre revient faire la queue (nouvel envoi)."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE job_chunks SET started_at = ? WHERE job_id = ? AND idx = ?",
                (
                    datetime.now().isoformat(timespec="seconds") if started else None,
                    job_id,
                    idx,
                ),
            )

    def chunk_durations(self, model: str, limit: int = 200) -> list[tuple[float, float]]:
        """(secondes d'audio, secondes de transcription) des dernières
        fenêtres transcrites par ce modèle : de quoi estimer les suivantes."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT c.end_second - c.start_second AS audio, "
                "(julianday(c.updated_at) - julianday(c.started_at)) * 86400 AS duree "
                "FROM job_chunks c JOIN jobs j ON j.id = c.job_id "
                "WHERE c.status = 'termine' AND c.started_at IS NOT NULL AND j.model = ? "
                "ORDER BY c.updated_at DESC LIMIT ?",
                (model, limit),
            ).fetchall()
            return [(float(r["audio"]), float(r["duree"])) for r in rows]

    def replace_segments(self, job_id: int, segments: list[dict[str, Any]]) -> None:
        rows = [
            (
                job_id,
                float(s.get("start") or 0.0),
                float(s.get("end") or 0.0),
                str(s.get("speaker") or ""),
                str(s.get("text") or ""),
            )
            for s in segments
        ]
        with self.connect() as conn:
            conn.execute("DELETE FROM transcription_segments WHERE job_id = ?", (job_id,))
            conn.executemany(
                "INSERT INTO transcription_segments (job_id, start_second, "
                "end_second, speaker, text) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            # L'index plein texte suit dans la même transaction : une
            # recherche ne doit jamais ramener une phrase qui n'existe plus.
            conn.execute("DELETE FROM segments_fts WHERE job_id = ?", (job_id,))
            conn.executemany(
                "INSERT INTO segments_fts (text, job_id, start_second, speaker) "
                "VALUES (?, ?, ?, ?)",
                [(text, job_id, start, speaker) for _, start, _, speaker, text in rows],
            )

    def segments_for_job(self, job_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT start_second, end_second, speaker, text FROM "
                "transcription_segments WHERE job_id = ? ORDER BY start_second, id",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def recover_interrupted_processing(self) -> None:
        """Le serveur mono-instance a redémarré : ses anciennes tâches n'existent plus."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE job_chunks SET status = 'erreur', started_at = NULL, error = ? "
                "WHERE status = 'en_cours' AND job_id IN "
                "(SELECT id FROM jobs WHERE deleted_at IS NULL AND status != 'cancelled')",
                ("Traitement interrompu par un redémarrage. Reprends cette partie.",),
            )
            conn.execute("UPDATE jobs SET status = 'en_attente' "
                         "WHERE status = 'en_cours' AND deleted_at IS NULL")
            conn.execute("UPDATE jobs SET status = 'a_finaliser' "
                         "WHERE status = 'finalisation' AND deleted_at IS NULL")

    def claim_chunk_upload(self, job_id: int, idx: int) -> bool:
        """Deux onglets ne doivent ni payer ni écraser la même fenêtre."""
        with self.connect() as conn:
            result = conn.execute(
                "UPDATE job_chunks SET status = 'en_cours', error = NULL "
                "WHERE job_id = ? AND idx = ? AND status NOT IN ('termine', 'en_cours') "
                "AND EXISTS (SELECT 1 FROM jobs WHERE id = ? AND deleted_at IS NULL "
                "AND status != 'cancelled')", (job_id, idx, job_id),
            )
            return result.rowcount == 1

    def reset_chunk(self, job_id: int, idx: int) -> None:
        """Remet une fenêtre à l'état attendu pour que le navigateur la
        réencode. C'est le mécanisme derrière « relancer cette fenêtre » :
        sur une réunion de huit fenêtres dont trois ont échoué, rien ne
        justifie de repayer les cinq qui sont passées."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE job_chunks SET status = 'attendu', error = NULL, "
                "result_json = NULL, started_at = NULL, updated_at = ? "
                "WHERE job_id = ? AND idx = ?",
                (datetime.now().isoformat(timespec="seconds"), job_id, idx),
            )

    def archive_current_version(self, job_id: int) -> None:
        """Empile la transcription en place dans l'historique avant qu'une
        relance ne l'écrase. Sans cela, relancer une réunion pour corriger
        une fenêtre détruirait le travail déjà validé dessus."""
        job = self.get_job(job_id)
        if not job or not (job.get("transcript") or "").strip():
            return
        versions = json.loads(job.get("previous_versions_json") or "[]")
        versions.insert(
            0,
            {
                "archived_at": datetime.now().isoformat(timespec="seconds"),
                "title": job.get("title") or "",
                "transcript": job.get("transcript") or "",
                "speaker_map_json": job.get("speaker_map_json"),
                "technical_terms_json": job.get("technical_terms_json"),
                "cloud_cost_usd": job.get("cloud_cost_usd") or 0.0,
                # Les répliques horodatées : sans elles, une version se lit
                # mais ne se restaure qu'à condition d'avoir la même forme
                # que le texte en place.
                "segments": [
                    {"start": s["start_second"], "end": s["end_second"],
                     "speaker": s["speaker"], "text": s["text"]}
                    for s in self.segments_for_job(job_id)
                ],
            },
        )
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET previous_versions_json = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(versions[:10], ensure_ascii=False),
                    datetime.now().isoformat(timespec="seconds"),
                    job_id,
                ),
            )

    @staticmethod
    def repliques_de_version(
        version: dict[str, Any], en_place: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """Les répliques d'une version, ou ``None`` si elles sont perdues.

        Les versions d'avant n'ont gardé que le texte « Nom : réplique ».
        Une relecture ne change que les noms et les mots, pas le découpage :
        quand le texte a autant de lignes que la transcription en place a
        de répliques, les horodatages en place lui vont.
        """
        if version.get("segments"):
            return list(version["segments"])
        lignes = [l for l in (version.get("transcript") or "").splitlines() if l.strip()]
        if not lignes or len(lignes) != len(en_place):
            return None
        repliques = []
        for ligne, seg in zip(lignes, en_place):
            nom, separateur, texte = ligne.partition(" : ")
            if not separateur:
                nom, texte = "", ligne
            repliques.append({"start": seg["start_second"], "end": seg["end_second"],
                              "speaker": nom.strip(), "text": texte.strip()})
        return repliques

    def restaurer_version(self, job_id: int, rang: int) -> dict[str, Any]:
        """Remet une version en place. Celle qu'elle remplace rejoint
        l'historique : revenir en arrière se défait de la même façon."""
        job = self.get_job(job_id)
        versions = json.loads((job or {}).get("previous_versions_json") or "[]")
        if not job or not 0 <= rang < len(versions):
            raise KeyError(rang)
        version = versions[rang]
        repliques = self.repliques_de_version(version, self.segments_for_job(job_id))
        if repliques is None:
            raise ValueError("Cette version n'a gardé que son texte.")
        self.archive_current_version(job_id)
        # La version restaurée quitte l'historique : elle est en place, la
        # garder aussi dans la liste la montrerait deux fois.
        versions = json.loads(self.get_job(job_id).get("previous_versions_json") or "[]")
        del versions[rang + 1]
        maintenant = datetime.now().isoformat(timespec="seconds")
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET title = ?, transcript = ?, speaker_map_json = ?, "
                "technical_terms_json = ?, previous_versions_json = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    version.get("title") or "",
                    version.get("transcript") or "",
                    version.get("speaker_map_json") or "{}",
                    version.get("technical_terms_json") or "[]",
                    json.dumps(versions, ensure_ascii=False),
                    maintenant,
                    job_id,
                ),
            )
        self.replace_segments(job_id, repliques)
        return version

    def update_job_context_json(self, job_id: int, contexte: dict[str, Any]) -> None:
        """Le contexte retenu pour cette réunion, après coup.

        Recoller un autre dossier Odoo change le contexte : le garder
        permet de relancer un enrichissement sans redemander Odoo."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET context_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(contexte, ensure_ascii=False),
                 datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def set_uncertain(self, job_id: int, passages: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET uncertain_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(passages or [], ensure_ascii=False),
                 datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def update_job_context(
        self,
        job_id: int,
        *,
        title: str | None = None,
        speakers: dict[str, str] | None = None,
        technical_terms: list[str] | None = None,
    ) -> None:
        """Édition de la fiche par l'utilisateur. Chaque champ absent est
        laissé tel quel — un formulaire partiel ne doit pas effacer ce
        qu'il n'affichait pas."""
        sets: list[str] = []
        values: list[Any] = []
        if title is not None:
            sets.append("title = ?")
            values.append(title.strip())
        if speakers is not None:
            sets.append("speaker_map_json = ?")
            values.append(json.dumps(speakers, ensure_ascii=False))
        if technical_terms is not None:
            sets.append("technical_terms_json = ?")
            values.append(json.dumps(technical_terms, ensure_ascii=False))
        if not sets:
            return
        sets.append("updated_at = ?")
        values.extend([datetime.now().isoformat(timespec="seconds"), job_id])
        with self.connect() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", values)

    def set_transcript(self, job_id: int, transcript: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET transcript = ?, updated_at = ? WHERE id = ?",
                (transcript, datetime.now().isoformat(timespec="seconds"), job_id),
            )

    def search_segments(
        self, owner_id: int, query: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Recherche plein texte dans les transcriptions de l'utilisateur.

        La requête est découpée en termes, chacun cité, pour qu'une
        apostrophe ou un tiret ne soit pas lu comme de la syntaxe FTS —
        « l'équipe » ferait sinon une erreur d'analyse plutôt qu'une
        recherche.
        """
        terms = [t for t in re.split(r"\s+", (query or "").strip()) if t]
        if not terms:
            return []
        match = " ".join('"' + t.replace('"', '""') + '"' for t in terms)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT f.job_id, f.start_second, f.speaker, f.text, "
                "       j.title, j.filename "
                "FROM segments_fts f JOIN jobs j ON j.id = f.job_id "
                # Une réunion à la corbeille ne doit plus ressortir ;
                # une archive, si — c'est tout l'intérêt d'archiver
                # plutôt que de jeter.
                "WHERE segments_fts MATCH ? AND j.owner_id = ? "
                "  AND j.deleted_at IS NULL "
                "ORDER BY rank LIMIT ?",
                (match, owner_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # -- onboarding ------------------------------------------------------

    def onboarding_state(self, user_id: int) -> dict[str, bool]:
        """Où en est la personne de ses premiers pas : chaque étape se lit
        dans ce qu'elle a fait, pas dans une case qu'elle aurait cochée."""
        with self.connect() as conn:
            user = conn.execute(
                "SELECT odoo_login, odoo_key_chiffree, onboarding_dismissed_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            mac = conn.execute(
                "SELECT 1 FROM enrolements WHERE owner_id = ? LIMIT 1", (user_id,)
            ).fetchone()
            job = conn.execute("SELECT 1 FROM jobs WHERE owner_id = ? LIMIT 1", (user_id,)).fetchone()
        return {
            "odoo": bool(user and user["odoo_login"] and user["odoo_key_chiffree"]),
            "mac": bool(mac),
            "transcription": bool(job),
            "dismissed": bool(user and user["onboarding_dismissed_at"]),
        }

    def dismiss_onboarding(self, user_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET onboarding_dismissed_at = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), user_id),
            )

    # -- Google account and history recovery ----------------------------

    def save_google_account(self, user_id: int, email: str, refresh_token_enc: str, scope: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO google_accounts (user_id, email, refresh_token_enc, scope, connected_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET email = excluded.email, "
                "refresh_token_enc = excluded.refresh_token_enc, scope = excluded.scope, "
                "connected_at = excluded.connected_at",
                (user_id, email, refresh_token_enc, scope, datetime.now().isoformat(timespec="seconds")),
            )

    def google_account(self, user_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM google_accounts WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def delete_google_account(self, user_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM google_accounts WHERE user_id = ?", (user_id,))

    def save_oauth_state(self, state: str, user_id: int, verifier: str) -> None:
        maintenant = datetime.now()
        with self.connect() as conn:
            # Les demandes abandonnées ne s'accumulent pas.
            conn.execute(
                "DELETE FROM oauth_states WHERE created_at < ?",
                ((maintenant - timedelta(minutes=15)).isoformat(timespec="seconds"),),
            )
            conn.execute(
                "INSERT INTO oauth_states (state, user_id, verifier, created_at) VALUES (?, ?, ?, ?)",
                (state, user_id, verifier, maintenant.isoformat(timespec="seconds")),
            )

    def pop_oauth_state(self, state: str, user_id: int) -> str | None:
        """Le vérificateur d'une demande en cours, consommé : un état ne sert
        qu'une fois, et seulement à celui qui l'a demandé, dans le quart
        d'heure."""
        limite = (datetime.now() - timedelta(minutes=15)).isoformat(timespec="seconds")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT verifier FROM oauth_states WHERE state = ? AND user_id = ? AND created_at >= ?",
                (state, user_id, limite),
            ).fetchone()
            conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
        return row["verifier"] if row else None

    def save_oidc_login(self, state: str, nonce: str, verifier: str, next_path: str) -> None:
        now = datetime.now()
        with self.connect() as conn:
            conn.execute("DELETE FROM oidc_logins WHERE created_at < ?",
                         ((now - timedelta(minutes=10)).isoformat(timespec="seconds"),))
            conn.execute(
                "INSERT INTO oidc_logins (state, nonce, verifier, next_path, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (state, nonce, verifier, next_path, now.isoformat(timespec="seconds")),
            )

    def pop_oidc_login(self, state: str) -> dict | None:
        """A sign-in request, consumed: one use, within ten minutes."""
        limit = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT nonce, verifier, next_path FROM oidc_logins "
                "WHERE state = ? AND created_at >= ?", (state, limit),
            ).fetchone()
            conn.execute("DELETE FROM oidc_logins WHERE state = ?", (state,))
        return dict(row) if row else None

    def open_web_session(self, user_id: int, hours: float) -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with self.connect() as conn:
            conn.execute("DELETE FROM web_sessions WHERE expires_at < ?",
                         (now.isoformat(timespec="seconds"),))
            conn.execute(
                "INSERT INTO web_sessions (token_hash, user_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (hashlib.sha256(token.encode()).hexdigest(), user_id,
                 now.isoformat(timespec="seconds"),
                 (now + timedelta(hours=hours)).isoformat(timespec="seconds")),
            )
        return token

    def user_for_web_session(self, token: str) -> int | None:
        if not token:
            return None
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT user_id FROM web_sessions WHERE token_hash = ? AND expires_at >= ?",
                (hashlib.sha256(token.encode()).hexdigest(), now),
            ).fetchone()
        return int(row["user_id"]) if row else None

    def close_web_session(self, token: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM web_sessions WHERE token_hash = ?",
                         (hashlib.sha256(token.encode()).hexdigest(),))

    def dismiss_recovery(self, user_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET recovery_dismissed_at = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), user_id),
            )

    def recovery_dismissed(self, user_id: int) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT recovery_dismissed_at FROM users WHERE id = ?", (user_id,)).fetchone()
        return bool(row and row["recovery_dismissed_at"])

    def recovered_sources(self, source: str) -> dict[str, dict[str, Any]]:
        """Ce qui a déjà été récupéré depuis une source, par identifiant
        externe, avec l'adresse de qui l'a fait."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT r.*, u.email AS user_email FROM recovered_sources r "
                "JOIN users u ON u.id = r.user_id WHERE r.source = ?",
                (source,),
            ).fetchall()
        return {row["external_id"]: dict(row) for row in rows}

    def recovered_checksums(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT r.*, u.email AS user_email FROM recovered_sources r "
                "JOIN users u ON u.id = r.user_id WHERE r.checksum IS NOT NULL",
            ).fetchall()
        return {row["checksum"]: dict(row) for row in rows}

    def record_recovered(
        self, *, source: str, external_id: str, checksum: str | None, size_bytes: int | None,
        name: str, job_id: int | None, user_id: int,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO recovered_sources (source, external_id, checksum, size_bytes, name, job_id, "
                "user_id, recovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (source, external_id, checksum, size_bytes, name, job_id, user_id,
                 datetime.now().isoformat(timespec="seconds")),
            )
            return int(cur.lastrowid)

    def mark_original_trashed(self, source: str, external_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE recovered_sources SET original_trashed_at = ? WHERE source = ? AND external_id = ?",
                (datetime.now().isoformat(timespec="seconds"), source, external_id),
            )

    def mobile_job(self, owner_id: int, sha256: str) -> dict[str, Any] | None:
        """The meeting already created for this recording from a phone:
        creating an upload twice must not create two meetings."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE owner_id = ? AND deleted_at IS NULL "
                "AND json_extract(context_json, '$.recovered_from') = 'mobile' "
                "AND json_extract(context_json, '$.checksum') = ? "
                "ORDER BY (video_file_id IS NOT NULL AND video_session IS NULL) DESC, "
                "(video_session IS NOT NULL) DESC, id LIMIT 1",
                (owner_id, sha256),
            ).fetchone()
        return dict(row) if row else None

    def record_upload_receipt(
        self, job_id: int, session: str, previous: int, received: int, file_id: str | None,
    ) -> bool:
        """Commit a receipt only if no concurrent request has advanced or replaced this upload."""
        with self.connect() as conn:
            result = conn.execute(
                "UPDATE jobs SET video_received = ?, "
                "video_file_id = COALESCE(?, video_file_id), "
                "video_stored_bytes = COALESCE(?, video_stored_bytes), "
                "video_uploaded_at = COALESCE(?, video_uploaded_at), "
                "video_session = ? "
                "WHERE id = ? AND purge_pending = 0 AND video_session = ? AND COALESCE(video_received, 0) = ?",
                (received, file_id, received if file_id else None,
                 datetime.now().isoformat(timespec="seconds") if file_id else None,
                 None if file_id else session, job_id, session, previous),
            )
            return result.rowcount == 1

    def unfinished_mac_job(self, owner_id: int, checksum: str) -> dict[str, Any] | None:
        """La réunion créée pour un envoi depuis le Mac et restée sans
        vidéo : onglet fermé, réseau perdu."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE owner_id = ? AND deleted_at IS NULL "
                "AND status = 'recovered' AND video_file_id IS NULL "
                "AND json_extract(context_json, '$.recovered_from') = 'mac' "
                "AND json_extract(context_json, '$.checksum') = ? ORDER BY id LIMIT 1",
                (owner_id, checksum),
            ).fetchone()
        return dict(row) if row else None

    def library_fingerprints(self) -> list[dict[str, Any]]:
        """Nom de fichier, durée et date de toutes les réunions, tous comptes
        confondus : de quoi reconnaître un enregistrement déjà transcrit
        sous un autre chemin (l'app macOS, un envoi à la main)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, owner_id, filename, duration_seconds, video_stored_bytes AS video_bytes, "
                "COALESCE(meeting_date, created_at) AS quand FROM jobs"
            ).fetchall()
        return [dict(r) for r in rows]

    def library_transcripts(self, known: dict[int, str]) -> list[dict[str, Any]]:
        """Les réunions transcrites, tous comptes confondus, avec leur
        texte — sauf pour celles que l'appelant connaît déjà à cette
        version (`known` : identifiant → `updated_at`). De quoi reconnaître
        une transcription collée dans Odoo sans relire toute la
        bibliothèque à chaque inventaire."""
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT j.id, j.owner_id, u.email AS owner_email, j.title, j.odoo_message_id, "
                "j.updated_at FROM jobs j JOIN users u ON u.id = j.owner_id "
                "WHERE j.deleted_at IS NULL "
                "AND (COALESCE(j.transcript, '') != '' OR j.odoo_message_id IS NOT NULL)"
            ).fetchall()]
            a_lire = [r["id"] for r in rows if r["id"] not in known or known[r["id"]] != r["updated_at"]]
            textes = {
                r["id"]: r["transcript"] or ""
                for r in conn.execute(
                    f"SELECT id, transcript FROM jobs WHERE id IN ({','.join('?' * len(a_lire))})", a_lire,
                ).fetchall()
            } if a_lire else {}
        for row in rows:
            if row["id"] in textes:
                row["transcript"] = textes[row["id"]]
        return rows

    def set_odoo_link(
        self, job_id: int, *, model: str, record_id: int, message_id: int | None,
        name: str | None = None,
    ) -> None:
        """Link a meeting to an Odoo record.

        The cached record name survives a call that doesn't know it, as
        long as the record stays the same; pointing at another record
        drops it, so a stale name is never shown next to a new record.
        """
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET odoo_record_name = CASE "
                "WHEN ? IS NOT NULL THEN ? "
                "WHEN odoo_model = ? AND odoo_record_id = ? THEN odoo_record_name "
                "ELSE NULL END, "
                "odoo_model = ?, odoo_record_id = ?, "
                "odoo_message_id = ?, odoo_published_at = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    name or None, name or None, model, record_id,
                    model,
                    record_id,
                    message_id,
                    datetime.now().isoformat(timespec="seconds") if message_id else None,
                    datetime.now().isoformat(timespec="seconds"),
                    job_id,
                ),
            )

    def set_odoo_record_name(
        self, job_id: int, *, model: str, record_id: int, name: str
    ) -> None:
        """Cache a record name fetched later, unless the link moved meanwhile."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET odoo_record_name = ? "
                "WHERE id = ? AND odoo_model = ? AND odoo_record_id = ?",
                (name, job_id, model, record_id),
            )

    # -- jetons d'API ---------------------------------------------------

    def create_api_token(self, owner_id: int, name: str) -> tuple[int, str]:
        """Fabrique un jeton et n'en garde que l'empreinte.

        Renvoie ``(id, jeton en clair)`` — la seule fois où la valeur
        existe. L'appelant doit la montrer puis l'oublier.
        """
        secret = "ekt_" + secrets.token_urlsafe(32)
        with self.connect() as conn:
            cursor = conn.execute(
                "INSERT INTO api_tokens (owner_id, name, token_sha256) "
                "VALUES (?, ?, ?)",
                (owner_id, (name or "").strip() or "sans nom", _digest(secret)),
            )
            return int(cursor.lastrowid), secret

    # -- enrôlement d'appareil --------------------------------------------

    # Alphabet sans O/0/I/1 : le code se lit à voix haute et se recopie
    # depuis une fenêtre d'application.
    ALPHABET_CODE = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    def ouvrir_enrolement(
        self, appareil: str, *, minutes: int = 15
    ) -> tuple[str, str, str]:
        """Ouvre une demande et rend (code appareil, code humain, échéance).

        Le code appareil est un secret que seule l'app connaît ; le code
        humain s'affiche pour être reconnu dans le navigateur. Les deux
        expirent vite : une demande oubliée ne doit pas rester ouverte.
        """
        code_appareil = "ekd_" + secrets.token_urlsafe(32)
        with self.connect() as conn:
            for _ in range(10):
                code_humain = "-".join(
                    "".join(secrets.choice(self.ALPHABET_CODE) for _ in range(4))
                    for _ in range(2)
                )
                if not conn.execute(
                    "SELECT 1 FROM enrolements WHERE code_humain = ?", (code_humain,)
                ).fetchone():
                    break
            else:  # pragma: no cover - 32^8 collisions d'affilée
                raise RuntimeError("Impossible de tirer un code d'enrôlement libre.")
            echeance = (datetime.now() + timedelta(minutes=minutes)).isoformat(
                timespec="seconds"
            )
            conn.execute(
                "INSERT INTO enrolements (appareil, code_appareil_sha, code_humain, "
                "expires_at) VALUES (?, ?, ?, ?)",
                ((appareil or "").strip()[:120] or "appareil inconnu",
                 _digest(code_appareil), code_humain, echeance),
            )
        return code_appareil, code_humain, echeance

    def enrolement_par_code_humain(self, code: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            ligne = conn.execute(
                "SELECT * FROM enrolements WHERE code_humain = ?",
                ((code or "").strip().upper(),),
            ).fetchone()
        return dict(ligne) if ligne else None

    def approuver_enrolement(self, code: str, owner_id: int) -> bool:
        """Valide une demande. Faux si elle est inconnue, expirée ou déjà
        traitée — dans les trois cas, l'appareil doit recommencer."""
        demande = self.enrolement_par_code_humain(code)
        if not demande or demande["statut"] != "en_attente":
            return False
        if demande["expires_at"] < datetime.now().isoformat(timespec="seconds"):
            return False
        with self.connect() as conn:
            conn.execute(
                "UPDATE enrolements SET statut = 'approuve', owner_id = ? WHERE id = ?",
                (owner_id, demande["id"]),
            )
        return True

    def reclamer_enrolement(self, code_appareil: str) -> dict[str, Any]:
        """L'appareil vient chercher son jeton.

        Rend ``{"statut": ...}`` et, une seule fois, le jeton. La demande
        est close dans la foulée : un code appareil rejoué ne redonne
        jamais un second jeton.
        """
        with self.connect() as conn:
            ligne = conn.execute(
                "SELECT * FROM enrolements WHERE code_appareil_sha = ?",
                (_digest(code_appareil),),
            ).fetchone()
        if ligne is None:
            return {"statut": "inconnu"}
        demande = dict(ligne)
        if demande["statut"] != "approuve":
            if demande["expires_at"] < datetime.now().isoformat(timespec="seconds"):
                return {"statut": "expire"}
            return {"statut": demande["statut"]}
        token_id, secret = self.create_api_token(
            int(demande["owner_id"]), f"appareil — {demande['appareil']}"
        )
        with self.connect() as conn:
            conn.execute(
                "UPDATE enrolements SET statut = 'consomme' WHERE id = ?",
                (demande["id"],),
            )
        return {"statut": "approuve", "token": secret, "token_id": token_id,
                "email": self.email_for_user(int(demande["owner_id"]))}

    def purger_enrolements(self) -> int:
        """Les demandes mortes ne servent plus qu'à encombrer."""
        with self.connect() as conn:
            curseur = conn.execute(
                "DELETE FROM enrolements WHERE statut = 'consomme' OR expires_at < ?",
                (datetime.now().isoformat(timespec="seconds"),),
            )
            return curseur.rowcount or 0

    def owner_for_api_token(self, secret: str) -> int | None:
        """Propriétaire d'un jeton valide, ou None.

        La recherche se fait sur l'empreinte : le jeton en clair ne
        touche jamais la base, et l'index porte donc sur une valeur de
        longueur fixe, insensible au contenu du jeton.
        """
        raw = (secret or "").strip()
        if not raw:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, owner_id FROM api_tokens "
                "WHERE token_sha256 = ? AND revoked_at IS NULL",
                (_digest(raw),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), row["id"]),
            )
            return int(row["owner_id"])

    def list_api_tokens(self, owner_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at, last_used_at, revoked_at "
                "FROM api_tokens WHERE owner_id = ? ORDER BY id DESC",
                (owner_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def revoke_api_token(self, owner_id: int, token_id: int) -> bool:
        """Révoque sans supprimer : la ligne garde la trace du dernier
        usage, qui est précisément ce qu'on veut consulter après coup."""
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE api_tokens SET revoked_at = ? "
                "WHERE id = ? AND owner_id = ? AND revoked_at IS NULL",
                (datetime.now().isoformat(timespec="seconds"), token_id, owner_id),
            )
            return cursor.rowcount > 0

    # -- vocabulaire ---------------------------------------------------

    def record_vocabulary(self, terms: list[str]) -> None:
        """Enregistre les termes d'un traitement : usage + appariements.

        Les paires sont écrites symétriquement, pour qu'une suggestion
        fonctionne quel que soit le terme saisi en premier.
        """
        propres = []
        vus: set[str] = set()
        for brut in terms:
            terme = unicodedata.normalize("NFC", str(brut or "").strip())
            cle = terme.lower()
            if terme and cle not in vus:
                vus.add(cle)
                propres.append(terme)
        if not propres:
            return

        maintenant = datetime.now().isoformat(timespec="seconds")
        with self.connect() as conn:
            for terme in propres:
                conn.execute(
                    "INSERT INTO vocabulary (term, usages, last_used) VALUES (?, 1, ?) "
                    "ON CONFLICT(term) DO UPDATE SET usages = usages + 1, last_used = ?",
                    (terme, maintenant, maintenant),
                )
            for terme in propres:
                for pair in propres:
                    if terme == pair:
                        continue
                    conn.execute(
                        "INSERT INTO vocabulary_pairs (term, peer, count) VALUES (?, ?, 1) "
                        "ON CONFLICT(term, peer) DO UPDATE SET count = count + 1",
                        (terme, pair),
                    )

    def suggest_vocabulary(
        self, selected: list[str], limit: int = 30
    ) -> list[dict[str, Any]]:
        """Termes à proposer, les plus pertinents d'abord.

        Le tri place la **co-occurrence avant l'usage brut** : c'est ce
        qui fait remonter un terme rare mais lié à ce qui est déjà
        sélectionné, plutôt que les mêmes cinq termes omniprésents à
        chaque réunion.
        """
        deja = {unicodedata.normalize("NFC", t.strip()).lower() for t in selected if t.strip()}
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT v.term, v.usages, COALESCE(SUM(p.count), 0) AS affinite "
                "FROM vocabulary v "
                "LEFT JOIN vocabulary_pairs p "
                "  ON p.term = v.term AND LOWER(p.peer) IN "
                f"     ({','.join('?' * len(deja)) or 'NULL'}) "
                "GROUP BY v.term "
                "ORDER BY affinite DESC, v.usages DESC, v.term COLLATE NOCASE",
                tuple(deja),
            ).fetchall()
        return [
            {"term": r["term"], "usages": r["usages"], "affinity": r["affinite"]}
            for r in rows
            if r["term"].lower() not in deja
        ][:limit]

    def forget_vocabulary(self, term: str) -> None:
        cible = unicodedata.normalize("NFC", str(term or "").strip())
        with self.connect() as conn:
            conn.execute("DELETE FROM vocabulary WHERE term = ?", (cible,))
            conn.execute(
                "DELETE FROM vocabulary_pairs WHERE term = ? OR peer = ?", (cible, cible)
            )

    # -- dépenses ------------------------------------------------------

    def save_openai_stage(self, job_id, index, stage, checkpoint, usage):
        """Persist a paid result and its cost together for retry after a failed step."""
        with self.connect() as conn:
            conn.execute("UPDATE job_chunks SET result_json = ? WHERE job_id = ? AND idx = ?",
                         (json.dumps(checkpoint, ensure_ascii=False), job_id, index))
            conn.execute(
                "INSERT INTO api_usage (job_id, provider, model, step, input_tokens, output_tokens, "
                "cost_usd) VALUES (?, 'openai', ?, ?, ?, ?, ?)",
                (job_id, usage.model, stage, usage.input_tokens, usage.output_tokens, usage.cost_usd),
            )

    def add_api_usage(
        self,
        *,
        job_id: int | None,
        provider: str,
        model: str,
        step: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO api_usage (job_id, provider, model, step, "
                "input_tokens, output_tokens, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    provider,
                    model,
                    step,
                    int(input_tokens),
                    int(output_tokens),
                    float(cost_usd),
                ),
            )

    def meeting_costs(self, owner_id: int) -> list[dict[str, Any]]:
        """Les réunions d'une personne, avec leur date et ce qu'elles ont
        coûté : de quoi dessiner son tableau de bord.

        Une réunion en erreur ou annulée n'a pas eu lieu dans transcript,
        une réunion à la corbeille non plus ; une archive, si. Le coût est
        celui des appels relevés dans `api_usage` ; à défaut — réunions
        reprises de l'app macOS —, celui qu'elle portait."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT j.id, COALESCE(j.meeting_date, j.created_at) AS happened_at, "
                "COALESCE(u.cost, j.cloud_cost_usd, 0) AS cost_usd FROM jobs j "
                "LEFT JOIN (SELECT job_id, SUM(cost_usd) AS cost FROM api_usage "
                "GROUP BY job_id) u ON u.job_id = j.id "
                "WHERE j.owner_id = ? AND j.deleted_at IS NULL "
                "AND j.status NOT IN ('erreur', 'cancelled')",
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def fx_rate(self, month: str | None = None) -> dict[str, Any] | None:
        """Le cours du mois demandé ; sans mois, le dernier connu."""
        with self.connect() as conn:
            if month:
                row = conn.execute(
                    "SELECT * FROM fx_rates WHERE month = ?", (month,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM fx_rates ORDER BY month DESC LIMIT 1"
                ).fetchone()
        return dict(row) if row else None

    def set_fx_rate(self, month: str, usd_per_eur: float, published: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fx_rates (month, usd_per_eur, published) "
                "VALUES (?, ?, ?)",
                (month, float(usd_per_eur), published),
            )

    def month_spend_usd(self, month: str | None = None) -> float:
        """Dépense du mois — plafond d'équipe, la clé Gemini étant partagée."""
        period = (month or datetime.now().strftime("%Y-%m")).strip()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM api_usage "
                "WHERE strftime('%Y-%m', created_at) = ?",
                (period,),
            ).fetchone()
            return float(row["total"] if row else 0.0)
