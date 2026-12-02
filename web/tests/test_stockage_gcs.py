"""Cloud Storage, the Drive/GCS mix, and the migration from one to the other.

GCS is doubled at the HTTP level by a small in-memory bucket that speaks
the JSON API's resumable upload, media download and delete.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from app import stockage as module
from app.db import Database
from app.migration_gcs import main, migrate, plan, purge_drive
from app.stockage import (
    PREFIXE_GCS, DriveStockage, GcsStockage, Plage, StockageIndisponible, StockageMixte,
)


class _Response(io.BytesIO):
    def __init__(self, body=b"", status=200, headers=None):
        super().__init__(body)
        self.status = self.code = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeBucket:
    """Just enough of storage.googleapis.com."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.sessions: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.corrupt = False

    def __call__(self, request, timeout=None):
        method, url = request.get_method(), request.full_url
        self.calls.append((method, url))
        headers = {k.lower(): v for k, v in request.header_items()}
        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if method == "POST" and query.get("uploadType") == "resumable":
            assert headers["authorization"] == "Bearer gcs-token"
            sid = str(len(self.sessions) + 1)
            self.sessions[sid] = {"name": query["name"], "data": bytearray(),
                                  "total": int(headers["x-upload-content-length"])}
            return _Response(headers={"Location": f"https://storage.googleapis.com/upload/x?upload_id={sid}"})
        if method == "PUT":
            assert "authorization" not in headers  # the session carries it
            session = self.sessions[query["upload_id"]]
            first = int(headers["content-range"].split(" ")[1].split("-")[0])
            assert first == len(session["data"]), "piece out of order"
            session["data"].extend(request.data)
            if len(session["data"]) < session["total"]:
                raise urllib.error.HTTPError(url, 308, "Resume", {}, io.BytesIO(b""))
            data = bytes(session["data"])
            self.objects[session["name"]] = data[:-1] + b"?" if self.corrupt else data
            return _Response(json.dumps({"name": session["name"], "size": str(len(data))}).encode())
        name = urllib.parse.unquote(parsed.path.rsplit("/o/", 1)[-1])
        if name not in self.objects:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
        if method == "DELETE":
            del self.objects[name]
            return _Response(status=204)
        data = self.objects[name]
        if query.get("alt") == "media":
            byte_range = headers.get("range", "")
            if byte_range:
                start, _, end = byte_range[6:].partition("-")
                part = data[int(start): int(end) + 1 if end else None]
                return _Response(part, 206, {"Content-Type": "video/mp4", "Content-Length": str(len(part)),
                                             "Content-Range": f"bytes {start}-{int(start) + len(part) - 1}/{len(data)}"})
            return _Response(data, 200, {"Content-Type": "video/mp4", "Content-Length": str(len(data))})
        md5 = base64.b64encode(hashlib.md5(data).digest()).decode()
        return _Response(json.dumps({"name": name, "size": str(len(data)), "md5Hash": md5,
                                     "contentType": "video/mp4", "storageClass": "STANDARD"}).encode())


class FakeDrive(DriveStockage):
    """The Drive side, at the interface level."""

    def __init__(self, files: dict[str, bytes]):
        super().__init__(lambda: "fake-drive", "shared-folder")
        self.files = dict(files)
        self.downloaded = []
        self.overrides = {}
        self.deleted: list[str] = []

    def metadonnees(self, file_id):
        if file_id == self._dossier:
            return {"id": file_id, "driveId": "shared-drive", "trashed": False,
                    "mimeType": "application/vnd.google-apps.folder"}
        data = self.files[file_id]
        return {"id": file_id, "driveId": "shared-drive", "parents": [self._dossier], "trashed": False, "name": "meet.mp4", "size": str(len(data)), "mimeType": "video/mp4",
                "md5Checksum": hashlib.md5(data).hexdigest(), **self.overrides.get(file_id, {})}

    def lire(self, file_id, plage=""):
        self.downloaded.append(file_id)
        data = self.files[file_id]
        return Plage(200, {}, iter([data[i:i + 3] for i in range(0, len(data), 3)]))

    def supprimer(self, file_id):
        self.deleted.append(file_id)
        self.files.pop(file_id, None)

    def copy_from(self, file_id, name):
        new = f"copy-of-{file_id}"
        self.files[new] = self.files[file_id]
        return {"id": new, "size": str(len(self.files[new]))}

    def ouvrir_envoi(self, nom, taille, type_="video/mp4"):
        return "https://www.googleapis.com/upload/drive/v3/fake"

    def envoyer_morceau(self, session, debut, octets, total):
        return "drive-file"


