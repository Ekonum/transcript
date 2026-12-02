"""Verify the production key-selection paths with simulated services."""

from dataclasses import replace
import io
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from app.main import create_app
from web.bin.check_gemini_grant import check
from cloud_transcription import CloudTranscriptionError
from .test_api import _Fixture
from .test_secrets import GrantNet


class GeminiGrantAppTests(_Fixture):
    def setUp(self):
        super().setUp()
        self.net = GrantNet()
        self.config = replace(self.settings, gemini_key_source="portal",
                              broker_url="https://broker.test/v1/secret",
                              broker_token_url="https://id.test/token",
                              broker_client_secret="fixture-client-credential",
                              dev_api_key="must-not-override-grant", broker_token="unused")

    def test_transcription_uses_only_the_handed_over_key(self):
        with patch("app.secrets.direct_opener", return_value=self.net):
            self.client = self._client_pour(create_app(self.config, database=self.db))
        self.assertEqual(self.client.get("/readyz").status_code, 200)
        job_id = self._create(duration=20)["job_id"]
        response = self.client.put(f"/api/jobs/{job_id}/chunks/0", content=b"synthetic audio")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self._attendre_termine(job_id)["status"], "termine")
        self.assertEqual(self.calls, [("test-key", 0)])
        self.assertEqual(len(self.net.broker_calls), 1)

    def test_refused_grant_reports_unavailable_and_does_not_transcribe(self):
        self.net.responses = [404, 404]
        with patch("app.secrets.direct_opener", return_value=self.net):
            self.client = self._client_pour(create_app(self.config, database=self.db))
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("must-not-override-grant", response.text)
        job_id = self._create(duration=20)["job_id"]
        self.client.put(f"/api/jobs/{job_id}/chunks/0", content=b"synthetic audio")
        self.assertEqual(self._attendre_termine(job_id)["status"], "erreur")
        self.assertEqual(self.calls, [])

    def test_unknown_selection_is_rejected_at_startup(self):
        with self.assertRaisesRegex(RuntimeError, "EKOVIDEO_GEMINI_KEY_SOURCE"):
            create_app(replace(self.config, gemini_key_source="portail"), database=self.db)

    def test_operator_probe_checks_the_grant_before_switching_and_only_prints_status(self):
        config = replace(self.config, gemini_key_source="vault")
        output = io.StringIO()
        with (patch("app.secrets.direct_opener", return_value=self.net),
              patch("web.bin.check_gemini_grant.GeminiClient") as google,
              redirect_stdout(output), redirect_stderr(output)):
            google.return_value.check_access.return_value = {"models": ["fixture"]}
            self.assertEqual(check(config), 0)
            google.assert_called_once_with("test-key", timeout=15)
            google.return_value.check_access.side_effect = CloudTranscriptionError("test-key")
            self.assertEqual(check(config), 1)
            self.net.responses.append(404)
            self.assertEqual(check(config), 1)
            self.assertEqual(google.call_count, 2)
        self.assertNotIn("test-key", output.getvalue())
        self.assertNotIn("fixture-client-credential", output.getvalue())
