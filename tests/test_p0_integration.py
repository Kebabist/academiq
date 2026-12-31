"""P0 database-first integration regression tests.

Covers: foreign keys and FK enforcement, migration history and fail-loud
rollback, verified-evidence rule in write helpers, Origin/CSRF POST guard,
and open scholarships on /open-applications.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from academiq import migrations, schema
from academiq.dashboard import db, scholarships_db as sdb


def fresh_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    conn.commit()
    conn.close()
    conn = sqlite3.connect(str(path))
    migrations.run_migrations(conn)
    conn.close()


class P0IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="pd_p0_", ignore_cleanup_errors=True)
        self.db = Path(self.td.name) / "p0.sqlite"
        fresh_db(self.db)
        self.old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self.old_env
        self.td.cleanup()

    def test_foreign_keys_and_connect_enforcement(self):
        conn = db.connect()
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        conn.close()
        conn = sqlite3.connect(str(self.db))
        deadline_fks = {(r[2], r[3], r[6]) for r in conn.execute(
            "PRAGMA foreign_key_list(program_deadlines)")}
        self.assertIn(("university_programs", "university_program_id", "SET NULL"), deadline_fks)
        self.assertIn(("scholarships", "scholarship_id", "CASCADE"), deadline_fks)
        scholarship_fks = {(r[2], r[3], r[6]) for r in conn.execute(
            "PRAGMA foreign_key_list(scholarships)")}
        self.assertIn(("university_programs", "university_program_id", "SET NULL"), scholarship_fks)
        conn.close()

        sid = sdb.create_scholarship({"name": "FK Scholarship", "university": "FK Uni", "country": "Austria"})
        sdb.add_funding(sid, {"component_type": "tuition", "description": "Tuition"})
        sdb.add_document(sid, {"name": "CV"})
        future = (date.today() + timedelta(days=20)).isoformat()
        sdb.add_deadline(sid, {
            "deadline_type": "Scholarship application", "deadline_date": future,
            "deadline_time": "23:59", "deadline_timezone": "Europe/Vienna"})
        conn = db.connect()
        conn.execute("SELECT university_program_id FROM scholarships WHERE id=?", (sid,)).fetchone()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO program_deadlines(university_program_id, deadline_type, deadline_date) "
                "VALUES ('missing-program', 'Scholarship application', ?)", (future,))
        conn.execute("DELETE FROM scholarships WHERE id=?", (sid,))
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id=?", (sid,)).fetchone()[0], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM scholarship_funding WHERE scholarship_id=?", (sid,)).fetchone()[0], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM scholarship_documents WHERE scholarship_id=?", (sid,)).fetchone()[0], 0)
        # Deleting a programme clears the scholarship link instead of leaving a dangling id.
        sid2 = sdb.create_scholarship({"name": "FK Scholarship 2", "university": "FK Uni", "country": "Austria"})
        pid2 = conn.execute("SELECT university_program_id FROM scholarships WHERE id=?", (sid2,)).fetchone()[0]
        conn.execute("DELETE FROM university_programs WHERE id=?", (pid2,))
        self.assertIsNone(conn.execute(
            "SELECT university_program_id FROM scholarships WHERE id=?", (sid2,)).fetchone()[0])
        conn.close()

    def test_migration_history_and_legacy_failure_rolls_back(self):
        conn = sqlite3.connect(str(self.db))
        self.assertEqual(migrations.run_migrations(conn), [])
        names = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        self.assertEqual(names, {name for name, *_ in migrations.STEPS})
        conn.close()

        legacy = Path(self.td.name) / "legacy-missing.sqlite"
        raw = sqlite3.connect(str(legacy))
        raw.execute("CREATE TABLE professors (id TEXT PRIMARY KEY, professor TEXT, status TEXT)")
        raw.execute("INSERT INTO professors(id, professor, status) VALUES ('p1', 'Legacy', 'new')")
        raw.commit()
        raw.close()
        raw = sqlite3.connect(str(legacy))
        with self.assertRaises(migrations.MigrationError):
            migrations.run_migrations(raw)
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("scholarships", tables)
        self.assertNotIn("schema_migrations", tables)
        self.assertEqual(raw.execute("SELECT status FROM professors WHERE id='p1'").fetchone()[0], "new")
        raw.close()

    def test_verified_evidence_rule_in_helpers(self):
        with self.assertRaises(sdb.ValidationError):
            sdb.create_scholarship({"name": "No Evidence", "verification_status": "verified"})
        sid = sdb.create_scholarship({
            "name": "With Evidence", "verification_status": "verified",
            "source_url": "https://example.org/with-evidence"})
        with self.assertRaises(sdb.ValidationError):
            sdb.update_scholarship(sid, {"source_url": "", "source_evidence": ""})
        self.assertEqual(sdb.get_scholarship(sid)["source_url"], "https://example.org/with-evidence")
        sdb.update_scholarship(sid, {"source_url": "", "source_evidence": "Official quote"})
        with self.assertRaises(sdb.ValidationError):
            sdb.update_scholarship(sid, {"source_evidence": ""})
        self.assertEqual(sdb.get_scholarship(sid)["source_evidence"], "Official quote")

        with self.assertRaises(sdb.ValidationError):
            sdb.create_internship({"position": "Verified Intern", "verification_status": "verified"})
        iid = sdb.create_internship({
            "position": "Intern", "source_url": "https://example.org/intern",
            "verification_status": "unverified"})
        conn = db.connect()
        conn.execute("UPDATE internships SET verification_status='verified' WHERE id=?", (iid,))
        conn.close()
        with self.assertRaises(sdb.ValidationError):
            sdb.update_internship(iid, {"source_url": ""})
        self.assertEqual(sdb.get_internship(iid)["source_url"], "https://example.org/intern")

    def test_post_origin_guard_blocks_cross_origin(self):
        from starlette.testclient import TestClient
        from academiq.dashboard import app as appmod
        sid = sdb.create_scholarship({"name": "Origin Test Scholarship", "archived": "0"})
        client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 51010),
                            follow_redirects=False, raise_server_exceptions=False)
        r = client.post(f"/scholarships/{sid}/archive", data={"archived": "1", "next": "/scholarships"},
                        headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(sdb.get_scholarship(sid)["archived"])
        r = client.post(f"/scholarships/{sid}/archive", data={"archived": "1", "next": "/scholarships"},
                        headers={"Referer": "https://evil.example/form"})
        self.assertEqual(r.status_code, 403)
        r = client.post(f"/scholarships/{sid}/archive", data={"archived": "1", "next": "/scholarships"},
                        headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)
        r = client.post("/settings/hidden-countries", json={"countries": ["Iran"]},
                        headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        # Same-origin POST is accepted.
        r = client.post(f"/scholarships/{sid}/archive", data={"archived": "1", "next": "/scholarships"},
                        headers={"Origin": "http://127.0.0.1:8000"})
        self.assertEqual(r.status_code, 303)
        self.assertTrue(sdb.get_scholarship(sid)["archived"])

    def test_open_applications_includes_open_scholarships(self):
        future = (date.today() + timedelta(days=25)).isoformat()
        sch_deadline = (date.today() + timedelta(days=15)).isoformat()
        conn = db.connect()
        conn.execute(
            "INSERT INTO university_programs(id, university, location_country, track, program_name) "
            "VALUES ('prog-open', 'Open Program University', 'Canada', 'masters', 'MSc Open')")
        conn.execute(
            "INSERT INTO program_deadlines(university_program_id, deadline_type, deadline_date) "
            "VALUES ('prog-open', 'application', ?)", (future,))
        conn.close()
        sid = sdb.create_scholarship({
            "name": "Open Scholarship Opportunity", "university": "Open Scholarship University",
            "country": "Austria", "application_status": "open", "funding_level": "full"})
        sdb.add_deadline(sid, {
            "deadline_type": "Scholarship application", "deadline_date": sch_deadline,
            "deadline_time": "23:59", "deadline_timezone": "Europe/Vienna", "cycle_label": "2027"})
        sdb.create_scholarship({"name": "Closed Scholarship", "application_status": "closed"})
        rows = db.get_open_applications(100)
        kinds = {r["kind"] for r in rows}
        self.assertIn("program", kinds)
        self.assertIn("scholarship", kinds)
        sch_row = next(r for r in rows if r["kind"] == "scholarship" and r["scholarship_id"] == sid)
        self.assertEqual(sch_row["closes_on"], sch_deadline)
        self.assertEqual(sch_row["application_status"], "open")
        self.assertFalse(any(r.get("name") == "Closed Scholarship" for r in rows))
        from starlette.testclient import TestClient
        from academiq.dashboard import app as appmod
        client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 51011),
                            follow_redirects=False, raise_server_exceptions=False)
        r = client.get("/open-applications")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Open Scholarship Opportunity", r.text)
        self.assertIn("Open Program University", r.text)


if __name__ == "__main__":
    unittest.main()


class P0TimezoneAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="pd_tz_", ignore_cleanup_errors=True)
        self.db = Path(self.td.name) / "tz.sqlite"
        fresh_db(self.db)
        self.old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self.old_env

    def test_valid_timezone_accepts_iana_and_legacy(self):
        self.assertTrue(sdb.valid_timezone("Europe/Berlin"))
        self.assertTrue(sdb.valid_timezone("UTC"))
        self.assertTrue(sdb.valid_timezone("UTC+2"))
        self.assertTrue(sdb.valid_timezone(""))
        self.assertFalse(sdb.valid_timezone("Mars/Olympus"))
        self.assertFalse(sdb.valid_timezone("NotATimezone"))

    def test_migration_reruns_when_version_lowered(self):
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE schema_migrations SET version = 0")
        conn.commit()
        applied = migrations.run_migrations(conn)
        self.assertTrue(len(applied) > 0)
        conn.close()

    def test_migration_is_idempotent(self):
        conn = sqlite3.connect(str(self.db))
        self.assertEqual(migrations.run_migrations(conn), [])
        conn.close()


class P0ApplicationLinkTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="pd_app_", ignore_cleanup_errors=True)
        self.db = Path(self.td.name) / "app.sqlite"
        fresh_db(self.db)
        self.old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self.old_env

    def test_application_links_scholarship_and_creates_events(self):
        conn = db.connect()
        conn.execute("INSERT INTO university_programs (id, university, program_name, track) VALUES (?,?,?,?)",
                     ("prog1", "Test Uni", "MSc", "scholarship"))
        conn.execute("""INSERT INTO scholarships (id, name, university, university_program_id)
            VALUES (?,?,?,?)""", ("S1", "Test Schol", "Test Uni", "prog1"))
        conn.execute("""INSERT INTO program_deadlines
            (university_program_id, deadline_type, deadline_date, cycle_label, scholarship_id)
            VALUES (?,?,?,?,?)""", ("prog1", "Application", "2027-01-10", "OPEN NOW", "S1"))
        conn.commit()
        conn.close()

        app_id = db.create_application("My App", program_id="prog1", semester="OPEN NOW")
        db.sync_application_events(app_id, "prog1", "OPEN NOW")
        row = db.connect().execute("SELECT scholarship_id FROM applications WHERE id=?", (app_id,)).fetchone()
        self.assertEqual(row["scholarship_id"], "S1")
        events = db.connect().execute("SELECT COUNT(*) FROM application_events WHERE application_id=?", (app_id,)).fetchone()[0]
        self.assertGreater(events, 0)
