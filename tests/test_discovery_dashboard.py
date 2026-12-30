"""HTTP-level tests for discovery dashboard bulk and digest routes."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from academiq import migrations, schema
from academiq.discovery import service, store
from starlette.testclient import TestClient

from academiq.dashboard import app as appmod
from academiq.dashboard.app import _local_only as _orig_local_only


def make_db(path: Path) -> list[int]:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()
    service.ensure_ready(path)
    conn = store.connect(path)
    ids = []
    for i in range(3):
        cid, _ = store.stage_candidate(
            conn,
            {"entity_type": "professor", "external_id": f"b{i}", "name": f"Bulk {i}",
             "university": "U", "country": "", "url": "http://x", "summary": "",
             "confidence": 0.5},
            "ror", 1, "2026-01-01", None, None,
        )
        ids.append(cid)
    conn.close()
    return ids


class DiscoveryDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.db = Path(cls._td.name) / "dash.sqlite"
        cls.ids = make_db(cls.db)
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.db)
        cls.client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})
        appmod._local_only = lambda request: None

    @classmethod
    def tearDownClass(cls):
        appmod._local_only = _orig_local_only
        cls._td.cleanup()
        os.environ.pop("ACADEMIQ_DB_PATH", None)

    def test_bulk_approve_route(self):
        r = self.client.post(
            "/discovery/queue/bulk",
            data={"action": "approve", "candidate_ids": [str(self.ids[0]), str(self.ids[1])]},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertIn("Bulk%20approve", r.headers.get("location", ""))
        conn = store.connect(self.db)
        self.assertEqual(store.get_candidate(conn, self.ids[0])["review_status"], "approved")
        self.assertEqual(store.get_candidate(conn, self.ids[1])["review_status"], "approved")
        conn.close()

    def test_bulk_empty_selection(self):
        r = self.client.post(
            "/discovery/queue/bulk",
            data={"action": "approve", "candidate_ids": []},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertIn("No%20candidates", r.headers.get("location", ""))

    def test_digest_mark_seen_route(self):
        # stage a fresh candidate so banner count > 0
        conn = store.connect(self.db)
        store.stage_candidate(
            conn,
            {"entity_type": "professor", "external_id": "d1", "name": "Digest",
             "university": "U", "country": "", "url": "http://x", "summary": "",
             "confidence": 0.5},
            "ror", 1, "2026-01-01", None, None,
        )
        conn.close()
        r = self.client.get("/discovery")
        self.assertEqual(r.status_code, 200)
        self.assertIn("new candidate(s) since", r.text)
        r2 = self.client.post("/discovery/digest/seen", follow_redirects=False)
        self.assertEqual(r2.status_code, 303)
        self.assertEqual(r2.headers.get("location"), "/discovery")
        r3 = self.client.get("/discovery")
        self.assertNotIn("new candidate(s) since", r3.text)


if __name__ == "__main__":
    unittest.main()
