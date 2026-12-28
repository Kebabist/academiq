"""HTTP-level smoke and basic accessibility checks for dashboard pages."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from academiq import migrations, schema
from starlette.testclient import TestClient

from academiq.dashboard.app import app, _local_only as _orig_local_only


def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


class UiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.db = Path(cls._td.name) / "ui.sqlite"
        make_db(cls.db)
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.db)
        cls.client = TestClient(app, base_url="http://127.0.0.1:8000")
        app.dependency_overrides = getattr(app, "dependency_overrides", {})
        import academiq.dashboard.app as _appmod
        _appmod._local_only = lambda request: None

    @classmethod
    def tearDownClass(cls):
        import academiq.dashboard.app as _appmod
        _appmod._local_only = _orig_local_only
        cls._td.cleanup()
        os.environ.pop("ACADEMIQ_DB_PATH", None)

    def test_pages_render(self):
        pages = ["/", "/professors", "/universities", "/positions", "/deadlines",
                 "/scholarships", "/internships", "/applications", "/discovery",
                 "/discovery/sources", "/discovery/queue"]
        for page in pages:
            with self.subTest(page=page):
                r = self.client.get(page)
                self.assertEqual(r.status_code, 200, page)

    def test_basic_accessibility_markers(self):
        r = self.client.get("/")
        self.assertIn("Skip to main content", r.text)
        self.assertIn("<main", r.text)
        self.assertIn('lang="en"', r.text)


if __name__ == "__main__":
    unittest.main()
