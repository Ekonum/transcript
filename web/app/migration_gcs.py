"""Piloter la copie des archives vidéo du Drive partagé vers Cloud Storage.

Sans action, la commande compte les réunions candidates. Une copie est
réservée aux réunions explicitement choisies avec --job. Le serveur
vérifie leur dossier partagé, leur taille et leur signature MD5. La
bascule conserve la référence Drive dans storage_migrations.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from .db import Database
from .settings import Settings
from .stockage import PREFIXE_GCS, StockageIndisponible, StockageMixte, stockage_depuis


def _go(octets: int) -> str:
    return f"{octets / 1e9:.1f} Go"


def plan(db: Database) -> list[dict]:
    return db.videos_a_migrer(PREFIXE_GCS)


def migrate(db: Database, storage: StockageMixte, *, job_ids: set[int], out=sys.stdout) -> tuple[int, int]:
    """Copy the selected candidate meetings and return (moved, failed)."""
    if storage.drive is None:
        raise StockageIndisponible("Le Drive partagé est requis pour la migration.")
    candidates = {job["id"]: job for job in plan(db)}
    moved = failed = 0
    for job_id in sorted(job_ids):
        job = candidates.get(job_id)
        if job is None:
            current = db.get_job(job_id)
            if current and str(current.get("video_file_id") or "").startswith(PREFIXE_GCS):
                print(f"  réunion {job_id} déjà dans Cloud Storage", file=out)
                continue
            print(f"  réunion {job_id} hors du lot de vidéos disponibles", file=out)
            failed += 1
            continue
        drive_id = str(job["video_file_id"])
        start = time.monotonic()
        try:
            meta = storage.drive.managed_video_metadata(drive_id, job["video_bytes"])
            extension = PurePosixPath(str(meta.get("name") or job["filename"] or "")).suffix
            copy = storage.gcs.copier_depuis(storage.drive, drive_id, f"transcript-{job_id}{extension}",
                                             metadata=meta)
        except StockageIndisponible as exc:
            failed += 1
            print(f"  réunion {job['id']} : échec, réessayer plus tard ({exc})", file=out)
            continue
        if not db.basculer_video(job["id"], drive_id, copy["id"], int(copy["size"]), copy.get("md5Checksum")):
            # The video changed while copying: the copy points at nothing.
            storage.gcs.supprimer(copy["id"])
            print(f"  réunion {job['id']} : vidéo changée pendant la copie, copie retirée", file=out)
            continue
        moved += 1
        print(f"  réunion {job['id']} : {_go(int(copy['size']))} en {time.monotonic() - start:.0f} s", file=out)
    return moved, failed


def purge_drive(db: Database, storage: StockageMixte, *, job_ids: set[int], days: int = 7, out=sys.stdout) -> int:
    """Deletes the Drive originals of videos migrated more than ``days`` ago."""
    if days < 7:
        raise ValueError("Le délai minimal de conservation de l’original est de sept jours.")
    before = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    deleted = 0
    for row in db.originaux_drive_a_effacer(before):
        if row["job_id"] not in job_ids:
            continue
        try:
            # Verify that both the managed source and the *current* playable copy
            # still match the migration record before dropping this fallback.
            source = storage.drive.managed_video_metadata(row["drive_id"], row["size_bytes"])
            target = storage.gcs.metadonnees(row["gcs_id"])
            if (source["md5Checksum"] != row["md5"] or target.get("md5Checksum") != row["md5"]
                    or str(target.get("size")) != str(row["size_bytes"])):
                print(f"  réunion {row['job_id']} : original gardé, intégrité à vérifier", file=out)
                continue
            storage.drive.supprimer(row["drive_id"])
        except StockageIndisponible as exc:
            print(f"  réunion {row['job_id']} : original gardé ({exc})", file=out)
            continue
        db.original_drive_efface(row["job_id"], row["drive_id"])
        deleted += 1
    return deleted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m web.app.migration_gcs", description=__doc__.split("\n")[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="copy and switch (otherwise: dry run)")
    parser.add_argument("--job", type=int, action="append", default=[], help="réunion validée (répétable)")
    action.add_argument("--purge-drive", action="store_true", help="delete migrated Drive originals")
    parser.add_argument("--days", type=int, default=7, help="purge only originals migrated this long ago")
    args = parser.parse_args(argv)
    if (args.apply or args.purge_drive) and not args.job:
        parser.error("--apply et --purge-drive nécessitent au moins une réunion validée avec --job")
    if any(job_id <= 0 for job_id in args.job) or args.days < 7:
        parser.error("le numéro de réunion doit être positif et le délai d’au moins sept jours")
    selected = set(args.job)

    config = Settings.from_env()
    if not config.gcs_bucket:
        print("EKOVIDEO_GCS_BUCKET n'est pas configuré : rien à migrer vers.", file=sys.stderr)
        return 2
    db = Database(config.db_path)
    storage = stockage_depuis(config)
    assert isinstance(storage, StockageMixte)

    if args.purge_drive:
        print(f"{purge_drive(db, storage, job_ids=selected, days=args.days)} original(aux) Drive effacé(s).")
        return 0
    todo = plan(db)
    if selected:
        todo = [job for job in todo if job["id"] in selected]
    total = sum(int(j["video_bytes"] or 0) for j in todo)
    print(f"{len(todo)} vidéo(s) dans Drive, {_go(total)}.")
    if not args.apply:
        print("Simulation. Pour copier une réunion validée, utiliser --apply --job NUMERO.")
        return 0
    moved, failed = migrate(db, storage, job_ids=selected)
    print(f"{moved} migrée(s), {failed} en échec.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