def _gcs(bucket: FakeBucket) -> GcsStockage:
    return GcsStockage(lambda: "gcs-token", "ekonum-transcript", opener=bucket)


class GcsStockageTestCase(unittest.TestCase):
    def setUp(self):
        self.bucket = FakeBucket()
        self.gcs = _gcs(self.bucket)

    def test_resumable_upload_gives_a_gs_id(self):
        session = self.gcs.ouvrir_envoi("transcript-7.mp4", 10, "video/mp4")
        self.assertIsNone(self.gcs.envoyer_morceau(session, 0, b"01234", 10))
        file_id = self.gcs.envoyer_morceau(session, 5, b"56789", 10)
        self.assertTrue(file_id.startswith(PREFIXE_GCS + "reunions/"))
        self.assertTrue(file_id.endswith("-transcript-7.mp4"))
        self.assertEqual(self.bucket.objects[file_id[3:]], b"0123456789")

    def test_two_uploads_of_the_same_name_do_not_overwrite(self):
        ids = []
        for content in (b"old", b"new"):
            session = self.gcs.ouvrir_envoi("transcript-7.mp4", 3)
            ids.append(self.gcs.envoyer_morceau(session, 0, content, 3))
        self.assertNotEqual(ids[0], ids[1])
        self.gcs.supprimer(ids[0])
        self.assertEqual(self.gcs.lire(ids[1]).flux.__next__(), b"new")

    def test_range_read_metadata_and_delete(self):
        self.bucket.objects["reunions/a b.mp4"] = b"0123456789"
        part = self.gcs.lire("gs:reunions/a b.mp4", "bytes=2-4")
        self.assertEqual((part.statut, b"".join(part.flux)), (206, b"234"))
        self.assertEqual(part.entetes["Accept-Ranges"], "bytes")
        self.assertIn("/o/reunions%2Fa%20b.mp4", self.bucket.calls[-1][1])
        meta = self.gcs.metadonnees("gs:reunions/a b.mp4")
        self.assertEqual(meta["md5Checksum"], hashlib.md5(b"0123456789").hexdigest())
        self.gcs.supprimer("gs:reunions/a b.mp4")
        self.gcs.supprimer("gs:reunions/a b.mp4")  # already gone: not an error
        self.assertEqual(self.bucket.objects, {})

    def test_refuses_a_drive_id(self):
        with self.assertRaises(StockageIndisponible):
            self.gcs.lire("1AbCdEfDriveId")

    def test_copy_from_drive_streams_and_verifies(self):
        drive = FakeDrive({"d1": b"x" * 23})
        with mock.patch.object(module, "MORCEAU", 8):
            copy = self.gcs.copier_depuis(drive, "d1", "transcript-1.mp4")
        self.assertEqual(int(copy["size"]), 23)
        self.assertEqual(self.bucket.objects[copy["id"][3:]], b"x" * 23)

    def test_copy_mismatch_leaves_nothing_behind(self):
        drive = FakeDrive({"d1": b"abcdefgh"})
        self.bucket.corrupt = True
        with self.assertRaises(StockageIndisponible):
            self.gcs.copier_depuis(drive, "d1", "transcript-1.mp4")
        self.assertEqual(self.bucket.objects, {})


