"""Recordings handed over by the phone app: tus 1.0 upload, then done."""

import base64
import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from .test_api import FauxStockage, _settings
from .test_keycloak_identity import AUDIENCE, ISSUER, SignedTokens
from app.db import Database
from app.main import create_app
from app.mobile import PIECE_ALIGNMENT, creation_lock
from app.stockage import DriveStockage, StockageIndisponible, UploadProgress

DEVICE = "ekonum-device"


def meta(**values):
    return ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in values.items())


def reply(status, headers=None, **metadata):
    response = io.BytesIO(json.dumps(metadata).encode())
    response.status = status
    response.headers = headers or {}
    return response


class MobileStorage(FauxStockage):
    def __init__(self):
        super().__init__()
        self.file_ids = {}

    def upload_chunk(self, session, start, data, total):
        file_id = self.envoyer_morceau(session, start, data, total)
        if file_id:
            self.file_ids[session] = file_id
        return self.upload_progress(session, total)

    def upload_progress(self, session, total):
        return UploadProgress(len(self.sessions[session]), self.file_ids.get(session))


class MobileRecordingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tokens = SignedTokens()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "t.db")
        self.drive = MobileStorage()
        self.settings = _settings(Path(tmp.name), dev_mode=False, auth_mode="keycloak-jwt",
                                  keycloak_issuer=ISSUER, keycloak_audience=AUDIENCE,
                                  keycloak_authorized_party="interactive-test",
                                  public_url="https://transcript.test")
        self.audio = bytes(range(256)) * (PIECE_ALIGNMENT // 256) * 2 + b"fin"  # 2 pieces + tail
        self.sha = hashlib.sha256(self.audio).hexdigest()

    def client(self, *, database=None, **changes):
        return TestClient(create_app(replace(self.settings, **changes), database=database or self.db,
                                     keycloak_verifier=self.tokens.verifier,
                                     stockage_factory=lambda: self.drive))

    def auth(self, **claims):
        claims.setdefault("scope", f"openid app-{AUDIENCE}")
        return {"Authorization": "Bearer " + self.tokens.token(azp=DEVICE, **claims), "Tus-Resumable": "1.0.0"}

    def create(self, client, **extra):
        headers = {**self.auth(), "Upload-Length": str(len(self.audio)),
                   "Upload-Metadata": meta(filename="Point Acritec.aac", filetype="audio/aac",
                                           sha256=self.sha, recorded_at="2026-11-23T09:00:00+01:00",
                                           duration="3600"), **extra}
        return client.post("/api/mobile/recordings", headers=headers)

    def patch(self, client, location, offset, piece, checksum=True):
        headers = {**self.auth(), "Content-Type": "application/offset+octet-stream",
                   "Upload-Offset": str(offset)}
        if checksum:
            headers["Upload-Checksum"] = "sha256 " + base64.b64encode(hashlib.sha256(piece).digest()).decode()
        return client.patch(location, headers=headers, content=piece)

    def use_drive_replies(self, *replies):
        requests = Mock(side_effect=[
            reply(200, {"Location": "https://drive.example.test/upload/session"}), *replies,
        ])
        self.drive = DriveStockage(lambda: "fake-drive-token", "fake-folder", opener=requests)
        return requests

    def test_partial_drive_range_resumes_at_the_confirmed_byte(self):
        # A partial receipt can end before a 256 KiB chunk boundary.
        partial = 12345
        ack = {"Range": f"bytes=0-{partial - 1}"}
        requests = self.use_drive_replies(
            reply(308, ack), reply(308, ack), reply(201, id="whole-file", size=str(len(self.audio))),
        )
        with self.client() as client:
            location = self.create(client).headers["Location"]
            incomplete = self.patch(client, location, 0, self.audio[:PIECE_ALIGNMENT])
            self.assertEqual(incomplete.status_code, 502)
            self.assertEqual(incomplete.headers["Upload-Offset"], str(partial))
            head = client.head(location, headers=self.auth())
            self.assertEqual(head.headers["Upload-Offset"], str(partial))
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)
            self.assertEqual(self.patch(client, location, partial, self.audio[partial:]).status_code, 204)
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 200)
        probe, resume = [call.args[0] for call in requests.call_args_list[-2:]]
        self.assertEqual(probe.get_header("Content-range"), f"bytes */{len(self.audio)}")
        self.assertEqual(probe.data, b"")
        self.assertEqual(resume.data, self.audio[partial:])

    def test_drive_308_without_range_acknowledges_zero_bytes(self):
        self.use_drive_replies(reply(308), reply(308))
        with self.client() as client:
            location = self.create(client).headers["Location"]
            incomplete = self.patch(client, location, 0, self.audio[:PIECE_ALIGNMENT])
            self.assertEqual(incomplete.status_code, 502)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], "0")

    def test_head_finds_the_completed_file_after_the_final_drive_reply_is_lost(self):
        self.use_drive_replies(
            urllib.error.URLError("connection lost"),
            reply(200, id="whole-file", size=str(len(self.audio))),
        )
        with self.client() as client:
            location = self.create(client).headers["Location"]
            self.assertEqual(self.patch(client, location, 0, self.audio).status_code, 502)
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], str(len(self.audio)))
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 200)
            # Completed uploads are durable; another HEAD needs no storage request.
            self.assertEqual(client.head(location, headers=self.auth()).status_code, 200)

    def test_head_recovers_the_partial_offset_after_an_interrupted_drive_request(self):
        requests = self.use_drive_replies(
            ConnectionResetError("connection reset"),
            reply(308, {"Range": "bytes=0-679"}),
            reply(201, id="whole-file", size=str(len(self.audio))),
        )
        with self.client() as client:
            location = self.create(client).headers["Location"]
            self.assertEqual(self.patch(client, location, 0, self.audio[:PIECE_ALIGNMENT]).status_code, 502)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], "680")
            self.assertEqual(self.patch(client, location, 680, self.audio[680:]).status_code, 204)
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 200)
        self.assertEqual(requests.call_args.args[0].data, self.audio[680:])

    def test_head_checks_the_size_of_an_old_session_before_confirming_it(self):
        requests = self.use_drive_replies(
            reply(200, id="older-file"), reply(200, size="2"),
            reply(200, id="older-file"), reply(200, size=str(len(self.audio))),
        )
        with self.client() as client:
            location = self.create(client).headers["Location"]
            self.assertEqual(client.head(location, headers=self.auth()).status_code, 502)
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], str(len(self.audio)))
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 200)
        metadata_read = requests.call_args.args[0]
        self.assertEqual(metadata_read.get_method(), "GET")
        self.assertIn("/older-file?supportsAllDrives=true&fields=size", metadata_read.full_url)

    def test_invalid_remote_progress_never_produces_a_receipt(self):
        invalid_replies = (
            reply(308, {"Range": "bytes=490-1023"}),
            reply(308, {"Range": f"bytes=0-{len(self.audio) - 1}"}),
            reply(200, id="short-file", size="5"),
            reply(200, size=str(len(self.audio))),
        )
        self.use_drive_replies(*invalid_replies)
        with self.client() as client:
            location = self.create(client).headers["Location"]
            for invalid in invalid_replies:
                with self.subTest(status=invalid.status, headers=invalid.headers):
                    self.assertEqual(client.head(location, headers=self.auth()).status_code, 502)
                    self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)

    def test_delayed_status_probe_cannot_rewind_another_upload_receipt(self):
        with self.client() as client:
            location = self.create(client).headers["Location"]
            job_id = int(location.rsplit("/", 1)[1])
            session = self.db.get_job(job_id)["video_session"]

            def delayed_progress(*_):
                self.assertTrue(self.db.record_mobile_receipt(job_id, session, 0, PIECE_ALIGNMENT, None))
                return UploadProgress(0)

            with patch.object(self.drive, "upload_progress", side_effect=delayed_progress):
                self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], str(PIECE_ALIGNMENT))

    def test_options_announce_tus_and_its_extensions(self):
        with self.client() as client:
            r = client.options("/api/mobile/recordings")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers["Tus-Version"], "1.0.0")
        self.assertEqual(r.headers["Tus-Extension"], "creation,checksum")

    def test_full_upload_with_a_resume_then_done(self):
        with self.client() as client:
            created = self.create(client)
            self.assertEqual(created.status_code, 201, created.text)
            location = created.headers["Location"]
            # Creating again (network cut before the answer) finds the same upload.
            self.assertEqual(self.create(client).headers["Location"], location)
            first = self.audio[:PIECE_ALIGNMENT]
            self.assertEqual(self.patch(client, location, 0, first).headers["Upload-Offset"], str(PIECE_ALIGNMENT))
            # The phone lost the answer: HEAD says where to resume.
            head = client.head(location, headers=self.auth())
            self.assertEqual(head.headers["Upload-Offset"], str(PIECE_ALIGNMENT))
            self.assertEqual(self.patch(client, location, 0, first).status_code, 409)
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)
            r = self.patch(client, location, PIECE_ALIGNMENT, self.audio[PIECE_ALIGNMENT:])
            self.assertEqual(r.status_code, 204, r.text)
            done = client.post(location + "/done", headers=self.auth()).json()
        self.assertEqual(done["url"], f"https://transcript.test/?reunion={done['job_id']}")
        self.assertEqual(done["notification"]["title"], "Réunion reçue")
        self.assertEqual(self.drive.fichiers["drive-1"], self.audio)
        job = self.db.get_job(done["job_id"])
        self.assertEqual(job["status"], "recovered")
        self.assertTrue(job["meeting_date"].startswith("2026-11-23"))

    def test_simultaneous_creations_get_the_same_ready_upload(self):
        # Two server instances share the volume and storage, as during
        # a deployment. Hold the first request while storage opens.
        started = threading.Event()
        release = threading.Event()
        second_authenticated = threading.Event()
        open_upload = self.drive.ouvrir_envoi

        def delayed_open(*args):
            started.set()
            self.assertTrue(release.wait(5))
            return open_upload(*args)

        first_client = self.client()
        other_db = Database(self.db.path)
        second_client = self.client(database=other_db)
        identify = other_db.user_id_for_keycloak

        def identify_second(*args, **kwargs):
            owner = identify(*args, **kwargs)
            second_authenticated.set()
            return owner

        with first_client, second_client, ThreadPoolExecutor(2) as pool, \
                patch.object(self.drive, "ouvrir_envoi", side_effect=delayed_open), \
                patch.object(other_db, "user_id_for_keycloak", side_effect=identify_second):
            first = pool.submit(self.create, first_client)
            try:
                self.assertTrue(started.wait(5))
                second = pool.submit(self.create, second_client)
                self.assertTrue(second_authenticated.wait(5))
                try:
                    second.result(timeout=0.1)
                except FutureTimeout:
                    pass
            finally:
                release.set()
            a, b = first.result(timeout=5), second.result(timeout=5)
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(a.headers["Location"], b.headers["Location"])
        self.assertEqual(len(self.drive.sessions), 1)

    def test_retry_repairs_a_mobile_creation_interrupted_before_storage_opened(self):
        with self.client() as client:
            owner = self.db.user_id_for_keycloak(self.tokens.verifier.identity_from_token(self.tokens.token()),
                                                 link_legacy=False)
            job_id = self.db.create_job(owner_id=owner, filename="interrupted.aac", duration_seconds=10,
                                        model="", language="fr", context={"recovered_from": "mobile",
                                        "checksum": self.sha}, chunks=[])
            retry = self.create(client)
            self.assertEqual(retry.status_code, 201)
            self.assertEqual(retry.headers["Location"], f"/api/mobile/recordings/{job_id}")
            self.assertEqual(self.patch(client, retry.headers["Location"], 0, self.audio).status_code, 204)
            self.assertEqual(self.db.get_job(job_id)["status"], "recovered")

    def test_slow_storage_creation_is_retryable_without_creating_a_second_job(self):
        with self.client() as client:
            owner = self.db.user_id_for_keycloak(self.tokens.verifier.identity_from_token(self.tokens.token()),
                                                 link_legacy=False)
            with creation_lock(self.db.path, owner, self.sha):
                waiting = self.create(client)
            self.assertEqual(waiting.status_code, 503)
            self.assertEqual(waiting.headers["Retry-After"], "1")
            self.assertEqual(self.drive.sessions, {})
            self.assertEqual(self.create(client).status_code, 201)

    def test_storage_open_failure_releases_creation_for_the_next_try(self):
        with self.client() as client:
            with patch.object(self.drive, "ouvrir_envoi", side_effect=StockageIndisponible("hors ligne")):
                self.assertEqual(self.create(client).status_code, 503)
            self.assertEqual(self.create(client).status_code, 201)
            self.assertEqual(len(self.drive.sessions), 1)

    def test_historical_duplicate_prefers_a_ready_file_over_an_empty_row(self):
        with self.client() as client:
            owner = self.db.user_id_for_keycloak(self.tokens.verifier.identity_from_token(self.tokens.token()),
                                                 link_legacy=False)
            args = dict(owner_id=owner, filename="meeting.aac", duration_seconds=10, model="", language="fr",
                        context={"recovered_from": "mobile", "checksum": self.sha}, chunks=[])
            self.db.create_job(**args)
            ready = self.db.create_job(**args)
            self.db.ouvrir_envoi_video(ready, "test-session", len(self.audio))
            self.db.terminer_envoi_video(ready, "test-file")
            retry = self.create(client)
            self.assertEqual(retry.headers["Location"], f"/api/mobile/recordings/{ready}")
            self.assertEqual(self.drive.sessions, {})

    def test_corrupted_piece_is_refused_with_460(self):
        with self.client() as client:
            location = self.create(client).headers["Location"]
            headers = {**self.auth(), "Content-Type": "application/offset+octet-stream",
                       "Upload-Offset": "0", "Upload-Checksum": "sha256 " + base64.b64encode(b"x" * 32).decode()}
            r = client.patch(location, headers=headers, content=self.audio[:PIECE_ALIGNMENT])
            self.assertEqual(r.status_code, 460)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], "0")

    def test_final_piece_can_be_retried_until_storage_confirms_the_file(self):
        first = self.audio[:PIECE_ALIGNMENT]
        last = self.audio[PIECE_ALIGNMENT:]
        with self.client() as client:
            location = self.create(client).headers["Location"]
            self.assertEqual(self.patch(client, location, 0, first).status_code, 204)
            with patch.object(self.drive, "envoyer_morceau", return_value=None):
                result = self.patch(client, location, len(first), last)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], str(len(first)))
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)

            self.assertEqual(self.patch(client, location, len(first), last).status_code, 204)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], str(len(self.audio)))
            receipt = client.post(location + "/done", headers=self.auth())
            self.assertEqual(receipt.status_code, 200)
            self.assertEqual(receipt.json()["received_bytes"], len(self.audio))
            self.assertEqual(self.drive.fichiers["drive-1"], self.audio)

    def test_early_storage_completion_cannot_confirm_a_truncated_recording(self):
        with self.client() as client:
            location = self.create(client).headers["Location"]
            with patch.object(self.drive, "upload_chunk", return_value=UploadProgress(len(self.audio), "early-id")):
                result = self.patch(client, location, 0, self.audio[:PIECE_ALIGNMENT])
            self.assertEqual(result.status_code, 502)
            self.assertEqual(client.head(location, headers=self.auth()).headers["Upload-Offset"], "0")
            self.assertEqual(client.post(location + "/done", headers=self.auth()).status_code, 409)

    def test_unaligned_middle_piece_is_refused(self):
        with self.client() as client:
            location = self.create(client).headers["Location"]
            self.assertEqual(self.patch(client, location, 0, self.audio[:1000]).status_code, 400)

    def test_only_the_phone_client_on_these_routes(self):
        with self.client() as client:
            web = {"Authorization": "Bearer " + self.tokens.token(), "Tus-Resumable": "1.0.0"}
            self.assertEqual(client.post("/api/mobile/recordings", headers=web).status_code, 401)
            # And the phone token opens nothing else.
            self.assertEqual(client.get("/api/jobs", headers={"Authorization": self.auth()["Authorization"]}).status_code, 401)

    def test_phone_token_must_be_limited_to_transcript(self):
        cases = (
            {"remove": ("scope",)},
            {"scope": "openid app-other"},
            {"scope": f"openid app-{AUDIENCE} app-other"},
            {"scope": [f"app-{AUDIENCE}"]},
        )
        with self.client() as client:
            for claims in cases:
                with self.subTest(claims=claims):
                    result = self.create(client, **self.auth(**claims))
                    self.assertEqual(result.status_code, 401)
            accepted = self.create(client, **self.auth(scope=f"openid offline_access app-{AUDIENCE}"))
            self.assertEqual(accepted.status_code, 201)

    def test_someone_else_cannot_see_or_append(self):
        with self.client() as client:
            location = self.create(client).headers["Location"]
            other = self.auth(sub="subject-b", email="b@example.test")
            self.assertEqual(client.head(location, headers=other).status_code, 404)

    def test_missing_checksum_metadata_or_bad_version(self):
        with self.client() as client:
            r = client.post("/api/mobile/recordings", headers={**self.auth(), "Upload-Length": "10",
                                                                "Upload-Metadata": meta(filetype="audio/aac")})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(self.create(client, **{"Tus-Resumable": "0.2.2"}).status_code, 412)

    def test_no_mobile_routes_in_access_mode(self):
        with TestClient(create_app(_settings(Path(tempfile.mkdtemp())), database=self.db)) as client:
            result = client.options("/api/mobile/recordings")
            self.assertNotIn(result.status_code, (200, 204))
            self.assertNotIn("Tus-Version", result.headers)
