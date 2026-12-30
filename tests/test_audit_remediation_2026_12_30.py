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


class StageA2DataIntegrityAndMigrationsTests(_TempDbCase):
    def test_p1_04_position_status_preserves_notes_and_validates_status(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO positions(id, title, institution, track, status, application_status, application_notes) "
                "VALUES ('POS-A2-1', 'ML PhD', 'Test Uni', 'phd', 'open', 'not_applied', 'Keep this note')"
            )
            conn.commit()
        finally:
            conn.close()

        c = TestClient(appmod.app, client=("127.0.0.1", 50030), base_url="http://127.0.0.1:8000",
                       headers={"Origin": "http://127.0.0.1:8000"})
        r_bad = c.post("/position/POS-A2-1/application-status", data={"application_status": "not_a_status"})
        self.assertEqual(r_bad.status_code, 400)
        r_ok = c.post("/position/POS-A2-1/application-status", data={"application_status": "applied"})
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("Keep this note", r_ok.text)
        conn = sqlite3.connect(str(self.db_path))
        try:
            st, notes = conn.execute(
                "SELECT application_status, application_notes FROM positions WHERE id='POS-A2-1'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(st, "applied")
        self.assertEqual(notes, "Keep this note")

    def test_p1_07_real_university_program_not_overwritten_by_scholarship_edit(self) -> None:
        from academiq.dashboard import scholarships_db as sdb
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO university_programs(id, university, location_country, department_url, track, program_name, funding_info, funding_confidence) "
                "VALUES ('real-msc-cs', 'Real Uni', 'Germany', 'https://real.example/msc', 'masters', 'MSc CS', 'Real funding', 'confirmed')"
            )
            conn.execute(
                "INSERT INTO scholarships(id, name, university, country, university_program_id, verification_status, application_status, funding_level, funding_category, eligibility_status, degree_level) "
                "VALUES ('DISC-REAL1', 'Disc Schol', 'Real Uni', 'Germany', 'real-msc-cs', 'unverified', 'open', 'unknown', 'discovery', 'unknown', 'master')"
            )
            conn.commit()
        finally:
            conn.close()

        sdb.update_scholarship("DISC-REAL1", {
            "funding_summary": "Scholarship overwrite attempt",
            "official_url": "https://other.example/schol",
        })
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT department_url, program_name, funding_info, funding_confidence FROM university_programs WHERE id='real-msc-cs'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("https://real.example/msc", "MSc CS", "Real funding", "confirmed"))

        # Synthetic container row still syncs
        sid = sdb.create_scholarship({"name": "Synth Schol", "university": "Synth U", "country": "NL"})
        sdb.update_scholarship(sid, {"funding_summary": "Updated summary"})
        conn = sqlite3.connect(str(self.db_path))
        try:
            info = conn.execute(
                "SELECT funding_info FROM university_programs WHERE id=?", (f"prog-{sid.lower()}",)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(info, "Updated summary")

    def test_p1_08_deadline_survives_program_delete_and_migrates_from_v1(self) -> None:
        from academiq.dashboard import db, scholarships_db as sdb
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT INTO university_programs(id, university, location_country, track, program_name) "
                "VALUES ('up-del-1', 'Delete Uni', 'Austria', 'masters', 'MSc AI')"
            )
            conn.execute(
                "INSERT INTO scholarships(id, name, university, country, university_program_id, verification_status, application_status, funding_level, funding_category, eligibility_status, degree_level) "
                "VALUES ('SCH-DEL-1', 'Survivor Schol', 'Delete Uni', 'Austria', 'up-del-1', 'unverified', 'open', 'full', 'government', 'likely', 'master')"
            )
            conn.execute(
                "INSERT INTO program_deadlines(university_program_id, scholarship_id, deadline_type, deadline_date, deadline_date_confidence) "
                "VALUES ('up-del-1', 'SCH-DEL-1', 'Scholarship application', '2027-06-15', 'confirmed')"
            )
            conn.commit()
            conn.execute("DELETE FROM university_programs WHERE id='up-del-1'")
            conn.commit()
            row = conn.execute(
                "SELECT university_program_id, scholarship_id, deadline_date FROM program_deadlines WHERE scholarship_id='SCH-DEL-1'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, (None, "SCH-DEL-1", "2027-06-15"))
        rows, total = db.get_all_deadlines(upcoming_only=False)
        self.assertTrue(any(r.get("scholarship_id") == "SCH-DEL-1" and r.get("university") == "Delete Uni" for r in rows))
        self.assertGreaterEqual(total, 1)
        self.assertEqual(len(sdb.get_scholarship("SCH-DEL-1")["deadlines"]), 1)

        # Verify v1 (NOT NULL + CASCADE) migrates to v2 (nullable + SET NULL)
        legacy = self.dir / "legacy_v1_fk.sqlite"
        lconn = sqlite3.connect(str(legacy))
        try:
            schema.create_all(lconn)
            migrations.run_migrations(lconn)
            lconn.execute("DROP TABLE program_deadlines")
            lconn.execute(
                """CREATE TABLE program_deadlines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    university_program_id TEXT NOT NULL REFERENCES university_programs(id) ON DELETE CASCADE,
                    deadline_type TEXT, deadline_date TEXT, deadline_date_confidence TEXT,
                    cycle_label TEXT, description TEXT, source_url TEXT,
                    calendar_event_created INTEGER DEFAULT 0, calendar_event_id TEXT, reminder_event_id TEXT,
                    deadline_time TEXT, deadline_timezone TEXT,
                    scholarship_id TEXT REFERENCES scholarships(id) ON DELETE CASCADE
                )"""
            )
            lconn.execute("UPDATE schema_migrations SET version=1 WHERE name='p0-foreign-keys'")
            lconn.commit()
            applied = migrations.run_migrations(lconn)
            self.assertIn("p0-foreign-keys", applied)
            fks = lconn.execute("PRAGMA foreign_key_list(program_deadlines)").fetchall()
            up_fk = next(f for f in fks if f[3] == "university_program_id")
            self.assertEqual(up_fk[6], "SET NULL")
            notnull = next(r[3] for r in lconn.execute("PRAGMA table_info(program_deadlines)").fetchall() if r[1] == "university_program_id")
            self.assertEqual(notnull, 0)
        finally:
            lconn.close()

    def test_p1_09_multiple_manual_funding_components_and_bounds(self) -> None:
        from academiq.dashboard import scholarships_db as sdb
        sid = sdb.create_scholarship({"name": "Two Stipends"})
        f1 = sdb.add_funding(sid, {"component_type": "stipend", "description": "Living", "amount_value": "1000", "currency": "EUR", "frequency": "monthly"})
        f2 = sdb.add_funding(sid, {"component_type": "stipend", "description": "Housing", "amount_value": "400", "currency": "EUR", "frequency": "monthly"})
        self.assertNotEqual(f1, f2)
        for bad_amt in ("-50", "inf", "nan"):
            with self.assertRaises(sdb.ValidationError):
                sdb.add_funding(sid, {"component_type": "stipend", "description": "Bad", "amount_value": bad_amt})

    def test_p2_14_triggers_reject_null_required_enums(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO discovery_runs(source_id, status) VALUES ('ror', NULL)")
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, review_status) "
                    "VALUES ('ror', 'university', 'n1', 'NullStatus', NULL)"
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, match_confidence) "
                    "VALUES ('ror', 'university', 'n2', 'NullConf', NULL)"
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, degree_track) "
                    "VALUES ('ror', 'university', 'n3', 'NullTrack', NULL)"
                )
            conn.rollback()
        finally:
            conn.close()

    def test_p2_15_import_preserves_terminal_doc_status_and_internship_fields(self) -> None:
        from academiq import scholarships_import as simp
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "INSERT INTO scholarships(id, name, verification_status, application_status, funding_level, funding_category, eligibility_status, degree_level, manually_edited) "
                "VALUES ('IMP-1', 'Imp Schol', 'verified', 'open', 'full', 'government', 'likely', 'master', 0)"
            )
            conn.execute(
                "INSERT INTO scholarship_documents(scholarship_id, name, completed, submission_status, sort_order, created_at, updated_at) "
                "VALUES ('IMP-1', 'Motivation letter', 1, 'submitted', 1, '2026-01-01', '2026-01-01')"
            )
            conn.execute(
                "INSERT INTO internships(id, organization, position, country, mode, paid, pay_text, status, verification_status, manually_edited) "
                "VALUES ('INT-IMP-1', 'Lab A', 'ML Intern', 'Germany', 'hybrid', 'paid', 'EUR 1500/month', 'open', 'source_checked', 0)"
            )
            conn.commit()
            imp = simp.Importer(self.db_path, self.dir, self.dir / "reports")
            imp._add_document_if_missing(conn, "IMP-1", "Motivation letter", completed=False, update_existing=True, manual_edit=False)
            sub = conn.execute(
                "SELECT submission_status, completed FROM scholarship_documents WHERE scholarship_id='IMP-1'"
            ).fetchone()
            self.assertEqual((sub["submission_status"], sub["completed"]), ("submitted", 0))

            imp._upsert_internship(conn, {
                "id": "INT-IMP-1", "organization": "Lab A", "position": "ML Intern Updated",
                "country": "", "mode": "hybrid", "paid": "paid", "pay_text": "",
                "status": "open", "verification_status": "source_checked",
            })
            row = conn.execute(
                "SELECT position, country, pay_text FROM internships WHERE id='INT-IMP-1'"
            ).fetchone()
            self.assertEqual((row["position"], row["country"], row["pay_text"]), ("ML Intern Updated", "Germany", "EUR 1500/month"))
            hist_n = conn.execute(
                "SELECT COUNT(*) FROM funding_history WHERE entity_type='internship' AND entity_id='INT-IMP-1'"
            ).fetchone()[0]
            self.assertGreaterEqual(hist_n, 1)
        finally:
            conn.close()