class StockageMixteTestCase(unittest.TestCase):
    def setUp(self):
        self.bucket = FakeBucket()
        self.drive = FakeDrive({"d1": b"drive video"})
        self.mix = StockageMixte(_gcs(self.bucket), self.drive)

    def test_configuring_a_pilot_preserves_drive_uploads(self):
        for mime in ["audio/mp4", "video/mp4"]:
            session = self.mix.ouvrir_envoi("new-file", 4, mime)
            self.assertEqual(self.mix.envoyer_morceau(session, 0, b"abcd", 4), "drive-file")
        self.assertEqual(self.bucket.calls, [])

    def test_only_new_video_uploads_go_to_gcs_when_enabled(self):
        self.mix = StockageMixte(_gcs(self.bucket), self.drive, upload_videos=True)
        session = self.mix.ouvrir_envoi("recording.m4a", 4, "audio/mp4")
        self.assertEqual(self.mix.envoyer_morceau(session, 0, b"abcd", 4), "drive-file")
        session = self.mix.ouvrir_envoi("transcript-2.mp4", 4)
        self.assertTrue(self.mix.envoyer_morceau(session, 0, b"abcd", 4).startswith(PREFIXE_GCS))

    def test_a_drive_session_opened_before_the_switch_ends_in_drive(self):
        self.assertEqual(self.mix.envoyer_morceau("https://www.googleapis.com/upload/drive/v3/x", 0, b"a", 1),
                         "drive-file")

    def test_reads_and_deletes_where_the_video_is(self):
        self.assertEqual(b"".join(self.mix.lire("d1").flux), b"drive video")
        self.bucket.objects["reunions/v.mp4"] = b"gcs video"
        self.assertEqual(b"".join(self.mix.lire("gs:reunions/v.mp4").flux), b"gcs video")
        self.mix.supprimer("d1")
        self.mix.supprimer("gs:reunions/v.mp4")
        self.assertEqual((self.drive.deleted, self.bucket.objects), (["d1"], {}))

    def test_meet_recovery_copies_inside_drive_while_it_exists(self):
        self.assertEqual(self.mix.copy_from("d1", "transcript-3.mp4")["id"], "copy-of-d1")
        unavailable = DriveStockage(lambda: "fake", "", lecture_seule=True)
        with self.assertRaises(StockageIndisponible):
            StockageMixte(_gcs(self.bucket), unavailable).copy_from("d1", "transcript-3.mp4")
        self.assertEqual(self.bucket.calls, [])

    def test_without_drive_a_drive_id_cannot_be_read(self):
        with self.assertRaises(StockageIndisponible):
            StockageMixte(_gcs(self.bucket)).lire("d1")

    def test_read_only_drive_has_no_shared_drive_to_write_to(self):
        drive = DriveStockage(lambda: "t", "", lecture_seule=True, opener=lambda *a, **k: None)
        self.assertFalse(drive.ecriture)
        with self.assertRaises(StockageIndisponible):
            drive.ouvrir_envoi("a.mp4", 1)


