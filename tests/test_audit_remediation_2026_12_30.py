"""Regression tests for the 2026-12-30 comprehensive full-stack audit remediation."""
from __future__ import annotations

import os
import pathlib
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from academiq import demo, migrations, schema
from academiq.dashboard import app as appmod


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name)
        self.db_path = self.dir / "academiq.sqlite"
        self._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        self._old_profile = os.environ.get("ACADEMIQ_PROFILE")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        profile = self.dir / "profile.toml"
        profile.write_text('timezone = "UTC"\n', encoding="utf-8")
        os.environ["ACADEMIQ_PROFILE"] = str(profile)
        conn = sqlite3.connect(str(self.db_path))
        try:
            schema.create_all(conn)
            migrations.run_migrations(conn)
        finally:
            conn.close()
        demo.seed_demo(self.db_path)

    def tearDown(self) -> None:
        if self._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_db
        if self._old_profile is None:
            os.environ.pop("ACADEMIQ_PROFILE", None)
        else:
            os.environ["ACADEMIQ_PROFILE"] = self._old_profile
        self._tmp.cleanup()


class StageA1SecurityValidationTests(_TempDbCase):
    def test_host_header_and_dns_rebinding_blocked(self) -> None:
        local = TestClient(appmod.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8000")
        for bad_host in (
            "evil.example",
            "evil.example:8000",
            "127.0.0.1.nip.io:8000",
            "localhost.evil.example",
            "127.0.0.1@evil.example",
            "testserver",
        ):
            resp = local.get("/", headers={"Host": bad_host})
            self.assertEqual(resp.status_code, 403, f"expected 403 for Host={bad_host!r}")
            self.assertEqual(resp.json()["detail"], "Untrusted Host header")

        # Valid loopback Host values work
        self.assertEqual(local.get("/health", headers={"Host": "127.0.0.1:8000"}).status_code, 200)
        self.assertEqual(local.get("/health", headers={"Host": "localhost:8000"}).status_code, 200)

        # IPv6 loopback and IPv4-mapped IPv6 clients work
        v6 = TestClient(appmod.app, client=("::1", 50001), base_url="http://[::1]:8000")
        self.assertEqual(v6.get("/health", headers={"Host": "[::1]:8000"}).status_code, 200)
        mapped = TestClient(appmod.app, client=("::ffff:127.0.0.1", 50002), base_url="http://127.0.0.1:8000")
        self.assertEqual(mapped.get("/health").status_code, 200)

    def test_csrf_blocks_missing_empty_and_foreign_origins(self) -> None:
        c = TestClient(appmod.app, client=("127.0.0.1", 50010), base_url="http://127.0.0.1:8000")
        # All three absent -> blocked
        self.assertEqual(c.post("/scholarships/create", data={"name": "NoHdr"}).status_code, 403)
        # Empty Referer -> blocked
        self.assertEqual(c.post("/scholarships/create", data={"name": "EmptyRef"}, headers={"Referer": ""}).status_code, 403)
        # Null Origin -> blocked
        self.assertEqual(c.post("/scholarships/create", data={"name": "NullOrig"}, headers={"Origin": "null"}).status_code, 403)
        # Foreign Origin / Referer / Sec-Fetch-Site -> blocked
        self.assertEqual(c.post("/scholarships/create", data={"name": "EvilOrig"}, headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(c.post("/scholarships/create", data={"name": "EvilRef"}, headers={"Referer": "https://evil.example/x"}).status_code, 403)
        self.assertEqual(c.post("/scholarships/create", data={"name": "CrossSite"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(c.post("/scholarships/create", data={"name": "NoneSite"}, headers={"Sec-Fetch-Site": "none"}).status_code, 403)

        # Matching Origin / Referer / Sec-Fetch-Site -> allowed (redirects to created scholarship)
        ok_orig = c.post(
            "/scholarships/create",
            data={"name": "AllowedOrigin"},
            headers={"Origin": "http://127.0.0.1:8000"},
            follow_redirects=False,
        )
        self.assertEqual(ok_orig.status_code, 303)
        ok_sfs = c.post(
            "/scholarships/create",
            data={"name": "AllowedSFS"},
            headers={"Sec-Fetch-Site": "same-origin"},
            follow_redirects=False,
        )
        self.assertEqual(ok_sfs.status_code, 303)

        conn = sqlite3.connect(str(self.db_path))
        try:
            names = [r[0] for r in conn.execute("SELECT name FROM scholarships ORDER BY name").fetchall()]
        finally:
            conn.close()
        self.assertEqual(names, ["AllowedOrigin", "AllowedSFS"])

    def test_security_response_headers_present(self) -> None:
        c = TestClient(appmod.app, client=("127.0.0.1", 50020), base_url="http://127.0.0.1:8000")
        resp = c.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
        self.assertEqual(resp.headers.get("referrer-policy"), "same-origin")
        self.assertIn("camera=()", resp.headers.get("permissions-policy", ""))
        csp = resp.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("default-src 'self'", csp)
        self.assertIn("form-action 'self'", csp)
