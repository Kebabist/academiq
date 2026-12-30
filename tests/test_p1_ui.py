"""P1 UI and export defect tests.

Covers redirect query/fragment order, IANA timezone validation, CRLF and false
history prevention, export path hiding, optimistic locking, and duplicate
form-submit protection. Tests use isolated temporary databases.
"""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from academiq import migrations, schema
from academiq.dashboard import scholarships_db as sdb


def _fresh_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


class P1UiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pd_ui_", ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.dbp = self.root / "data" / "ui.sqlite"
        self.dbp.parent.mkdir(parents=True, exist_ok=True)
        _fresh_db(self.dbp)
        self._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.dbp)
        from academiq.dashboard.app import app
        self.app = app
        sdb.create_scholarship({
            "id": "V01", "name": "UI Test Scholarship", "university": "Test University",
            "country": "Finland", "supervisor_steps": "Step one\nStep two",
            "supervisor_research_areas": "Area A\nArea B", "verification_status": "unverified",
        })
        sdb.add_deadline("V01", {
            "deadline_type": "Scholarship application", "deadline_date": "2027-01-04",
            "deadline_time": "23:59", "deadline_timezone": "Europe/Helsinki",
            "deadline_date_confidence": "confirmed",
        })
        sdb.create_internship({
            "id": "GI01", "position": "Test Internship", "organization": "Test Org",
            "country": "Japan", "mode": "on-site", "status": "open",
            "verification_status": "unverified",
        })

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_db
        self._tmp.cleanup()

    def _client(self):
        import httpx
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 51001))
        return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"})

    def _run(self, fn):
        return asyncio.run(fn())

    def test_validation_redirect_puts_query_before_fragment(self):
        async def go():
            async with self._client() as c:
                r = await c.post("/scholarships/V01/deadlines/add", data={
                    "deadline_type": "Scholarship application", "deadline_date": "2027-02-01",
                    "deadline_timezone": "Mars/Olympus_Mons", "deadline_date_confidence": "confirmed",
                }, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                loc = r.headers["location"]
                self.assertIn("?error=", loc)
                self.assertTrue(loc.index("?error=") < loc.index("#deadlines"))
                parsed = urlsplit(loc)
                self.assertEqual(parsed.path, "/scholarships/V01")
                self.assertIn("error", parse_qs(parsed.query))
                self.assertEqual(parsed.fragment, "deadlines")
        self._run(go)

    def test_invalid_iana_timezone_rejected_everywhere(self):
        for bad in ("Invalid", "Zone_XYZ", "Mars/Olympus_Mons"):
            with self.assertRaises(sdb.ValidationError):
                sdb.add_deadline("V01", {
                    "deadline_type": "Scholarship application", "deadline_date": "2027-03-01",
                    "deadline_timezone": bad, "deadline_date_confidence": "confirmed",
                })
            with self.assertRaises(sdb.ValidationError):
                sdb.update_internship("GI01", {"deadline_timezone": bad})
        # Common timezone tokens used by existing sources stay allowed.
        sdb.add_deadline("V01", {
            "deadline_type": "Scholarship application", "deadline_date": "2027-03-01",
            "deadline_timezone": "Asia/Tehran", "deadline_date_confidence": "confirmed",
        })
        sdb.update_internship("GI01", {"deadline_timezone": "JST"})

    def test_untouched_form_with_crlf_keeps_lf_and_adds_no_history(self):
        def history_rows():
            conn = sqlite3.connect(str(self.dbp))
            try:
                return conn.execute(
                    "SELECT COUNT(*) FROM funding_history WHERE entity_type='scholarship' "
                    "AND entity_id='V01' AND action='update'").fetchone()[0]
            finally:
                conn.close()
        before = history_rows()
        sch = sdb.get_scholarship("V01")
        posted = {
            "version": sch["version"], "name": sch["name"], "university": sch["university"],
            "country": sch["country"],
            "supervisor_steps": sch["supervisor_steps"].replace("\n", "\r\n"),
            "supervisor_research_areas": sch["supervisor_research_areas"].replace("\n", "\r\n"),
        }

        async def go():
            async with self._client() as c:
                r = await c.post("/scholarships/V01/update", data=posted, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
        self._run(go)
        self.assertEqual(history_rows(), before)
        after = sdb.get_scholarship("V01")
        self.assertEqual(after["supervisor_steps"], "Step one\nStep two")
        self.assertNotIn("\r", after["supervisor_steps"])
        self.assertEqual(after["supervisor_research_areas"], "Area A\nArea B")

    def test_export_hides_absolute_filesystem_path(self):
        async def go():
            async with self._client() as c:
                r = await c.post("/scholarships/export", data={}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                loc = r.headers["location"]
                self.assertIn("exported=export_", loc)
                exported = parse_qs(urlsplit(loc).query)["exported"][0]
                self.assertFalse(Path(exported).is_absolute())
                self.assertNotIn(":", exported)
                page = await c.get(loc)
                self.assertEqual(page.status_code, 200)
                self.assertIn("Export saved as", page.text)
                self.assertIn(exported, page.text)
                self.assertNotIn(str(self.root), page.text)
        self._run(go)

    def test_optimistic_locking_rejects_stale_full_form_save(self):
        sch = sdb.get_scholarship("V01")
        old_version = sch["version"]
        self.assertTrue(sdb.update_scholarship(
            "V01", {"notes": "first writer"}, expected_version=old_version))
        with self.assertRaises(sdb.ValidationError):
            sdb.update_scholarship("V01", {"notes": "second writer"}, expected_version=old_version)
        self.assertEqual(sdb.get_scholarship("V01")["notes"], "first writer")

        it = sdb.get_internship("GI01")
        old_it_version = it["version"]
        sdb.update_internship("GI01", {"notes": "first"}, expected_version=old_it_version)
        with self.assertRaises(sdb.ValidationError):
            sdb.update_internship("GI01", {"notes": "second"}, expected_version=old_it_version)
        self.assertEqual(sdb.get_internship("GI01")["notes"], "first")

        async def go():
            async with self._client() as c:
                r = await c.post("/scholarships/V01/update", data={
                    "version": old_version, "name": "Stale Save",
                }, follow_redirects=False)
                self.assertEqual(r.status_code, 400)
                self.assertIn("changed since you opened the form", r.text)
        self._run(go)

    def test_duplicate_create_submit_creates_one_record(self):
        async def go():
            async with self._client() as c:
                page = await c.get("/scholarships/new")
                token = re.search(r'name="submission_token" value="([^"]+)"', page.text).group(1)
                self.assertIn("data-submitting", page.text)
                data = {"submission_token": token, "name": "Double Submit Scholarship"}
                r1 = await c.post("/scholarships/create", data=data, follow_redirects=False)
                r2 = await c.post("/scholarships/create", data=data, follow_redirects=False)
                self.assertEqual(r1.status_code, 303)
                self.assertEqual(r2.status_code, 303)
                self.assertEqual(r1.headers["location"], r2.headers["location"])
                page2 = await c.get("/internships/new")
                itoken = re.search(r'name="submission_token" value="([^"]+)"', page2.text).group(1)
                idata = {"submission_token": itoken, "position": "Double Submit Intern"}
                i1 = await c.post("/internships/create", data=idata, follow_redirects=False)
                i2 = await c.post("/internships/create", data=idata, follow_redirects=False)
                self.assertEqual(i1.status_code, 303)
                self.assertEqual(i2.status_code, 303)
                self.assertEqual(i1.headers["location"], i2.headers["location"])
        self._run(go)
        conn = sqlite3.connect(str(self.dbp))
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM scholarships WHERE name='Double Submit Scholarship'").fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM internships WHERE position='Double Submit Intern'").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
