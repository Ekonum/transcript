"""A person's day of recordings, read by ekotime with the person's token."""

import tempfile
import unittest
from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from .test_api import _settings
from .test_keycloak_identity import AUDIENCE, ISSUER, SignedTokens
from app.db import Database
from app.lecture import fingerprint
from app.main import create_app
from app.user_identity import VerifiedKeycloakIdentity
from cloud_transcription import CloudTranscriptionError, CloudUsage  # importable once app is

CLI = "ekonum-secret"
SUMMARY = "Point avec Acritec sur la reprise des stocks ; import validé, formation fixée au 12."


class ReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tokens = SignedTokens()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "t.db")
        self.settings = _settings(Path(tmp.name), dev_mode=False, auth_mode="keycloak-jwt",
                                  keycloak_issuer=ISSUER, keycloak_audience=AUDIENCE,
                                  keycloak_authorized_party="interactive-test",
                                  context_default="openai")
        self.owner = self.db.user_id_for_keycloak(
            VerifiedKeycloakIdentity(ISSUER, "subject-a", "a@example.test"), link_legacy=False)
        self.completions = patch("app.main.OpenAITextClient.structured",
                                 return_value=({"summary": SUMMARY}, CloudUsage("gpt-test", 900, 60, 0.002)))
        self.structured = self.completions.start(); self.addCleanup(self.completions.stop)

    def client(self, **changes):
        return TestClient(create_app(replace(self.settings, **changes), database=self.db,
                                     keycloak_verifier=self.tokens.verifier,
                                     openai_key=SimpleNamespace(get=lambda: "test-openai")))

    def auth(self, **claims):
        claims.setdefault("scope", f"openid app-{AUDIENCE} app-secret-broker")
        return {"Authorization": "Bearer " + self.tokens.token(azp=CLI, **claims)}

    def meeting(self, *, owner=None, start="2026-12-04T08:30+00:00", transcript="Bonjour à tous.",
                status_done=True, **odoo):
        job_id = self.db.create_job(owner_id=owner or self.owner, filename="4 déc. à 09-30.m4a",
                                    duration_seconds=3725.4, model="gemini-test", language="fr",
                                    context={}, chunks=[(0, 3725.4)])
        self.db.set_meeting_date(job_id, start)
        if status_done:
            self.db.finish_job(job_id, title="Reprise des stocks Acritec", transcript=transcript,
                               speakers={}, technical_terms=[], cost_usd=0.1)
        if odoo:
            self.db.set_odoo_link(job_id, **odoo)
        return job_id

    def read(self, client, day="2026-12-04", **params):
        return client.get("/api/v1/recordings", params={"date": day, **params}, headers=self.auth())

    def test_the_day_lists_start_duration_odoo_record_and_summary(self):
        job_id = self.meeting(model="crm.lead", record_id=42, message_id=7, name="Acritec — ERP")
        with self.client() as client:
            response = self.read(client)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "date": "2026-12-04", "timezone": "Europe/Paris",
            "recordings": [{
                "id": job_id, "started_at": "2026-12-04T09:30:00+01:00",
                "received_at": response.json()["recordings"][0]["received_at"],
                "duration_seconds": 3725.4, "title": "Reprise des stocks Acritec",
                "odoo": {"model": "crm.lead", "id": 42, "name": "Acritec — ERP", "message_id": 7},
                "summary": SUMMARY,
            }],
        })
        with self.db.connect() as conn:
            usage = conn.execute("SELECT step, cost_usd FROM api_usage").fetchall()
        self.assertEqual([tuple(row) for row in usage], [("resume", 0.002)])

    def test_the_summary_is_kept_until_the_transcript_changes(self):
        job_id = self.meeting()
        with self.client() as client:
            self.read(client); self.read(client)
            self.assertEqual(self.structured.call_count, 1)
            with self.db.connect() as conn:
                conn.execute("UPDATE jobs SET transcript = 'Autre texte.' WHERE id = ?", (job_id,))
            self.read(client)
        self.assertEqual(self.structured.call_count, 2)
        self.assertEqual(self.db.get_job(job_id)["summary_source"], fingerprint("Autre texte."))

    def test_a_failed_summary_leaves_the_read_intact_and_retries_later(self):
        self.meeting()
        self.structured.side_effect = CloudTranscriptionError("indisponible")
        with self.client() as client:
            first = self.read(client)
            self.assertEqual(first.status_code, 200)
            self.assertIsNone(first.json()["recordings"][0]["summary"])
            self.structured.side_effect = None
            self.assertEqual(self.read(client).json()["recordings"][0]["summary"], SUMMARY)

    def test_no_summary_past_the_team_budget(self):
        self.meeting()
        self.db.add_api_usage(job_id=None, provider="gemini", model="x", step="", input_tokens=0,
                              output_tokens=0, cost_usd=60)
        with self.client() as client:
            self.assertIsNone(self.read(client).json()["recordings"][0]["summary"])
        self.structured.assert_not_called()

    def test_days_follow_the_requested_time_zone(self):
        late = self.meeting(start="2026-12-04T23:30+00:00")  # 5 Dec 00:30 in Paris
        with self.client() as client:
            self.assertEqual(self.read(client).json()["recordings"], [])
            paris = self.read(client, day="2026-12-05")
            utc = self.read(client, tz="UTC")
            self.assertEqual(self.read(client, tz="Mars/Olympus").status_code, 400)
        self.assertEqual([r["id"] for r in paris.json()["recordings"]], [late])
        self.assertEqual(utc.json()["recordings"][0]["started_at"], "2026-12-04T23:30:00+00:00")

    def test_only_the_person_s_own_transcribed_meetings(self):
        other = self.db.user_id_for_email("b@example.test")
        self.meeting(owner=other)
        self.meeting(status_done=False)
        trashed = self.meeting()
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET deleted_at = '2026-12-05' WHERE id = ?", (trashed,))
        kept = self.meeting(start="2026-12-04T15:00+00:00")
        with self.client() as client:
            self.assertEqual([r["id"] for r in self.read(client).json()["recordings"]], [kept])

    def test_unknown_start_is_null_and_placed_by_reception(self):
        job_id = self.meeting(start=None)
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET created_at = '2026-12-04 10:00:00' WHERE id = ?", (job_id,))
        with self.client() as client:
            recording = self.read(client).json()["recordings"][0]
        self.assertIsNone(recording["started_at"])
        self.assertEqual(recording["received_at"], "2026-12-04T11:00:00+01:00")
        self.assertIsNone(recording["odoo"])

    def test_only_the_cli_token_for_transcript_is_accepted(self):
        with self.client() as client:
            refused = [
                {},
                {"Authorization": "Bearer " + self.tokens.token(azp="ekonum-device", scope=f"openid app-{AUDIENCE}")},
                {"Authorization": "Bearer " + self.tokens.token(azp=CLI, scope="openid app-secret-broker")},
                {"Authorization": "Bearer " + self.tokens.token(azp=CLI, scope=f"openid app-{AUDIENCE} app-sync-hub")},
                {"Authorization": "Bearer " + self.tokens.token(azp=CLI, aud="sync-hub", scope=f"openid app-{AUDIENCE}")},
            ]
            for headers in refused:
                with self.subTest(headers=headers):
                    response = client.get("/api/v1/recordings", params={"date": "2026-12-04"}, headers=headers)
                    self.assertEqual(response.status_code, 401)
            alone = client.get("/api/v1/recordings", params={"date": "2026-12-04"},
                               headers=self.auth(scope=f"openid app-{AUDIENCE}"))
            self.assertEqual(alone.status_code, 200)

    def test_a_read_never_creates_or_links_an_account(self):
        with self.client() as client:
            response = client.get("/api/v1/recordings", params={"date": "2026-12-04"},
                                  headers=self.auth(sub="subject-new", email="new@example.test"))
        self.assertEqual(response.status_code, 403)
        with self.db.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM users WHERE email = 'new@example.test'").fetchone())

    def test_not_offered_outside_keycloak_mode(self):
        with TestClient(create_app(_settings(Path(tempfile.mkdtemp())), database=self.db)) as client:
            self.assertEqual(client.get("/api/v1/recordings", params={"date": "2026-12-04"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
