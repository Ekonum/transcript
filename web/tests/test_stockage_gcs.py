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
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

from app import stockage as module
from app.db import Database
from app.migration_gcs import main, migrate, preview, restore
from app.stockage import (
    BUCKET_GCS, DriveStockage, GcsStockage, Plage, StockageIndisponible, StockageMixte,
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
        self.generations: dict[str, int] = {}
        self.sessions: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.corrupt = False
        self.partial_next = None
        self.receipt_name = None

    def __call__(self, request, timeout=None):
        method, url = request.get_method(), request.full_url
        self.calls.append((method, url))
        headers = {k.lower(): v for k, v in request.header_items()}
        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if method == "POST" and query.get("uploadType") == "resumable":
            assert headers["authorization"] == "Bearer gcs-token"
            assert query["ifGenerationMatch"] == "0"
            if query["name"] in self.objects:
                raise urllib.error.HTTPError(url, 412, "Already exists", {}, io.BytesIO())
            sid = str(len(self.sessions) + 1)
            self.sessions[sid] = {"name": query["name"], "data": bytearray(),
                                  "total": int(headers["x-upload-content-length"])}
            return _Response(headers={"Location": f"https://storage.googleapis.com/upload/x?upload_id={sid}"})
        if method == "PUT":
            assert "authorization" not in headers  # the session carries it
            session = self.sessions[query["upload_id"]]
            if not headers["content-range"].startswith("bytes */"):
                first = int(headers["content-range"].split(" ")[1].split("-")[0])
                assert first == len(session["data"]), "piece out of order"
                session["data"].extend(request.data[:self.partial_next])
                self.partial_next = None
            if len(session["data"]) < session["total"]:
                received = len(session["data"])
                ranges = {"Range": f"bytes=0-{received - 1}"} if received else {}
                raise urllib.error.HTTPError(url, 308, "Resume", ranges, io.BytesIO())
            data = bytes(session["data"])
            self.objects[session["name"]] = data[:-1] + b"?" if self.corrupt else data
            self.generations[session["name"]] = int(query["upload_id"])
            return _Response(json.dumps({"name": self.receipt_name or session["name"], "size": str(len(data)),
                                         "generation": query["upload_id"]}).encode())
        name = urllib.parse.unquote(parsed.path.rsplit("/o/", 1)[-1])
        if name not in self.objects or ("generation" in query and
                query["generation"] != str(self.generations.get(name))):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
        assert method == "GET", "the archive identity only creates and reads objects"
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
                                     "generation": str(self.generations.get(name, 1)), "contentType": "video/mp4", "storageClass": "STANDARD"}).encode())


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
        if plage:
            first, _, last = plage.removeprefix("bytes=").partition("-")
            part = data[int(first):int(last) + 1 if last else None]
            return Plage(206, {"Content-Range": f"bytes {first}-{int(first) + len(part) - 1}/{len(data)}",
                               "Accept-Ranges": "bytes", "Content-Length": str(len(part))}, iter([part]))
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

    def _start_pilot_upload(self, size, content=b"fixture"):
        name = self.gcs.migration_object(7, "drive-file", hashlib.md5(content).hexdigest())
        return self.gcs._open_upload(name, size, "video/mp4")

    def test_resumable_upload_gives_a_gs_id(self):
        session = self._start_pilot_upload(10)
        self.assertIsNone(self.gcs.envoyer_morceau(session, 0, b"01234", 10))
        file_id = self.gcs.envoyer_morceau(session, 5, b"56789", 10)
        self.assertTrue(file_id.startswith(BUCKET_GCS + "ekonum-transcript:1:reunions/"))
        self.assertIn("/pilote/7/", file_id)
        self.assertEqual(self.bucket.objects[file_id.split(":", 3)[3]], b"0123456789")

    def test_two_versions_of_the_same_drive_file_do_not_overwrite(self):
        ids = []
        for content in (b"old", b"new"):
            session = self._start_pilot_upload(3, content)
            ids.append(self.gcs.envoyer_morceau(session, 0, content, 3))
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(b"".join(self.gcs.lire(ids[0]).flux), b"old")
        self.assertEqual(self.gcs.lire(ids[1]).flux.__next__(), b"new")

    def test_legacy_name_reference_supports_range_and_metadata(self):
        self.bucket.objects["reunions/a b.mp4"] = b"0123456789"
        part = self.gcs.lire("gs:reunions/a b.mp4", "bytes=2-4")
        self.assertEqual((part.statut, b"".join(part.flux)), (206, b"234"))
        self.assertEqual(part.entetes["Accept-Ranges"], "bytes")
        self.assertIn("/o/reunions%2Fa%20b.mp4", self.bucket.calls[-1][1])
        meta = self.gcs.metadonnees("gs:reunions/a b.mp4")
        self.assertEqual(meta["md5Checksum"], hashlib.md5(b"0123456789").hexdigest())
        self.assertEqual(meta["id"], "gsb:ekonum-transcript:1:reunions/a b.mp4")

    def test_reference_never_reads_a_newer_generation(self):
        session = self._start_pilot_upload(3)
        file_id = self.gcs.envoyer_morceau(session, 0, b"old", 3)
        name = file_id.split(":", 3)[3]
        self.bucket.generations[name] += 1
        self.bucket.objects[name] = b"new"
        with self.assertRaises(StockageIndisponible):
            self.gcs.lire(file_id)
        _, read_url = self.bucket.calls[-1]
        args = urllib.parse.parse_qs(urllib.parse.urlsplit(read_url).query)
        self.assertEqual(args, {"generation": ["1"], "alt": ["media"]})

    def test_mixed_session_probe_recovers_exact_offset_and_versioned_receipt(self):
        mix = StockageMixte(self.gcs, FakeDrive({}))
        session = self._start_pilot_upload(12)
        self.assertEqual(mix.upload_progress(session, 12), module.UploadProgress(0))
        self.bucket.partial_next = 3
        self.assertEqual(mix.upload_chunk(session, 0, b"abcdefgh", 12), module.UploadProgress(3))
        self.assertEqual(mix.upload_progress(session, 12), module.UploadProgress(3))
        final = mix.upload_chunk(session, 3, b"defghijkl", 12)
        self.assertTrue(final.file_id.startswith(BUCKET_GCS))
        self.assertEqual(mix.upload_progress(session, 12), final)
        self.assertEqual(b"".join(mix.lire(final.file_id).flux), b"abcdefghijkl")

    def test_streaming_migration_keeps_a_partial_chunk_tail(self):
        original = b"abcdefghijklmnopqrstuvwxyz"
        drive = FakeDrive({"d1": original})
        self.bucket.partial_next = 3
        with mock.patch.object(module, "MORCEAU", 8):
            obj = self.gcs.copier_depuis(drive, "d1", 1, metadata=drive.metadonnees("d1"))
        self.assertEqual(b"".join(self.gcs.lire(obj["id"]).flux), original)

    def test_scoped_pointer_cannot_be_read_in_another_bucket(self):
        session = self._start_pilot_upload(3)
        file_id = self.gcs.envoyer_morceau(session, 0, b"abc", 3)
        other_transport = mock.Mock()
        other = GcsStockage(lambda: "unused", "another-bucket", opener=other_transport)
        with self.assertRaisesRegex(StockageIndisponible, "autre bucket"):
            other.lire(file_id)
        other_transport.assert_not_called()
        old_id = "gsv:" + file_id.split(":", 2)[2]
        self.assertEqual(b"".join(self.gcs.lire(old_id).flux), b"abc")

    def test_audio_and_arbitrary_object_names_are_rejected_before_cloud_access(self):
        drive = FakeDrive({"f1": b"audio"})
        meta = {**drive.metadonnees("f1"), "mimeType": "audio/mp4"}
        with self.assertRaises(module.ArchiveExcluded):
            self.gcs.copier_depuis(drive, "f1", 1, metadata=meta)
        with self.assertRaises(StockageIndisponible):
            self.gcs._open_upload("unrelated-object", 4, "video/mp4")
        self.assertEqual(self.bucket.calls, [])
        self.assertEqual(drive.downloaded, [])

    def test_refuses_a_drive_id(self):
        with self.assertRaises(StockageIndisponible):
            self.gcs.lire("1AbCdEfDriveId")

    def test_copy_from_drive_streams_and_verifies(self):
        drive = FakeDrive({"d1": b"x" * 23})
        with mock.patch.object(module, "MORCEAU", 8):
            copy = self.gcs.copier_depuis(drive, "d1", 1, metadata=drive.metadonnees("d1"))
        self.assertEqual(int(copy["size"]), 23)
        self.assertEqual(self.bucket.objects[copy["id"].split(":", 3)[3]], b"x" * 23)

    def test_copy_mismatch_refuses_to_link_or_delete_the_object(self):
        drive = FakeDrive({"d1": b"abcdefgh"})
        self.bucket.corrupt = True
        with self.assertRaises(StockageIndisponible):
            self.gcs.copier_depuis(drive, "d1", 1, metadata=drive.metadonnees("d1"))
        self.assertEqual(len(self.bucket.objects), 1)
        self.assertNotIn("DELETE", {method for method, _ in self.bucket.calls})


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

    def test_a_drive_session_opened_before_the_switch_ends_in_drive(self):
        self.assertEqual(self.mix.envoyer_morceau("https://www.googleapis.com/upload/drive/v3/x", 0, b"a", 1),
                         "drive-file")

    def test_reads_everywhere_and_only_deletes_from_drive(self):
        self.assertEqual(b"".join(self.mix.lire("d1").flux), b"drive video")
        self.bucket.objects["reunions/v.mp4"] = b"gcs video"
        self.assertEqual(b"".join(self.mix.lire("gs:reunions/v.mp4").flux), b"gcs video")
        self.mix.supprimer("d1")
        with self.assertRaisesRegex(StockageIndisponible, "responsable de conservation"):
            self.mix.supprimer("gs:reunions/v.mp4")
        self.assertEqual(self.drive.deleted, ["d1"])
        self.assertEqual(self.bucket.objects, {"reunions/v.mp4": b"gcs video"})
        self.assertNotIn("DELETE", {method for method, _ in self.bucket.calls})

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
                    gcs_service_account="archive@test-project.iam.gserviceaccount.com")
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

    def test_federated_tokens_are_presented_only_to_their_own_storage_service(self):
        import jwt
        from app.identite import STS_URL, cle_privee

        with tempfile.TemporaryDirectory() as state:
            config = self._config(gcs_bucket="test-bucket", gcp_cle=Path(state) / "fixture-signing-key.pem")
            mix = module.stockage_depuis(config)
            principals = []
            def fake_google(request, timeout=None):
                url = urllib.parse.urlsplit(request.full_url)
                if request.full_url == STS_URL:
                    token_exchange = urllib.parse.parse_qs(request.data.decode())
                    audience = "//iam.googleapis.com/" + config.gcp_fournisseur
                    claims = jwt.decode(token_exchange["subject_token"][0], cle_privee(config.gcp_cle).public_key(),
                                        algorithms=["RS256"], audience=audience, issuer=config.public_url)
                    self.assertEqual(claims["sub"], "transcript")
                    self.assertEqual(token_exchange["audience"], [audience])
                    return _Response(b'{"access_token":"federated-fixture"}')
                if url.hostname == "iamcredentials.googleapis.com":
                    self.assertEqual(request.get_header("Authorization"), "Bearer federated-fixture")
                    account = urllib.parse.unquote(url.path).split("/serviceAccounts/")[1].split(":")[0]
                    self.assertIn(account, (config.gcp_compte, config.gcs_service_account))
                    archive = account == config.gcs_service_account
                    self.assertEqual(json.loads(request.data)["scope"], [module.PORTEE_GCS if archive else module.PORTEE])
                    principals.append(account)
                    return _Response(json.dumps({"accessToken": "archive-fixture" if archive else "drive-fixture"}).encode())
                expected = {"www.googleapis.com": "drive-fixture", "storage.googleapis.com": "archive-fixture"}
                self.assertIn(url.hostname, expected)
                self.assertEqual(request.get_header("Authorization"), "Bearer " + expected[url.hostname])
                return _Response(b"x")
            with mock.patch("urllib.request.urlopen", side_effect=fake_google):
                self.assertEqual(b"".join(mix.lire("drive-fixture-file").flux), b"x")
                self.assertEqual(b"".join(mix.lire("gsb:test-bucket:1:reunions/test").flux), b"x")
            self.assertEqual(principals, [config.gcp_compte, config.gcs_service_account])

    def test_drive_removal_distinguishes_refusal_absence_and_a_lost_receipt(self):
        for status in (403, 404, 408, 503, None):
            with self.subTest(status=status):
                def refused(request, timeout=None):
                    if status is None:
                        raise TimeoutError("fixture")
                    raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO())
                storage = DriveStockage(lambda: "fixture", "folder", opener=refused)
                if status == 404:
                    storage.supprimer("f1")
                elif status == 403:
                    with self.assertRaises(StockageIndisponible) as caught:
                        storage.supprimer("f1")
                    self.assertNotIsInstance(caught.exception, module.PurgeOutcomeUnknown)
                else:
                    with self.assertRaises(module.PurgeOutcomeUnknown):
                        storage.supprimer("f1")

    def test_invalid_archive_configuration_keeps_drive_and_never_uses_it_for_cloud_ids(self):
        config = self._config(gcs_bucket="test-bucket", gcs_service_account="")
        with self.assertLogs("ekovideo.web", level="ERROR"):
            mix = module.stockage_depuis(config, allow_drive_fallback=True)
        self.assertIsInstance(mix.drive, DriveStockage)
        with self.assertRaises(StockageIndisponible):
            mix.lire("gsv:2:reunions/pilote/1")
        drive = module.stockage_depuis(self._config())
        for method in (drive.lire, drive.metadonnees, drive.supprimer):
            with self.assertRaisesRegex(StockageIndisponible, "Drive invalide"):
                method("gsv:2:reunions/pilote/1")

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
        self.assertTrue(self.db.attach_recovered_video(job_id, video_id, size))
        return job_id

    def test_moves_each_drive_video_once_and_keeps_the_original(self):
        first, second = self._job("d1", 13), self._job("d2", 14)
        out = io.StringIO()
        self.assertEqual(migrate(self.db, self.mix, job_ids={first, second}, out=out), (2, 0))
        for job_id, content in ((first, b"first meeting"), (second, b"second meeting")):
            video = self.db.get_job(job_id)["video_file_id"]
            self.assertTrue(video.startswith(BUCKET_GCS))
            self.assertEqual(self.bucket.objects[video.split(":", 3)[3]], content)
        self.assertEqual(self.db.videos_a_migrer(), [])
        self.assertEqual(self.drive.deleted, [])  # the pilot keeps both originals
        self.assertNotIn("meeting", out.getvalue())  # sizes and ids only

    def test_a_video_replaced_during_the_copy_keeps_the_new_one(self):
        job_id = self._job("d1", 13)
        real_copy = self.mix.gcs.copier_depuis

        def copy_while_replaced(*args, **kwargs):
            result = real_copy(*args, **kwargs)
            self.db.ouvrir_envoi_video(job_id, "replacement", 4)
            self.assertTrue(self.db.record_upload_receipt(job_id, "replacement", 0, 4, "gs:reunions/replaced.mp4"))
            return result

        with mock.patch.object(self.mix.gcs, "copier_depuis", copy_while_replaced):
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "gs:reunions/replaced.mp4")
        self.assertEqual(len(self.bucket.objects), 1)
        self.assertTrue(self.db.has_archive_copy(job_id))
        self.assertTrue(self.db.media_in_use("d1"))

    def test_final_receipt_for_another_object_never_switches_the_meeting(self):
        job_id = self._job("d1", 13)
        self.bucket.receipt_name = "reunions/inattendu"
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "d1")
        self.assertTrue(self.db.has_archive_copy(job_id))

    def test_source_changed_at_the_end_is_left_in_drive(self):
        job_id = self._job("d1", 13)
        real_copy = self.mix.gcs.copier_depuis
        def copy_then_change_source(*args, **kwargs):
            result = real_copy(*args, **kwargs)
            self.drive.files["d1"] = b"changed media"
            return result
        with mock.patch.object(self.mix.gcs, "copier_depuis", copy_then_change_source):
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "d1")
        self.assertTrue(self.db.has_archive_copy(job_id))

    def test_retry_after_commit_response_lost_reuses_the_existing_cloud_object(self):
        job_id = self._job("d1", 13)
        real_copy = self.mix.gcs.copier_depuis

        def lose_response(*args, **kwargs):
            real_copy(*args, **kwargs)
            raise StockageIndisponible("réponse perdue")

        with mock.patch.object(self.mix.gcs, "copier_depuis", lose_response):
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertTrue(self.db.has_archive_copy(job_id))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "d1")
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))
        self.assertEqual(len(self.bucket.sessions), 1)
        self.assertEqual(self.drive.downloaded, ["d1"])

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

            self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (1, 0))
            restored = client.get(url, headers={"Range": "bytes=0-4"})
            self.assertEqual((restored.status_code, restored.content), (206, b"first"))
            self.assertEqual(restored.headers["Content-Range"], "bytes 0-4/13")

        job = self.db.get_job(job_id)
        self.assertEqual((job["odoo_model"], job["odoo_record_id"], job["odoo_message_id"]),
                         ("project.task", 100, 200))
        self.assertEqual(self.drive.files["d1"], b"first meeting")

    def test_purge_keeps_the_meeting_after_migration_and_after_rollback(self):
        from fastapi.testclient import TestClient
        from app.main import create_app
        from tests.test_api import _settings

        job_id = self._job("d1", 13)
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))
        app = create_app(_settings(self.db.path.parent), database=self.db, stockage_factory=lambda: self.mix)
        with TestClient(app) as client:
            for rolled_back in [False, True]:
                with self.subTest(rolled_back=rolled_back):
                    if rolled_back:
                        self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (1, 0))
                    self.db.jeter_job(job_id)
                    response = client.delete(f"/api/jobs/{job_id}/permanent")
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("responsable de conservation", response.json()["detail"])
                    empty_trash = client.delete("/api/trash").json()
                    self.assertEqual(empty_trash["deleted"], [])
                    self.assertIn("responsable de conservation", empty_trash["retention_message"])
                    self.assertTrue(self.db.get_job(job_id)["deleted_at"])
                    self.db.restaurer_job(job_id)
        self.assertNotIn("DELETE", {method for method, _ in self.bucket.calls})
        self.assertEqual(self.drive.deleted, [])

    def test_replacing_a_pilot_and_purging_a_shared_reference_keep_its_drive_original(self):
        from fastapi.testclient import TestClient
        from app.main import create_app
        from tests.test_api import _settings

        pilot, other = self._job("d1", 13), self._job("d1", 13)
        self.assertEqual(migrate(self.db, self.mix, job_ids={pilot}, out=io.StringIO()), (1, 0))
        app = create_app(_settings(self.db.path.parent), database=self.db, stockage_factory=lambda: self.mix)
        with TestClient(app) as client:
            self.db.jeter_job(other)
            self.assertEqual(client.delete(f"/api/jobs/{other}/permanent").status_code, 204)
            self.assertIsNone(self.db.get_job(other))
            self.assertEqual(restore(self.db, self.drive, job_ids={pilot}, out=io.StringIO()), (1, 0))
            url = f"/api/jobs/{pilot}/video"
            upload = client.post(url, json={"taille": 4, "remplacer": True})
            self.assertEqual(upload.status_code, 200)
            receipt = module.UploadProgress(4, "new-drive-media")
            with mock.patch.object(self.mix, "upload_chunk", return_value=receipt):
                response = client.put(url, params={"debut": 0}, content=b"test",
                                      headers={"X-Archive-Upload": upload.json()["upload_id"]})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.db.get_job(pilot)["video_file_id"], "new-drive-media")
        self.assertEqual(self.drive.files["d1"], b"first meeting")
        self.assertEqual(self.drive.deleted, [])
        self.assertEqual(len(self.bucket.objects), 1)

    def test_a_purge_reservation_serializes_restore_upload_and_migration(self):
        from fastapi.testclient import TestClient
        from app.main import create_app
        from tests.test_api import _settings

        job = self._job("d1", 13)
        self.db.jeter_job(job)
        stale_candidate = {"id": job, "video_file_id": "d1", "video_bytes": 13}
        app = create_app(_settings(self.db.path.parent), database=self.db, stockage_factory=lambda: self.mix)
        with TestClient(app) as client:
            delete_media = self.drive.supprimer

            def intercept(file_id):
                self.assertEqual(client.post(f"/api/jobs/{job}/restore").status_code, 409)
                self.assertEqual(client.delete(f"/api/jobs/{job}/permanent").status_code, 409)
                self.assertEqual(migrate(self.db, self.mix, job_ids={job}, out=io.StringIO()), (0, 1))
                self.assertFalse(self.db.prepare_archive_copy(stale_candidate, "gs://test/rejected"))
                self.assertEqual(client.post(f"/api/jobs/{job}/video",
                                             json={"taille": 4, "remplacer": True}).status_code, 409)
                delete_media(file_id)

            with mock.patch.object(self.drive, "supprimer", side_effect=intercept):
                self.assertEqual(client.delete(f"/api/jobs/{job}/permanent").status_code, 204)
        self.assertIsNone(self.db.get_job(job))
        self.assertFalse(self.db.has_archive_copy(job))
        self.assertEqual(self.bucket.objects, {})

    def test_confirmed_refusal_releases_purge_but_an_unknown_outcome_requires_confirmation(self):
        from fastapi.testclient import TestClient
        from app.db import TrashPurgeConflict
        from app.main import create_app
        from tests.test_api import _settings

        job = self._job("d1", 13)
        self.db.jeter_job(job)
        url = f"/api/jobs/{job}"
        app = create_app(_settings(self.db.path.parent), database=self.db, stockage_factory=lambda: self.mix)
        with TestClient(app) as client:
            denied = StockageIndisponible("Le stockage a refusé la suppression.")
            with mock.patch.object(self.drive, "supprimer", side_effect=denied):
                self.assertEqual(client.delete(url + "/permanent").status_code, 502)
                self.assertEqual(client.post(url + "/restore").status_code, 200)
                self.assertEqual(client.delete(url + "/permanent").status_code, 409)
            self.db.jeter_job(job)
            with mock.patch.object(self.drive, "supprimer", side_effect=module.PurgeOutcomeUnknown("coupure")):
                self.assertEqual(client.delete(url + "/permanent").status_code, 502)
            reopened = Database(self.db.path)
            with self.assertRaises(TrashPurgeConflict):
                reopened.restaurer_job(job)
            with mock.patch.object(self.drive, "supprimer", side_effect=denied):
                self.assertEqual(client.delete(url + "/permanent").status_code, 502)
                self.assertEqual(client.post(url + "/restore").status_code, 409)
            self.assertEqual(client.delete(url + "/permanent").status_code, 204)
        self.assertIsNone(self.db.get_job(job))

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
        self.assertEqual(self.db.videos_a_migrer(), [])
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
            self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], "d1")
        self.assertEqual(len(self.bucket.objects), 1)
        with self.db.connect() as conn:
            attempt = conn.execute("SELECT object_name FROM storage_archive_attempts WHERE job_id = ?", (job_id,)).fetchone()
        self.assertEqual(attempt["object_name"], "gs://ekonum-transcript/" + next(iter(self.bucket.objects)))

    def test_preview_reads_only_metadata_and_counts_verified_objects(self):
        self._job("d1", 13)
        self._job("d1", 13)  # two meetings referencing one stored object
        excluded = self._job("d2", 14)
        self.drive.overrides["d2"] = {"parents": ["other"]}
        self.assertEqual(preview(self.db, self.drive), (2, 1, 13))
        self.assertEqual(preview(self.db, self.drive, job_ids={excluded}), (1, 0, 0))
        self.assertEqual(self.drive.downloaded, [])
        self.assertEqual(self.bucket.calls, [])
        with mock.patch.object(self.drive, "metadonnees", side_effect=StockageIndisponible("quota")):
            with self.assertRaisesRegex(StockageIndisponible, "quota"):
                preview(self.db, self.drive)

    def test_missing_drive_metadata_is_excluded_but_quota_interrupts_the_preview(self):
        self._job("d1", 13)
        folder = {"id": "shared-folder", "mimeType": "application/vnd.google-apps.folder",
                  "driveId": "shared-drive", "trashed": False}
        for status in [404, 410, 429]:
            requested = []
            def read_metadata(request, timeout=None):
                uri = urllib.parse.urlsplit(request.full_url)
                fields = urllib.parse.parse_qs(uri.query).get("fields", [""])[0].split(",")
                self.assertEqual(request.method, "GET")
                self.assertEqual(uri.hostname, "www.googleapis.com")
                self.assertEqual(set(fields), {"id", "size", "mimeType", "md5Checksum", "parents", "driveId", "trashed"})
                requested.append(uri.path.rsplit("/", 1)[-1])
                if requested[-1] == "shared-folder":
                    return _Response(json.dumps(folder).encode())
                raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO())
            drive = DriveStockage(lambda: "fixture", "shared-folder", opener=read_metadata)
            with self.subTest(status=status):
                if status == 429:
                    with self.assertRaises(StockageIndisponible):
                        preview(self.db, drive)
                else:
                    self.assertEqual(preview(self.db, drive), (1, 0, 0))
                self.assertEqual(requested, ["shared-folder", "d1"])

    def test_inventory_connection_cannot_write_or_initialize_a_database(self):
        import sqlite3

        readonly = Database(self.db.path, read_only=True)
        self.assertEqual(readonly.videos_a_migrer(), [])
        with self.assertRaises(sqlite3.OperationalError), readonly.connect() as conn:
            conn.execute("DELETE FROM jobs")
        missing = self.db.path.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            Database(missing, read_only=True).videos_a_migrer()
        self.assertFalse(missing.exists())

    def test_restore_keeps_both_objects_and_a_retry_reuses_the_verified_copy(self):
        job_id = self._job("d1", 13)
        self.db.set_odoo_link(job_id, model="project.task", record_id=100, message_id=200)
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))
        gcs_id = self.db.get_job(job_id)["video_file_id"]
        calls = list(self.bucket.calls)
        self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (1, 0))
        self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (0, 0))
        self.assertEqual(self.bucket.calls, calls)
        job = self.db.get_job(job_id)
        self.assertEqual((job["video_file_id"], job["odoo_model"], job["odoo_record_id"], job["odoo_message_id"]),
                         ("d1", "project.task", 100, 200))
        self.assertEqual(b"".join(self.mix.lire(job["video_file_id"]).flux), b"first meeting")
        self.assertEqual(len(self.bucket.objects), 1)
        self.assertEqual(self.drive.deleted, [])
        self.assertEqual(migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO()), (1, 0))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], gcs_id)
        self.assertEqual(len(self.bucket.sessions), 1)

    def test_restore_rejects_changed_drive_bytes_location_or_concurrent_replacement(self):
        job_id = self._job("d1", 13)
        migrate(self.db, self.mix, job_ids={job_id}, out=io.StringIO())
        gcs_id = self.db.get_job(job_id)["video_file_id"]
        for override in [{"md5Checksum": "0" * 32}, {"size": "20"}, {"parents": ["personal"]}]:
            self.drive.overrides["d1"] = override
            self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (0, 1))
            self.assertEqual(self.db.get_job(job_id)["video_file_id"], gcs_id)
        self.drive.overrides.clear()
        real_metadata = self.drive.managed_video_metadata
        def start_replacement(*args):
            data = real_metadata(*args)
            self.db.ouvrir_envoi_video(job_id, "new-session", 13)
            return data
        with mock.patch.object(self.drive, "managed_video_metadata", start_replacement):
            self.assertEqual(restore(self.db, self.drive, job_ids={job_id}, out=io.StringIO()), (0, 1))
        self.assertEqual(self.db.get_job(job_id)["video_file_id"], gcs_id)
        self.assertEqual(self.drive.deleted, [])

    def test_writes_require_explicit_meetings_before_opening_a_database(self):
        from contextlib import redirect_stderr

        for action in ["--apply", "--restore-drive", "--purge-drive"]:
            with self.subTest(action=action), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([action])

if __name__ == "__main__":
    unittest.main()
