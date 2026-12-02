"""Browser diagnostics survive restarts without retaining raw client data."""

import unittest

from .test_api import _Fixture
from app.client_diagnostics import browser_family, error_summary
from app.db import Database


class ClientDiagnosticsTests(_Fixture):
    def test_persistent_report_only_contains_technical_details(self):
        job_id = self._create()["job_id"]
        private_value = "private-example"
        with self.assertLogs("ekovideo.web", level="WARNING") as logs:
            response = self.client.post("/api/client-errors", json={
                "job_id": job_id, "stage": "archivage", "file_name": private_value,
                "message": f"Error: Google Drive a refusé PUT (403). {private_value}",
            }, headers={"User-Agent": f"Chrome/137.0.1.1 Safari/537.36 Edg/137.0 {private_value}"})
        self.assertEqual(response.status_code, 204)
        self.assertNotIn(private_value, " ".join(logs.output))
        # A fresh application can read the original SQLite volume.
        reopened = Database(self.settings.db_path)
        with reopened.connect() as conn:
            row = dict(conn.execute("SELECT * FROM client_errors").fetchone())
        self.assertNotIn(private_value, str(row))
        self.assertEqual((row["job_id"], row["stage"], row["message"], row["browser"]),
                         (job_id, "archivage", "HTTP 403", "Edge 137"))
        self.assertTrue(row["created_at"])
        self.db.supprimer_job(job_id)
        with reopened.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM client_errors").fetchone()[0], 0)

    def test_unrelated_unknown_and_pre_job_reports_cannot_attach_to_a_meeting(self):
        job_id = self._create()["job_id"]
        other = self.db.user_id_for_email("other@example.test")
        _, token = self.db.create_api_token(other, "diagnostics")
        for requested in (job_id, job_id + 1, None):
            with self.assertLogs("ekovideo.web", level="WARNING") as logs:
                response = self.client.post("/api/client-errors", json={
                    "job_id": requested, "stage": "private-example", "message": "private-example",
                }, headers={"Authorization": f"Bearer {token}", "User-Agent": "private-example"})
            self.assertEqual(response.status_code, 204)
            self.assertNotIn("private-example", " ".join(logs.output))
        with self.db.connect() as conn:
            rows = conn.execute("SELECT owner_id, job_id, stage, message, browser FROM client_errors").fetchall()
        self.assertEqual([tuple(row) for row in rows],
                         [(other, None, "inconnue", "Erreur non identifiée", "inconnu")] * 3)

    def test_bounds_history_independently_for_each_account_and_expires_old_rows(self):
        other = self.db.user_id_for_email("other@example.test")
        owner = self.db.user_id_for_email(self.settings.dev_user_email)
        self.db.record_client_error(other, None, "envoi", "HTTP 502", "inconnu")
        for _ in range(201):
            self.db.record_client_error(owner, None, "envoi", "HTTP 502", "inconnu")
        with self.db.connect() as conn:
            self.assertEqual(dict(conn.execute(
                "SELECT owner_id, COUNT(*) FROM client_errors GROUP BY owner_id"
            )), {owner: 200, other: 1})
            conn.execute("UPDATE client_errors SET created_at = datetime('now', '-31 days') WHERE owner_id = ?", (other,))
            conn.execute("UPDATE client_errors SET created_at = datetime('now', '-29 days') WHERE owner_id = ?", (owner,))
        self.db.purge_client_errors()
        with self.db.connect() as conn:
            self.assertEqual(dict(conn.execute(
                "SELECT owner_id, COUNT(*) FROM client_errors GROUP BY owner_id"
            )), {owner: 200})


class DiagnosticVocabularyTests(unittest.TestCase):
    def test_browser_and_error_signatures(self):
        self.assertEqual(browser_family("Version/19.2 Mobile/EXAMPLE Safari/604.1"), "Safari 19")
        self.assertEqual(browser_family("Mozilla/5.0 Firefox/140.0"), "Firefox 140")
        self.assertEqual(error_summary("Encoding error."), "Encoding error")
        self.assertEqual(error_summary("QuotaExceededError: private-example"), "Espace local insuffisant")
        self.assertEqual(error_summary("lecture du fichier impossible (fenêtre 1) : network error"),
                         "Lecture du fichier impossible")
        self.assertEqual(error_summary("envoi de la fenêtre 2 refusé (429) : private-example"), "HTTP 429")
