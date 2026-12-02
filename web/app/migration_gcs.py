"""Contrôler, copier ou restaurer une sélection de vidéos du Drive partagé."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from dataclasses import replace

from .db import Database
from .identite import IdentiteIndisponible
from .settings import Settings
from .stockage import (
    ArchiveExcluded, DriveStockage, StockageIndisponible, StockageMixte, is_gcs_reference, stockage_depuis,
)


def preview(db: Database, drive: DriveStockage, *, job_ids: set[int] | None = None) -> tuple[int, int, int]:
    """Return unique references reviewed, candidates confirmed by metadata, and their bytes."""
    sizes_by_file: dict[str, set[int]] = defaultdict(set)
    for job in db.videos_a_migrer():
        if job_ids is None or job["id"] in job_ids:
            sizes_by_file[job["video_file_id"]].add(job["video_bytes"])
    eligible, size = 0, 0
    shared_drive = drive.managed_drive_id()
    for file_id, sizes in sizes_by_file.items():
        if len(sizes) != 1:
            continue
        expected = next(iter(sizes))
        try:
            drive.managed_video_metadata(file_id, expected, shared_drive)
        except ArchiveExcluded:
            continue
        eligible += 1
        size += expected
    return len(sizes_by_file), eligible, size


def migrate(db: Database, storage: StockageMixte, *, job_ids: set[int], out=sys.stdout) -> tuple[int, int]:
    """Copy the selected candidate meetings and return (moved, failed)."""
    if storage.drive is None or storage.gcs is None:
        raise StockageIndisponible("Le Drive partagé et le bucket approuvé sont requis pour la migration.")
    shared_drive = storage.drive.managed_drive_id()
    candidates = {job["id"]: job for job in db.videos_a_migrer()}
    moved = failed = 0
    for job_id in sorted(job_ids):
        job = candidates.get(job_id)
        if job is None:
            current = db.get_job(job_id)
            if current and is_gcs_reference(str(current.get("video_file_id") or "")):
                print(f"Réunion {job_id} déjà dans Cloud Storage.", file=out)
                continue
            print(f"Réunion {job_id} hors du lot de vidéos disponibles.", file=out)
            failed += 1
            continue

        drive_id = job["video_file_id"]
        try:
            meta = storage.drive.managed_video_metadata(drive_id, job["video_bytes"], shared_drive)
            object_name = storage.gcs.migration_object(job_id, drive_id, meta["md5Checksum"])
            previous = db.video_migration(job_id, drive_id)
            if previous and previous["md5"] != meta["md5Checksum"]:
                raise StockageIndisponible("L’original conservé a changé depuis le pilote.")
            location = storage.gcs.object_location(object_name)
            if not db.prepare_archive_copy(job, location):
                raise StockageIndisponible("La réunion a changé pendant la vérification.")
            if previous:
                target = storage.gcs.metadonnees(previous["gcs_id"])
                if (target.get("md5Checksum") != meta["md5Checksum"]
                        or str(target.get("size")) != str(job["video_bytes"])):
                    raise StockageIndisponible("La copie conservée demande une vérification.")
            else:
                target = storage.gcs.copier_depuis(storage.drive, drive_id, object_name, metadata=meta)
            latest = storage.drive.managed_video_metadata(drive_id, job["video_bytes"], shared_drive)
            if latest["md5Checksum"] != meta["md5Checksum"]:
                raise StockageIndisponible("L’original Drive a changé pendant la copie.")
            if db.basculer_video(job_id, drive_id, target["id"], job["video_bytes"], meta["md5Checksum"], location):
                moved += 1
            else:
                print(f"Réunion {job_id} modifiée pendant la copie.", file=out)
                failed += 1
        except StockageIndisponible as exc:
            failed += 1
            print(f"Réunion {job_id} en attente. {exc}", file=out)
    return moved, failed


def restore(db: Database, drive: DriveStockage, *, job_ids: set[int], out=sys.stdout) -> tuple[int, int]:
    """Point back to a checked Drive original. Keep both objects throughout."""
    shared_drive = drive.managed_drive_id()
    restored = failed = 0
    for job_id in sorted(job_ids):
        job = db.get_job(job_id)
        if not job or job["deleted_at"] or job["video_session"]:
            failed += 1
            continue
        file_id = str(job["video_file_id"] or "")
        migration = db.video_migration(job_id, file_id)
        if not migration or migration["drive_deleted_at"] or migration["size_bytes"] != job["video_stored_bytes"]:
            failed += 1
            continue
        try:
            original = drive.managed_video_metadata(migration["drive_id"], migration["size_bytes"], shared_drive)
            if original["md5Checksum"] != migration["md5"]:
                raise StockageIndisponible("L’empreinte de l’original a changé.")
            if file_id == migration["drive_id"] and migration["restored_at"]:
                continue
            if not db.restore_drive_video(migration):
                raise StockageIndisponible("La réunion a changé pendant la vérification.")
            restored += 1
        except StockageIndisponible as exc:
            print(f"Réunion {job_id} en attente. {exc}", file=out)
            failed += 1
    return restored, failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m web.app.migration_gcs", description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="copier et basculer les réunions choisies")
    action.add_argument("--restore-drive", action="store_true", help="restaurer la lecture depuis Drive")
    parser.add_argument("--job", type=int, action="append", default=[], help="réunion validée (répétable)")
    args = parser.parse_args(argv)
    writing = args.apply or args.restore_drive
    if writing and not args.job:
        parser.error("une modification nécessite au moins une réunion validée avec --job")
    if any(job_id <= 0 for job_id in args.job):
        parser.error("les numéros de réunion doivent être positifs")
    selected = set(args.job)

    config = Settings.from_env()
    # Inventory and rollback require only the Drive reader, even if GCS is down.
    if args.apply and not config.gcs_bucket:
        parser.error("le bucket Cloud Storage est requis pour --apply")
    db = Database(config.db_path, read_only=not writing)
    try:
        if args.apply:
            storage = stockage_depuis(config)
            assert isinstance(storage, StockageMixte)
            moved, failed = migrate(db, storage, job_ids=selected)
            print(f"{moved} réunion(s) basculée(s), {failed} en attente.")
        else:
            drive = stockage_depuis(replace(config, gcs_bucket=""))
            assert isinstance(drive, DriveStockage)
            if args.restore_drive:
                restored, failed = restore(db, drive, job_ids=selected)
                print(f"{restored} réunion(s) restaurée(s), {failed} en attente.")
            else:
                checked, eligible, size = preview(db, drive, job_ids=selected if selected else None)
                print(f"{checked} référence(s) Drive examinée(s), {eligible} vidéo(s) candidate(s) "
                      f"après vérification des métadonnées ({size} octets), {checked - eligible} à écarter ou revoir.")
                return 0
    except (StockageIndisponible, IdentiteIndisponible, sqlite3.Error) as exc:
        print(f"Vérification interrompue. {exc}", file=sys.stderr)
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
