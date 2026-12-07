"""A person's day of recordings, read on their behalf (ekotime).

ekotime rebuilds each working day and writes the timesheets in Odoo. It reads
here, for one person and one day: when each recording started, how long it
lasted, the Odoo record whose chatter received its transcript, and a short
summary. Read-only.

Identity: the person's own Keycloak access token, ``aud`` = transcript,
``azp`` = the workstation CLI (``ekonum-secret``), with the ``app-transcript``
scope — the token ekotime already obtains for sync-hub, asked for this
audience. Accepted on this route only. The token must belong to an account
already linked to Keycloak: a read never creates nor links one.

The summary is written on first read and kept with the fingerprint of the
transcript it summarises; a transcript edited or re-run gets a new one. When
it cannot be written (no key, budget reached, provider down) the field is
``null`` and the next read tries again.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Query, Request, status

from .auth import AuthError

log = logging.getLogger("ekovideo.lecture")

PATH = "/api/v1/recordings"
DEFAULT_ZONE = "Europe/Paris"
# A day rarely holds more than a handful of meetings. Past this many new
# summaries, the rest wait for the next read instead of holding the request.
SUMMARIES_PER_READ = 12


def fingerprint(transcript: str) -> str:
    return hashlib.sha256((transcript or "").encode("utf-8")).hexdigest()


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def register_reading_routes(
    app: FastAPI, *, db, verifier, summarize: Callable[[dict[str, Any]], str | None],
) -> None:
    def reader(request: Request) -> int:
        header = request.headers.get("Authorization", "")
        challenge = {"WWW-Authenticate": "Bearer"}
        try:
            if not header.startswith("Bearer "):
                raise AuthError("Jeton absent.")
            identity = verifier.identity_from_token(header[7:])
        except AuthError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc), headers=challenge) from exc
        owner = db.user_id_for_keycloak_subject(identity.issuer, identity.subject)
        if owner is None:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Aucun compte Transcript n'est encore relié à cette identité : "
                "la personne doit se connecter une fois à Transcript.",
            )
        return owner

    @app.get(PATH)
    def recordings_of_the_day(
        request: Request,
        day: date = Query(alias="date"),
        tz: str = Query(default=DEFAULT_ZONE, max_length=64),
    ) -> dict:
        """The person's transcribed recordings that started on ``date``,
        midnight to midnight in ``tz``."""
        owner_id = reader(request)
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Fuseau horaire inconnu.") from exc
        start = datetime.combine(day, time(), zone)
        end = datetime.combine(day + timedelta(days=1), time(), zone)
        rows = db.transcribed_meetings_between(
            owner_id, (start - timedelta(days=1)).astimezone(timezone.utc).isoformat(),
            (end + timedelta(days=1)).astimezone(timezone.utc).isoformat())

        recordings, written = [], 0
        for row in rows:
            started = _utc(row["meeting_date"])
            received = _utc(row["created_at"])
            placed = started or received
            if placed is None or not start <= placed < end:
                continue
            summary = row["summary"]
            source = fingerprint(row["transcript"] or "")
            if (row["transcript"] or "").strip() and (not summary or row["summary_source"] != source):
                summary = None
                if written < SUMMARIES_PER_READ:
                    written += 1
                    try:
                        summary = summarize(row)
                    except Exception:  # noqa: BLE001 — a summary never fails the read
                        log.warning("Résumé impossible pour la réunion %s.", row["id"], exc_info=True)
                    if summary:
                        db.set_summary(row["id"], summary, source)
            odoo = None
            if row["odoo_model"] and row["odoo_record_id"]:
                odoo = {
                    "model": row["odoo_model"],
                    "id": int(row["odoo_record_id"]),
                    "name": row["odoo_record_name"],
                    # Null while the meeting is linked but not yet posted.
                    "message_id": row["odoo_message_id"],
                }
            recordings.append({
                "id": int(row["id"]),
                # Null when the start is not known: the recording is then
                # placed on this day by when it reached Transcript.
                "started_at": started.astimezone(zone).isoformat() if started else None,
                "received_at": received.astimezone(zone).isoformat() if received else None,
                "duration_seconds": round(float(row["duration_seconds"] or 0), 1),
                "title": row["title"] or row["filename"],
                "odoo": odoo,
                "summary": summary or None,
            })
        return {"date": day.isoformat(), "timezone": tz, "recordings": recordings}
