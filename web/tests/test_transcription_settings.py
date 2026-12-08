"""The saved engine is a team setting with server-side authorization."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from .test_api import _Client, _settings
from app.db import Database
from app.enqueteur import Conclusion
from app.main import SESSION_COOKIE, create_app
from app.openai_text import DIARIZE_MODEL, TEXT_MODEL
from app.secrets import SecretError
from app.sonde import Indices
from app.user_identity import VerifiedKeycloakIdentity
from cloud_transcription import DEFAULT_CLOUD_MODEL


class TranscriptionSettingsTest(TestCase):
    route = "/api/admin/transcription"
    job_payload = {"filename": "recette.mp3", "duration_seconds": 15}

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.members = {
            "admin-fixture": "admin@example.test",
            "member-fixture": "member@example.test",
        }
        self.verifier = Mock(configured=True)
        self.verifier.email_from_token.side_effect = self.members.__getitem__
        self.settings = _settings(
            self.root, dev_mode=False, transcription_admins=frozenset({"access:admin@example.test"}),
        )
        self.admin = {"Cf-Access-Jwt-Assertion": "admin-fixture"}
        self.member = {"Cf-Access-Jwt-Assertion": "member-fixture"}

    def client(self, **injections):
        return _Client(create_app(self.settings, verifier=self.verifier,
                                  gemini_key=Mock(**{"get.return_value": "synthetic-gemini"}),
                                  openai_key=Mock(**{"get.return_value": "synthetic-openai"}),
                                  **injections))

    def test_only_configured_humans_can_read_or_update_the_setting(self):
        db = Database(self.settings.db_path)
        owner = db.user_id_for_email("admin@example.test")
        _, token = db.create_api_token(owner, "synthetic")
        with self.client(database=db) as client:
            for headers in (self.member, {"Authorization": f"Bearer {token}"}, {"Cf-Access-Jwt-Assertion": "member-fixture", "X-Admin": "true"}):
                self.assertFalse(client.get("/api/me", headers=headers).json()["can_configure_transcription"])
                self.assertEqual(client.get(self.route, headers=headers).status_code, 403)
                self.assertEqual(client.put(self.route, headers=headers, json={"provider": "openai"}).status_code, 403)
            self.assertTrue(client.get("/api/me", headers=self.admin).json()["can_configure_transcription"])
            self.assertEqual(client.put(self.route, headers=self.admin, json={"provider": "unknown"}).status_code, 422)
        self.assertIsNone(db.transcription_provider())

    def test_choice_applies_to_new_jobs_and_probe_and_survives_restart(self):
        with self.client() as client:
            old_job = client.post("/api/jobs", headers=self.member, json=self.job_payload).json()
            self.assertEqual(old_job["model"], DEFAULT_CLOUD_MODEL)
            self.assertEqual(client.put(self.route, headers=self.admin, json={"provider": "openai"}).json()["provider"],
                             "openai")
            with patch("app.main.identifier", return_value=Indices()) as identify:
                self.assertEqual(client.post("/api/probe", headers=self.member, content=b"audio").status_code, 200)
                self.assertEqual(identify.call_args.kwargs["model_id"], TEXT_MODEL)
        with self.client() as client:
            job = client.post("/api/jobs", headers=self.member, json=self.job_payload).json()
            self.assertEqual(job["model"], DIARIZE_MODEL)
            self.assertEqual(client.get(f"/api/jobs/{old_job['job_id']}", headers=self.member).json()["model"],
                             DEFAULT_CLOUD_MODEL)
            self.assertEqual(client.put(self.route, headers=self.admin, json={"provider": "gemini"}).status_code, 200)
            self.assertEqual(client.post("/api/jobs", headers=self.member, json=self.job_payload).json()["model"],
                             DEFAULT_CLOUD_MODEL)
            self.assertEqual(client.get(f"/api/jobs/{job['job_id']}", headers=self.member).json()["model"],
                             DIARIZE_MODEL)

    def test_no_change_when_target_key_is_missing(self):
        broken_key = Mock(**{"get.side_effect": SecretError("indisponible")})
        with _Client(create_app(self.settings, verifier=self.verifier, openai_key=broken_key)) as client:
            self.assertEqual(client.put(self.route, headers=self.admin, json={"provider": "openai"}).status_code, 503)
            self.assertEqual(client.get(self.route, headers=self.admin).json()["provider"], "gemini")

    def test_portal_admin_stays_authorized_after_email_change(self):
        issuer = "https://identity.example.test/realms/test"
        db = Database(self.settings.db_path)
        settings = _settings(self.root, dev_mode=False, auth_mode="keycloak-jwt",
                             keycloak_issuer=issuer, keycloak_audience="test", keycloak_authorized_party="test",
                             transcription_admins=frozenset({"keycloak:admin-subject"}))
        admin = db.user_id_for_keycloak(VerifiedKeycloakIdentity(issuer, "admin-subject", "admin@example.test"),
                                       link_legacy=False)
        db.user_id_for_keycloak(VerifiedKeycloakIdentity(issuer, "admin-subject", "new@example.test"),
                                link_legacy=False)
        other = db.user_id_for_keycloak(VerifiedKeycloakIdentity(issuer, "member-subject", "admin@example.test"),
                                       link_legacy=False)
        with _Client(create_app(settings, database=db)) as client:
            client.cookies.set(SESSION_COOKIE, db.open_web_session(admin, 1))
            self.assertEqual(client.get(self.route).status_code, 200)
            client.cookies.set(SESSION_COOKIE, db.open_web_session(other, 1))
            self.assertEqual(client.get(self.route).status_code, 403)

    def test_hydrogen_engine_transcribes_on_gemini_and_keeps_context_on_gemini(self):
        with self.client() as client:
            saved = client.put(self.route, headers=self.admin, json={"provider": "hydrogen"})
            self.assertEqual(saved.json()["provider"], "hydrogen")
            self.assertEqual(client.get(self.route, headers=self.admin).json()["provider"], "hydrogen")
            job = client.post("/api/jobs", headers=self.member, json=self.job_payload).json()
            self.assertEqual(job["model"], "gemini-4-hydrogen")
            with patch("app.main.identifier", return_value=Indices()) as identify:
                self.assertEqual(client.post("/api/probe", headers=self.member, content=b"audio").status_code, 200)
                self.assertNotEqual(identify.call_args.kwargs.get("model_id"), TEXT_MODEL)

    def test_hydrogen_is_priced_for_the_budget_guard(self):
        from cloud_transcription import CLOUD_TRANSCRIPTION_MODELS
        entry = next(e for e in CLOUD_TRANSCRIPTION_MODELS if e["id"] == "gemini-4-hydrogen")
        self.assertEqual((entry["price_in_per_1m"], entry["price_out_per_1m"]), (1.50, 7.50))
        self.assertFalse(entry.get("default"))
        self.assertEqual(CLOUD_TRANSCRIPTION_MODELS[0]["id"], DEFAULT_CLOUD_MODEL)

    def test_context_and_text_steps_can_run_on_openai_under_a_gemini_engine(self):
        with self.client() as client:
            saved = client.put(self.route, headers=self.admin,
                               json={"provider": "hydrogen", "context_provider": "openai"}).json()
            self.assertEqual(saved, {"provider": "hydrogen", "context_provider": "openai"})
            job = client.post("/api/jobs", headers=self.member, json=self.job_payload).json()
            self.assertEqual(job["model"], "gemini-4-hydrogen")
            with patch("app.main.identifier", return_value=Indices()) as identify:
                self.assertEqual(client.post("/api/probe", headers=self.member, content=b"audio").status_code, 200)
                self.assertEqual(identify.call_args.kwargs["model_id"], TEXT_MODEL)
            back = client.put(self.route, headers=self.admin,
                              json={"provider": "hydrogen", "context_provider": "gemini"}).json()
            self.assertEqual(back["context_provider"], "gemini")

    def test_openai_is_the_default_for_context_outside_tests(self):
        self.settings = replace(self.settings, context_default="openai")
        with self.client() as client:
            self.assertEqual(client.get(self.route, headers=self.admin).json()["context_provider"], "openai")

    def test_probe_fetches_the_requesting_users_agenda_during_the_audio_probe(self):
        self.settings = replace(self.settings, context_default="openai")
        db = Database(self.settings.db_path)
        owner = db.user_id_for_email("member@example.test")
        listening, calendar_started = Event(), Event()
        meeting = {"name": "Atelier fictif", "resource_model": "project.task", "resource_id": 41}
        record = {"model": "project.task", "id": 41, "name": "Atelier fictif"}

        def listen(path, **_):
            listening.set()
            self.assertTrue(calendar_started.wait(4))
            self.assertEqual(Path(path).read_bytes(), b"audio")
            return Indices(organisations=["Atelier fictif"])

        def meetings(**_):
            calendar_started.set()
            self.assertTrue(listening.wait(4))
            return [meeting]

        gateway = Mock(configured=True)
        gateway.meetings.side_effect = meetings
        gateway.resume_dossier.return_value = record
        gateway_for_owner = Mock(return_value=gateway)

        def conclude(_, *, agenda_hint, lire, **kwargs):
            self.assertEqual(agenda_hint, {"heure_enregistrement_utc": "2026-12-01T08:30:00+00:00",
                                          "reunions": [meeting]})
            self.assertEqual(lire("project.task", 41), record)
            self.assertEqual(lire("project.task", 41), record)
            return Conclusion(dossier=record, confiance="probable")

        with (self.client(database=db, odoo_factory=gateway_for_owner) as client,
              patch("app.main.identifier", side_effect=listen),
              patch("app.main.enqueter_confirme", side_effect=conclude)):
            response = client.post("/api/probe", params={"moment": "2026-12-01T09:30:00+01:00"},
                                   headers=self.member, content=b"audio")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["investigation"]["record"], record)
        self.assertIn("agenda;dur=", response.headers["Server-Timing"])
        gateway.meetings.assert_called_once()
        gateway.resume_dossier.assert_called_once_with("project.task", 41)
        self.assertTrue(all(call.args == (owner,) for call in gateway_for_owner.call_args_list))

    def test_sol_probe_retries_only_the_failed_investigation_and_records_both_models(self):
        from app.openai_context import SOL_CONTEXT_MODEL, SolContextUnavailable
        from app.openai_text import CONTEXT_AUDIO_MODEL
        from cloud_transcription import CloudUsage

        self.settings = replace(self.settings, context_default="openai", openai_context_sol_fast=True)
        db = Database(self.settings.db_path)
        gateway = Mock(configured=True)
        record = {"model": "project.project", "id": 41, "name": "Atelier fictif"}
        sol_text = CloudUsage(SOL_CONTEXT_MODEL, 400, 50, .004)
        abandoned = CloudUsage(SOL_CONTEXT_MODEL, 300, 10, .002)
        terra = CloudUsage(TEXT_MODEL, 200, 30, .001)
        listen_session = MagicMock()
        listen_session.__enter__.return_value = listen_session
        listen_session.structured.return_value = ({"organisations": ["Atelier fictif"]}, sol_text)
        hunt_session = MagicMock(usage=abandoned)
        hunt_session.__enter__.return_value = hunt_session

        heard = Mock(segments=[{"text": "Atelier fictif"}],
                     usage=CloudUsage(CONTEXT_AUDIO_MODEL, 100, 20, .003))

        def hunt(_clues, **options):
            if "investigation_factory" in options:
                raise SolContextUnavailable("Interruption simulée.")
            return Conclusion(dossier=record, confiance="probable", usage=terra)

        with (self.client(database=db, odoo_factory=lambda _: gateway) as client,
              patch("app.sonde.OpenAITranscribeProvider.transcribe", return_value=heard) as listen,
              patch("app.main.SolContextConnection", side_effect=[
                  listen_session, hunt_session,
              ]),
              patch("app.main.enqueter_confirme", side_effect=hunt) as investigate):
            response = client.post("/api/probe", headers=self.member, content=b"audio")
            original_model = client.post("/api/jobs", headers=self.member, json=self.job_payload).json()["model"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["investigation"]["record"], record)
        self.assertEqual(response.json()["cost_usd"], .010)
        metrics = dict(pair.split(";dur=") for pair in response.headers["Server-Timing"].split(", "))
        self.assertEqual(set(metrics), {"sonde_ecoute", "sonde_identification", "enquete", "total"})
        self.assertTrue(all(0 <= float(value) <= float(metrics["total"]) for value in metrics.values()))
        self.assertEqual(original_model, DEFAULT_CLOUD_MODEL)
        listen.assert_called_once()
        self.assertEqual(investigate.call_count, 2)
        with db.connect() as conn:
            usage = conn.execute("SELECT step, model, cost_usd FROM api_usage ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in usage], [
            ("sonde_ecoute", CONTEXT_AUDIO_MODEL, .003),
            ("sonde_identification", SOL_CONTEXT_MODEL, .004),
            ("sonde_enquete_repli", SOL_CONTEXT_MODEL, .002),
            ("sonde_enquete", TEXT_MODEL, .001),
        ])

    def test_paid_audio_is_recorded_if_text_identification_fails(self):
        from app.openai_text import CONTEXT_AUDIO_MODEL
        from cloud_transcription import CloudTranscriptionError, CloudUsage

        self.settings = replace(self.settings, context_default="openai", openai_context_sol_fast=False)
        db = Database(self.settings.db_path)
        heard = Mock(segments=[{"text": "Bonjour"}], usage=CloudUsage(CONTEXT_AUDIO_MODEL, 10, 2, .003))
        with (self.client(database=db) as client,
              patch("app.sonde.OpenAITranscribeProvider.transcribe", return_value=heard),
              patch("app.sonde.OpenAITextClient.structured", side_effect=CloudTranscriptionError("indisponible"))):
            response = client.post("/api/probe", headers=self.member, content=b"audio")
        self.assertEqual(response.status_code, 502)
        with db.connect() as conn:
            usage = conn.execute("SELECT step, model, cost_usd FROM api_usage").fetchall()
        self.assertEqual([tuple(row) for row in usage], [("sonde_ecoute", CONTEXT_AUDIO_MODEL, .003)])