class StockageDepuisTestCase(unittest.TestCase):
    def _config(self, **values):
        from types import SimpleNamespace

        base = dict(gcp_cle=Path("/nonexistent.pem"), gcp_fournisseur="projects/1/x", gcp_compte="drive@test-project.iam.gserviceaccount.com",
                    public_url="https://transcript.test", video_dossier="shared", gcs_bucket="",
                    gcs_service_account="archive@test-project.iam.gserviceaccount.com", gcs_video_uploads=False)
        return SimpleNamespace(**{**base, **values})

    def test_config_uses_different_iam_principals_and_scopes(self):
        config = self._config(gcs_bucket="test-bucket")
        with mock.patch("app.identite.IdentiteGoogle") as identite:
            module.stockage_depuis(config)
        self.assertEqual([(call.kwargs["compte"], call.kwargs["portee"])
                          for call in identite.call_args_list], [
            (config.gcp_compte, module.PORTEE),
            (config.gcs_service_account, module.PORTEE_GCS),
        ])
        self.assertEqual({call.kwargs["fournisseur"] for call in identite.call_args_list},
                         {config.gcp_fournisseur})

    def test_bucket_requires_a_distinct_account_email(self):
        drive = self._config().gcp_compte
        for drive_account, archive_account in [
            (drive, ""), (drive, f" {drive.upper()} "),
            (drive, "123456789"), ("123456789", drive),
        ]:
            with self.subTest(drive=drive_account, archive=archive_account):
                config = self._config(gcs_bucket="test-bucket", gcp_compte=drive_account,
                                      gcs_service_account=archive_account)
                with self.assertRaisesRegex(StockageIndisponible, "distinct"):
                    module.stockage_depuis(config)

    def test_provisioning_refuses_drive_account_before_running_gcloud(self):
        script = Path(__file__).resolve().parents[1] / "bin/provisionner_gcs.sh"
        account = "transcript-stockage@test-project.iam.gserviceaccount.com"
        # An empty PATH makes reaching a gcloud command fail with a different code.
        result = subprocess.run(["/bin/bash", str(script), "test-project", account, "test-bucket", "test-region"],
                                env={"PATH": ""}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("distinct", result.stderr)

    def test_env_reads_archive_settings_separately(self):
        from app.settings import Settings

        with mock.patch.dict(os.environ, {"EKOVIDEO_GCS_BUCKET": " test-bucket ",
                             "EKOVIDEO_GCS_SERVICE_ACCOUNT": " archives@test-project.iam.gserviceaccount.com "},
                             clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.gcs_bucket, "test-bucket")
        self.assertEqual(settings.gcs_service_account, "archives@test-project.iam.gserviceaccount.com")
        self.assertEqual(settings.gcp_compte, "")

    def test_drive_alone_until_a_bucket_is_named(self):
        from app.stockage import stockage_depuis

        self.assertIsInstance(stockage_depuis(self._config()), DriveStockage)
        mix = stockage_depuis(self._config(gcs_bucket="ekonum-transcript-reunions"))
        self.assertIsInstance(mix, StockageMixte)
        self.assertTrue(mix.drive.ecriture)
        gcs_only = stockage_depuis(self._config(video_dossier="", gcs_bucket="ekonum-transcript-reunions"))
        self.assertFalse(gcs_only.drive.ecriture)


class MigrationTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "t.db")
        self.owner = self.db.user_id_for_email("robin@ekonum.fr")
        self.bucket = FakeBucket()
        self.drive = FakeDrive({"d1": b"first meeting", "d2": b"second meeting"})
        self.mix = StockageMixte(_gcs(self.bucket), self.drive)

    def _job(self, video_id: str, size: int) -> int:
        job_id = self.db.create_job(owner_id=self.owner, filename="Réunion.mp4", duration_seconds=60,
                                    model="", language="fr", context={}, chunks=[])
        self.db.ouvrir_envoi_video(job_id, "", size)
        self.db.terminer_envoi_video(job_id, video_id)
        return job_id

    def test_moves_each_drive_video_once_and_keeps_the_original(self):
        first, second = self._job("d1", 13), self._job("d2", 14)
        out = io.StringIO()
        self.assertEqual(migrate(self.db, self.mix, job_ids={first, second}, out=out), (2, 0))
        for job_id, content in ((first, b"first meeting"), (second, b"second meeting")):
            video = self.db.get_job(job_id)["video_file_id"]
            self.assertTrue(video.startswith(PREFIXE_GCS))
            self.assertEqual(self.bucket.objects[video[3:]], content)
        self.assertEqual(plan(self.db), [])
        self.assertEqual(self.drive.deleted, [])  # originals stay until the purge
        self.assertNotIn("meeting", out.getvalue())  # sizes and ids only

    def test_a_video_replaced_during_the_copy_keeps_the_new_one(self):
        job_id = self._job("d1", 13)
        real_copy = self.mix.gcs.copier_depuis

        def copy_while_replaced(*args, **kwargs):
            result = real_copy(*args, **kwargs)
            self.db.terminer_envoi_video(job_id, "gs:reunions/replaced.mp4")
            return result

        with mock.patch.object(self.mix.gcs, "copier_depuis", copy_while_replaced):
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 0))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "gs:reunions/replaced.mp4")
        self.assertEqual(self.bucket.objects, {})  # the orphaned copy is gone

    def test_a_failure_is_retried_next_time(self):
        job_id = self._job("missing", 5)
        self.drive.files["missing"] = b"12345"
        self.bucket.corrupt = True
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.bucket.corrupt = False
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))

    def test_linked_meeting_keeps_its_player_range_access_and_odoo_note(self):
        from fastapi.testclient import TestClient
        from app.main import create_app
        from tests.test_api import _settings

        job_id = self._job("d1", 13)
        self.db.set_odoo_link(job_id, model="project.task", record_id=100, message_id=200)
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))

        app = create_app(_settings(self.db.path.parent), database=self.db, stockage_factory=lambda: self.mix)
        with TestClient(app) as client:
            url = f"/api/jobs/{job_id}/video"
            before = len(self.bucket.calls)
            other = self.db.user_id_for_email("other@example.test")
            _, token = self.db.create_api_token(other, "test")
            self.assertEqual(client.get(url, headers={"Authorization": f"Bearer {token}"}).status_code, 404)
            self.assertEqual(len(self.bucket.calls), before)
            response = client.get(url, headers={"Range": "bytes=0-4"})
            self.assertEqual((response.status_code, response.content), (206, b"first"))
            self.assertEqual(response.headers["Content-Range"], "bytes 0-4/13")
            self.assertEqual(response.headers["Content-Length"], "5")
            self.assertEqual(response.headers["Accept-Ranges"], "bytes")

        job = self.db.get_job(job_id)
        self.assertEqual((job["odoo_model"], job["odoo_record_id"], job["odoo_message_id"]),
                         ("project.task", 100, 200))
        self.assertEqual(self.drive.files["d1"], b"first meeting")

    def test_only_the_selected_managed_video_is_copied(self):
        selected, other = self._job("d1", 13), self._job("d2", 14)
        self.assertEqual(migrate(self.db, self.mix, job_ids={selected}, out=io.StringIO()), (1, 0))
        self.assertEqual(self.drive.downloaded, ["d1"])
        self.assertEqual(self.db.get_job(other)["video_file_id"], "d2")
        self.assertEqual(migrate(self.db, self.mix, job_ids={selected}, out=io.StringIO()), (0, 0))
        self.assertEqual(self.drive.downloaded, ["d1"])

    def test_trash_and_pending_replacements_are_excluded_even_if_selected(self):
        trashed, pending = self._job("d1", 13), self._job("d2", 14)
        self.db.jeter_job(trashed)
        self.db.ouvrir_envoi_video(pending, "pending-upload", 30)
        self.assertEqual(plan(self.db), [])
        self.assertEqual(migrate(self.db, self.mix, job_ids={trashed, pending}, out=io.StringIO()), (0, 2))
        self.assertEqual(self.drive.downloaded, [])
        self.assertEqual(self.bucket.calls, [])

    def test_managed_video_validation_precedes_downloading_or_opening_a_session(self):
        job_id = self._job("d1", 13)
        for override in [{"parents": ["personal"]}, {"driveId": "third-party"}, {"trashed": True},
                         {"mimeType": "audio/mp4"}, {"md5Checksum": None}, {"size": "12"}]:
            with self.subTest(override=override):
                self.drive.overrides["d1"] = override
                self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.drive.downloaded, [])
        self.assertEqual(self.bucket.calls, [])

    def test_trashed_during_copy_keeps_the_drive_reference(self):
        job_id = self._job("d1", 13)
        real_copy = self.mix.gcs.copier_depuis
        def copy_and_trash(*args, **kwargs):
            result = real_copy(*args, **kwargs)
            self.db.jeter_job(job_id)
            return result
        with mock.patch.object(self.mix.gcs, "copier_depuis", copy_and_trash):
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 0))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "d1")
        self.assertEqual(self.bucket.objects, {})

    def test_purge_preserves_shared_references_and_changed_copies(self):
        job_id = self._job("d1", 13)
        migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO())
        other = self._job("d1", 13)
        with self.db.connect() as conn:
            conn.execute("UPDATE storage_migrations SET migrated_at = '2020-01-01'")
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 0)
        self.db.supprimer_job(other)
        self.drive.files["d1"] = b"changed media"
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 0)
        self.assertEqual(self.drive.deleted, [])
        self.drive.files["d1"] = b"first meeting"
        target = self.db.get_job(job_id)["video_file_id"][len(PREFIXE_GCS):]
        self.bucket.objects[target] = b"corrupt"
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 0)
        self.assertEqual(self.drive.deleted, [])

    def test_writes_require_explicit_meetings_before_opening_a_database(self):
        from contextlib import redirect_stderr

        for action in ["--apply", "--purge-drive"]:
            with self.subTest(action=action), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([action])

    def test_purge_deletes_drive_originals_after_the_delay_only(self):
        job_id = self._job("d1", 13)
        migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO())
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 0)
        with self.assertRaises(ValueError):
            purge_drive(self.db, self.mix, job_ids={job_id}, days=-1)
        with self.db.connect() as conn:
            conn.execute("UPDATE storage_migrations SET migrated_at = '2020-01-01'")
        self.assertEqual(purge_drive(self.db, self.mix, job_ids=set(), out=io.StringIO()), 0)
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 1)
        self.assertEqual(self.drive.deleted, ["d1"])
        self.assertEqual(purge_drive(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), 0)


if __name__ == "__main__":
    unittest.main()
