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


class StageA3RecoveryAuditAndDemoSafetyTests(_TempDbCase):
    def test_p1_10_demo_seed_idempotent_and_reset_refuses_non_demo(self) -> None:
        # Calling seed_demo twice must not duplicate child rows
        conn = sqlite3.connect(str(self.db_path))
        try:
            ev1 = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            dl1 = conn.execute("SELECT COUNT(*) FROM program_deadlines").fetchone()[0]
            is_demo = conn.execute("SELECT value FROM config WHERE key='is_demo'").fetchone()[0]
            confs = {r[0] for r in conn.execute("SELECT DISTINCT deadline_date_confidence FROM program_deadlines").fetchall()}
            stages = {r[0] for r in conn.execute("SELECT DISTINCT stage FROM evidence").fetchall()}
        finally:
            conn.close()
        self.assertEqual(is_demo, "1")
        self.assertEqual(confs, {"confirmed"})
        self.assertEqual(stages, {"deep_reviewed"})
        demo.seed_demo(self.db_path)
        conn = sqlite3.connect(str(self.db_path))
        try:
            ev2 = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            dl2 = conn.execute("SELECT COUNT(*) FROM program_deadlines").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((ev1, dl1), (ev2, dl2))

        # Non-demo DB refused unless force=True, and force=True saves .pre-reset
        prod = self.dir / "prod.sqlite"
        pconn = sqlite3.connect(str(prod))
        try:
            schema.create_all(pconn)
            pconn.execute("INSERT INTO professors(id, professor, university) VALUES ('keep-me', 'Dr Keep', 'Keep U')")
            pconn.commit()
        finally:
            pconn.close()
        with self.assertRaises(RuntimeError):
            demo.reset_db(prod)
        self.assertTrue(prod.exists())
        demo.reset_db(prod, force=True)
        self.assertFalse(prod.exists())
        self.assertTrue(prod.with_name("prod.sqlite.pre-reset").exists())

        # Demo DB resets cleanly without force
        demo.reset_db(self.db_path)
        self.assertFalse(self.db_path.exists())

    def test_p1_11_and_p2_18_restore_recovers_corrupt_and_validates_backup(self) -> None:
        import gzip
        from unittest import mock
        from academiq import backup
        from academiq.dashboard import db, scholarships_db as sdb

        bk = backup.backup(self.db_path, dest_dir=self.dir / "bk", log=lambda *a: None)
        corrupt = self.dir / "corrupt.sqlite"
        corrupt.write_bytes(b"NOT A SQLITE DATABASE AT ALL")
        corrupt.with_name("corrupt.sqlite-wal").write_bytes(b"stale wal")
        backup.restore(bk, corrupt, force=False, log=lambda *a: None)
        self.assertEqual(corrupt.with_name("corrupt.sqlite.pre-restore").read_bytes(), b"NOT A SQLITE DATABASE AT ALL")
        self.assertTrue(corrupt.with_name("corrupt.sqlite.pre-restore-wal").exists())
        self.assertFalse(corrupt.with_name("corrupt.sqlite-wal").exists())
        conn = sqlite3.connect(str(corrupt))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

        # Non-Academiq SQLite rejected
        other_db = self.dir / "other.sqlite"
        oconn = sqlite3.connect(str(other_db))
        try:
            oconn.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY)")
            oconn.commit()
        finally:
            oconn.close()
        other_gz = self.dir / "other.sqlite.gz"
        with open(other_db, "rb") as fin, gzip.open(other_gz, "wb") as fout:
            fout.write(fin.read())
        with self.assertRaises(ValueError):
            backup.restore(other_gz, self.dir / "dest.sqlite", force=True, log=lambda *a: None)

        # Decompressed size cap enforced
        with mock.patch.object(backup, "_MAX_RESTORE_BYTES", 1024):
            with self.assertRaises(ValueError):
                backup.restore(bk, self.dir / "dest2.sqlite", force=True, log=lambda *a: None)

        # Atomic favorite toggle, duplicate update_deadline check, doc submission_status validation
        self.assertTrue(db.toggle_favorite_university("MIT"))
        self.assertFalse(db.toggle_favorite_university("MIT"))
        sid = sdb.create_scholarship({"name": "Dup Deadline Test"})
        d1 = sdb.add_deadline(sid, {"deadline_type": "Scholarship application", "deadline_date": "2027-03-01"})
        d2 = sdb.add_deadline(sid, {"deadline_type": "Scholarship application", "deadline_date": "2027-04-01"})
        self.assertNotEqual(d1, d2)
        with self.assertRaises(sdb.ValidationError):
            sdb.update_deadline(d2, {"deadline_type": "Scholarship application", "deadline_date": "2027-03-01"})
        with self.assertRaises(sdb.ValidationError):
            sdb.add_document(sid, {"name": "CV", "submission_status": "bogus_state"})

    def test_p2_13_audit_handles_hash_in_path_and_checks_integrity(self) -> None:
        from academiq import audit
        hash_dir = self.dir / "dir#1"
        hash_dir.mkdir()
        target = hash_dir / "db#copy.sqlite"
        import shutil
        shutil.copy2(self.db_path, target)
        lines = audit.audit(target)
        text = "\n".join(lines)
        self.assertIn("integrity_check: ok", text)
        self.assertIn("foreign_key_violations: 0", text)
        self.assertIn("tables: university_programs=", text)
        # Ensure no stray truncated file named 'db' was created in hash_dir
        self.assertFalse((hash_dir / "db").exists())


class StageA4GmailCliAndWorkerReliabilityTests(_TempDbCase):
    def test_p1_01_worker_gmail_scan_cli_passes_dry_run_and_status(self) -> None:
        from unittest import mock
        from academiq import cli
        with mock.patch("academiq.workers.gmail_scan.scan", return_value=True) as m_scan:
            rc = cli.main(["worker", "gmail-scan", "--dry-run", "--db", str(self.db_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(m_scan.call_args.kwargs["dry_run"])
        with mock.patch("academiq.workers.gmail_scan.show_status") as m_status:
            rc = cli.main(["worker", "gmail-scan", "--status", "--db", str(self.db_path)])
            self.assertEqual(rc, 0)
            m_status.assert_called_once()

    def test_p1_02_gmail_extra_includes_oauthlib(self) -> None:
        import tomllib
        pyproject = pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        gmail_deps = data["project"]["optional-dependencies"]["gmail"]
        self.assertTrue(any(d.startswith("google-auth-oauthlib") for d in gmail_deps))

    def test_p1_05_draft_email_records_str_and_dict_draft_ids(self) -> None:
        import json
        from unittest import mock
        from academiq.profile import load_profile
        from academiq.workers import tasks
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            prof_id = conn.execute("SELECT id FROM professors LIMIT 1").fetchone()[0]
            conn.execute(
                "INSERT INTO paper_recommendations(professor_id, title, venue, year, rank) "
                "VALUES (?, 'Paper A', 'STOC', 2025, 1)", (prof_id,)
            )
            t1 = conn.execute(
                "INSERT INTO agent_tasks(professor_id, task_type, status, requested_at) "
                "VALUES (?, 'draft_email', 'in_progress', '2026-01-01')", (prof_id,)
            ).lastrowid
            t2 = conn.execute(
                "INSERT INTO agent_tasks(professor_id, task_type, status, requested_at) "
                "VALUES (?, 'draft_email', 'in_progress', '2026-01-01')", (prof_id,)
            ).lastrowid
            conn.commit()
            prof_profile = load_profile()
            with mock.patch("academiq.workers.tasks.gmail_client.get_service", return_value=object()), \
                 mock.patch("academiq.workers.tasks.gmail_client.create_draft", return_value="draft-str-123"):
                tasks.process_draft_email(conn, dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (t1,)).fetchone()), prof_profile, None)
            p1 = json.loads(conn.execute("SELECT result_payload FROM agent_tasks WHERE id=?", (t1,)).fetchone()[0])
            self.assertEqual(p1["gmail_draft_id"], "draft-str-123")
            self.assertTrue(p1["gmail_saved"])

            with mock.patch("academiq.workers.tasks.gmail_client.get_service", return_value=object()), \
                 mock.patch("academiq.workers.tasks.gmail_client.create_draft", return_value={"id": "draft-dict-456"}):
                tasks.process_draft_email(conn, dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (t2,)).fetchone()), prof_profile, None)
            p2 = json.loads(conn.execute("SELECT result_payload FROM agent_tasks WHERE id=?", (t2,)).fetchone()[0])
            self.assertEqual(p2["gmail_draft_id"], "draft-dict-456")
        finally:
            conn.close()

    def test_p2_19_pagination_utc_cursor_dblp_and_openalex_errors(self) -> None:
        from unittest import mock
        import httpx
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.openalex import OpenAlexAuthorsConnector
        from academiq.gmail import client as gclient
        from academiq.scoring import digest
        from academiq.workers import gmail_scan

        # Pagination across nextPageToken
        pages = [
            {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "tok2"},
            {"messages": [{"id": "m3"}, {"id": "m4"}]},
        ]
        calls = []

        class _FakeExec:
            def __init__(self, payload):
                self._p = payload

            def execute(self):
                return self._p

        class _FakeMessages:
            def list(self, **kw):
                calls.append(kw)
                return _FakeExec(pages[len(calls) - 1])

        class _FakeUsers:
            def messages(self):
                return _FakeMessages()

        class _FakeService:
            def users(self):
                return _FakeUsers()

        ids = gclient.search_message_ids(_FakeService(), "from:a@b", max_results=3)
        self.assertEqual(ids, ["m1", "m2", "m3"])
        self.assertEqual(calls[1].get("pageToken"), "tok2")

        # UTC ISO cursor on successful scan
        with mock.patch("academiq.workers.gmail_scan.gmail_sent_search", return_value=[]), \
             mock.patch("academiq.workers.gmail_scan.gmail_search", return_value=[]):
            self.assertTrue(gmail_scan.scan(dry_run=False, db_path=self.db_path))
        conn = sqlite3.connect(str(self.db_path))
        try:
            cur_val = conn.execute("SELECT value FROM config WHERE key=?", (gmail_scan.LAST_SCAN_KEY,)).fetchone()[0]
        finally:
            conn.close()
        self.assertIn("+00:00", cur_val)

        # DBLP off-host redirect blocked and oversized body capped
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/redir":
                return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
            return httpx.Response(200, content=b"x" * 200)

        with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
            _, err_redir = digest.safe_dblp_get(hc, "https://api.dblp.org/redir")
            self.assertIn("disallowed", err_redir)
            _, err_big = digest.safe_dblp_get(hc, "https://api.dblp.org/big", max_bytes=50)
            self.assertIn("exceeded", err_big)

        # OpenAlex propagates error when all topic lookups fail
        conn_oa = OpenAlexAuthorsConnector({})
        ctx = ConnectorContext(query="ml", topics=["ml"], limit=2)
        with mock.patch.object(conn_oa, "_get", side_effect=RuntimeError("openalex 503")):
            with self.assertRaises(RuntimeError):
                conn_oa.fetch(ctx)


class StageA5ApiValidationAndDiscoveryStateTests(_TempDbCase):
    def test_p1_06_allowed_hosts_cannot_be_cleared_or_widened_by_query(self) -> None:
        from academiq.discovery import store as dstore
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.official_pages import OfficialPageConnector
        from academiq.discovery.connectors.rss_feed import RssFeedConnector

        conn = dstore.connect(self.db_path)
        try:
            dstore.seed_sources(conn)
            before = dstore.get_source(conn, "radboud_rsp")["allowed_hosts"]
        finally:
            conn.close()
        self.assertTrue(before)

        c = TestClient(appmod.app, client=("127.0.0.1", 50040), base_url="http://127.0.0.1:8000",
                       headers={"Origin": "http://127.0.0.1:8000"}, follow_redirects=False)
        r = c.post("/discovery/sources/radboud_rsp/update", data={"enabled": "0", "allowed_hosts": ""})
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=", r.headers["location"])
        conn = dstore.connect(self.db_path)
        try:
            self.assertEqual(dstore.get_source(conn, "radboud_rsp")["allowed_hosts"], before)
        finally:
            conn.close()

        from academiq.discovery.connectors.base import ConnectorError
        for cls in (OfficialPageConnector, RssFeedConnector):
            connector = cls("test-src", {"urls": ["https://allowed.example/feed"]})
            ctx = ConnectorContext(query="https://evil.example/steal", http_get=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not fetch")))
            with self.assertRaises(ConnectorError) as cm:
                connector.fetch(ctx)
            self.assertIn("outside allowed_hosts", str(cm.exception))

    def test_p2_01_and_p3_11_api_validation_and_health_503(self) -> None:
        from unittest import mock
        c = TestClient(appmod.app, client=("127.0.0.1", 50041), base_url="http://127.0.0.1:8000",
                       headers={"Origin": "http://127.0.0.1:8000"})
        # Bad JSON / wrong types -> 400
        self.assertEqual(c.post("/bulk-status", content="{bad", headers={"Content-Type": "application/json"}).status_code, 400)
        self.assertEqual(c.post("/bulk-status", json={"ids": "not-a-list", "status": "contacted"}).status_code, 400)
        self.assertEqual(c.post("/bulk-status", json={"ids": ["x"], "status": "invalid_st"}).status_code, 400)
        self.assertEqual(c.post("/settings/hidden-countries", content="[]", headers={"Content-Type": "application/json"}).status_code, 400)
        self.assertEqual(c.post("/settings/hidden-countries", json={"show_hidden": "yes"}).status_code, 400)
        self.assertEqual(c.post("/professor/no-such-prof/status", data={"status": "contacted"}).status_code, 404)
        self.assertEqual(c.post("/professor/no-such-prof/status", data={"status": "bad_status"}).status_code, 400)
        self.assertEqual(c.post("/professor/no-such-prof/notes", data={"notes": "hi"}).status_code, 404)
        self.assertEqual(c.post("/professor/no-such-prof/status-detail", data={"status": "contacted"}).status_code, 404)
        self.assertEqual(c.post("/university/mit/tier", data={"tier": "ZZZ"}).status_code, 400)

        # Ensure no orphan status_history inserted for missing professor
        conn = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM status_history WHERE professor_id='no-such-prof'").fetchone()[0], 0)
        finally:
            conn.close()

        # /health returns 503 with generic detail
        with mock.patch("academiq.dashboard.db.count_professors", side_effect=RuntimeError("secret path C:/leak")):
            h = c.get("/health")
        self.assertEqual(h.status_code, 503)
        self.assertNotIn("secret", h.text)

    def test_p2_16_p2_20_discovery_state_and_candidate_clear(self) -> None:
        from unittest import mock
        from academiq.discovery import store as dstore
        conn = dstore.connect(self.db_path)
        try:
            dstore.seed_sources(conn)
            with mock.patch("academiq.discovery.http.validate_fetch_url", return_value=None):
                ok, _ = dstore.add_custom_source(
                    conn, source_id="tmp-src", organization="Tmp Org",
                    urls="https://tmp.example/list", connector="official_page",
                    entity_types=["internship"], allowed_hosts="tmp.example",
                )
            self.assertTrue(ok)
            rid = dstore.start_run(conn, "tmp-src", "official_page", "", "manual")
            cid, _ = dstore.stage_candidate(conn, {
                "entity_type": "internship", "external_id": "i-1", "name": "Original Intern",
                "organization": "Tmp Org", "country": "Germany", "url": "https://tmp.example/i1",
                "summary": "Initial summary", "notes": "keep?", "confidence": 0.7,
            }, "tmp-src", rid, "2026-12-30", {}, {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None})
            # Check MIT does not substring-match Smith College
            conn.execute("INSERT INTO university_programs(id, university, track, program_name) VALUES ('smith', 'Smith College', 'phd', 'CS')")
            conn.commit()
            dup_mit = dstore.resolve_duplicate(conn, {"entity_type": "university", "name": "MIT", "external_id": "mit1"}, "ror")
            self.assertEqual(dup_mit["match_confidence"], "new")
        finally:
            conn.close()

        # Reviewer edits name & summary; rescan must preserve them
        self.assertTrue(dstore.review_action(self.db_path, cid, "edit", edits={"name": "Edited Intern", "summary": "Edited summary"})["ok"])
        conn = dstore.connect(self.db_path)
        try:
            dstore.stage_candidate(conn, {
                "entity_type": "internship", "external_id": "i-1", "name": "Rescanned Name",
                "organization": "Tmp Org", "country": "Germany", "url": "https://tmp.example/i1",
                "summary": "Rescanned summary", "confidence": 0.7,
            }, "tmp-src", rid, "2026-12-30", {}, {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None})
            got = dstore.get_candidate(conn, cid)
            self.assertEqual((got["name"], got["summary"]), ("Edited Intern", "Edited summary"))
        finally:
            conn.close()

        # Self-ref / missing mark_duplicate and missing approve merge_target rejected
        self.assertFalse(dstore.review_action(self.db_path, cid, "mark_duplicate", duplicate_of=cid)["ok"])
        self.assertFalse(dstore.review_action(self.db_path, cid, "mark_duplicate", duplicate_of=999999)["ok"])
        self.assertFalse(dstore.review_action(self.db_path, cid, "approve", merge_target="nonexistent-id")["ok"])

        # Candidate edit POST clears optional summary field
        c = TestClient(appmod.app, client=("127.0.0.1", 50042), base_url="http://127.0.0.1:8000",
                       headers={"Origin": "http://127.0.0.1:8000"}, follow_redirects=False)
        rc = c.post(f"/discovery/candidate/{cid}/action", data={"action": "edit", "name": "Edited Intern", "summary": ""})
        self.assertEqual(rc.status_code, 303)
        conn = dstore.connect(self.db_path)
        try:
            self.assertEqual(dstore.get_candidate(conn, cid)["summary"], "")
        finally:
            conn.close()

        # Approve internship uses valid enum values ('on-site', 'unknown')
        res = dstore.review_action(self.db_path, cid, "approve")
        self.assertTrue(res["ok"])
        iid = res["candidate"]["promoted_entity_id"]
        conn = dstore.connect(self.db_path)
        try:
            mode, paid = conn.execute("SELECT mode, paid FROM internships WHERE id=?", (iid,)).fetchone()
            self.assertEqual((mode, paid), ("on-site", "unknown"))
            # Deleting custom source cleans child rows
            ok_del, _ = dstore.delete_custom_source(conn, "tmp-src")
            self.assertTrue(ok_del)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_candidates WHERE source_id='tmp-src'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_runs WHERE source_id='tmp-src'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_p2_24_branded_html_404_and_json_404(self) -> None:
        c = TestClient(appmod.app, client=("127.0.0.1", 50043), base_url="http://127.0.0.1:8000")
        html_r = c.get("/does-not-exist-404", headers={"Accept": "text/html"})
        self.assertEqual(html_r.status_code, 404)
        self.assertIn("Page not found", html_r.text)
        self.assertIn("Academiq", html_r.text)
        json_r = c.get("/does-not-exist-404", headers={"Accept": "application/json"})
        self.assertEqual(json_r.status_code, 404)
        self.assertEqual(json_r.json()["detail"], "Not Found")


class StageA6FrontendContractsTests(_TempDbCase):
    def test_p1_12_to_p1_16_and_p2_05_p2_12_template_contracts(self) -> None:
        from academiq.discovery import store as dstore

        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO positions(id, title, institution, track, status, deadline, professor_name) "
                "VALUES ('POS-NULL-1', 'Null Fields Pos', 'Test U', 'phd', 'open', NULL, NULL)"
            )
            conn.commit()
        finally:
            conn.close()
        dconn = dstore.connect(self.db_path)
        try:
            dstore.seed_sources(dconn)
            rid = dstore.start_run(dconn, "ror", "ror", "x", "manual")
            cid, _ = dstore.stage_candidate(dconn, {
                "entity_type": "scholarship", "external_id": None, "name": "Null Ext Schol",
                "country": "Germany", "url": "https://example.org/s", "confidence": 0.6,
            }, "ror", rid, "2026-12-30", {}, {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None})
        finally:
            dconn.close()

        c = TestClient(appmod.app, client=("127.0.0.1", 50050), base_url="http://127.0.0.1:8000")
        # P1-13: applications URL input is not gated behind x-show
        apps_html = c.get("/applications").text
        self.assertNotIn('x-show="autofill && autofill.department_url"', apps_html)
        # P1-14: discovery_queue sync does not OR-merge hidden inputs
        dq_html = c.get("/discovery/queue?ran=Bulk+approve%3A+1+done").text
        self.assertNotIn("mobileInput.checked || desktopInput.checked", dq_html)
        self.assertIn("Bulk approve: 1 done", dq_html)  # P2-05 ran banner rendered
        # P1-15: path_seg escapes slashes cleanly
        self.assertEqual(appmod.templates.env.filters["path_seg"]("a/b c"), "a%2Fb%20c")
        # P1-16: no nested <a> inside <button> on /country/{name}
        ct_html = c.get("/country/United%20States").text
        self.assertNotIn("@click.stop", ct_html)
        # P2-12: no literal None for null position fields or null external_id
        pos_html = c.get("/positions").text
        self.assertIn("Null Fields Pos", pos_html)
        self.assertNotIn(">None<", pos_html.replace("\n", "").replace(" ", ""))
        cand_html = c.get(f"/discovery/candidate/{cid}").text
        self.assertNotIn("font-mono text-xs\">None<", cand_html)
        # P2-10: dirty guard wired on scholarship_detail and discovery_candidate
        self.assertIn("data-dirty-guard", cand_html)


class StageBAccessibilityAndUiTests(_TempDbCase):
    def test_stage_b_contrast_tables_search_and_map(self) -> None:
        from academiq.dashboard import scholarships_db as sdb
        sdb.create_scholarship({"name": "Aurora AI Fellowship", "university": "Aurora U", "country": "Sweden"})
        sdb.create_internship({"position": "Summer ML Intern", "organization": "Nordic Lab", "country": "Sweden", "mode": "hybrid", "paid": "paid", "status": "open"})
        conn = sqlite3.connect(str(self.db_path))
        try:
            prof_id = conn.execute("SELECT id FROM professors LIMIT 1").fetchone()[0]
            conn.execute("INSERT INTO agent_tasks(professor_id, task_type, status, requested_at) VALUES (?, 'fetch_papers', 'pending', '2026-12-30T10:00:00Z')", (prof_id,))
            conn.execute("INSERT INTO positions(id, title, institution, track, status) VALUES ('POS-B1', 'PhD Pos', 'Test U', 'phd', 'open')")
            conn.execute("INSERT INTO applications(id, name, status) VALUES ('APP-B1', 'Test App', 'not_applied')")
            conn.commit()
        finally:
            conn.close()
        c = TestClient(appmod.app, client=("127.0.0.1", 50060), base_url="http://127.0.0.1:8000")

        # P2-03: no text-sky-500 on scholarships or internships
        self.assertNotIn("text-sky-500", c.get("/scholarships").text)
        self.assertNotIn("text-sky-500", c.get("/internships").text)
        # P2-04 / P2-06: tokens & hover:pd-danger exist in CSS
        css = (pathlib.Path(__file__).resolve().parents[1] / "academiq/dashboard/static/academiq.css").read_text(encoding="utf-8")
        tw = (pathlib.Path(__file__).resolve().parents[1] / "academiq/dashboard/static/tailwind-input.css").read_text(encoding="utf-8")
        self.assertIn("--c-border-control", tw)
        self.assertIn(".hover\\:pd-danger:hover", css)
        self.assertIn("[hidden] { display: none !important; }", css)
        # P2-22: System Integrity tooltip removed, global search includes scholarships
        self.assertNotIn("System Integrity", c.get("/scholarships").text)
        sr = c.get("/search?q=Aurora")
        self.assertEqual(sr.status_code, 200)
        self.assertIn("Aurora AI Fellowship", sr.text)
        # P2-23: key tables include scope="col" and caption
        for route in ("/scholarships", "/internships", "/deadlines", "/positions", "/shortlist", "/activity", "/applications"):
            html = c.get(route).text
            self.assertIn('scope="col"', html, route)
            self.assertIn('<caption class="sr-only">', html, route)
        # P3-04 & P2-22: map uses Academiq sage-teal legend, aria-labels, no __mapDebug
        mh = c.get("/map").text
        self.assertIn('aria-label="Zoom in"', mh)
        self.assertIn("rgb(126 199 184", mh)
        self.assertNotIn("rgb(96 165 250", mh)
        self.assertNotIn("__mapDebug", mh)
        # Dead /tiers-board route removed
        self.assertEqual(c.get("/tiers-board", headers={"Accept": "application/json"}).status_code, 404)
        # P3-06: follow-ups typo fixed
        self.assertNotIn("unanswered threshold 21-day threshold", c.get("/follow-ups").text)


class StageCHttpExportsCliAndPerfTests(_TempDbCase):
    def test_p2_08_p3_09_proxy_disabled_ipv6_allowlist_and_safe_href_creds(self) -> None:
        import os
        import urllib.request
        from unittest import mock
        from academiq.discovery import http as dhttp, normalize as dnorm

        # In Python 3.12, build_opener(ProxyHandler({})) omits ProxyHandler so env proxies are ignored.
        proxy_handlers = [h for h in dhttp._OPENER.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(proxy_handlers, [])
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999", "HTTP_PROXY": "http://127.0.0.1:9999"}):
            default_op = urllib.request.build_opener()
            pinned_op = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                dhttp._SafeRedirectHandler(),
                dhttp._PinnedHTTPHandler(),
                dhttp._PinnedHTTPSHandler(),
            )
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) for h in default_op.handlers))
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in pinned_op.handlers))
        # Bracketed IPv6 literal with port is normalized and blocked as loopback
        with self.assertRaises(dhttp.HttpError):
            dhttp.normalize_host_allowlist("[::1]:8080")
        # safe_href rejects credentials even when allow_relative=True
        self.assertEqual(dnorm.safe_href("https://user:pass@example.org/x", allow_relative=True), "")
        self.assertEqual(dnorm.safe_href("https://example.org/ok", allow_relative=True), "https://example.org/ok")

    def test_p2_17_export_missing_db_xml_ctrl_and_sheets(self) -> None:
        import zipfile
        from academiq import scholarships_export as sexp
        from academiq.dashboard import scholarships_db as sdb

        missing = self.dir / "nope.sqlite"
        with self.assertRaises(FileNotFoundError):
            sexp.export_all(missing, self.dir / "out-missing")
        self.assertFalse(missing.exists())

        sid = sdb.create_scholarship({
            "name": "Ctrl\x0bChar|Test", "university": "Uni|X", "country": "DE",
            "notes": "line1\x00line2", "application_status": "open",
        })
        sdb.add_deadline(sid, {"deadline_type": "Scholarship application", "deadline_date": "2020-01-01"})
        out = self.dir / "export_out"
        manifest = sexp.export_all(self.db_path, out)
        # Past deadline excluded from next_dl in report markdown
        md = (out / "funding_database_report.md").read_text(encoding="utf-8")
        self.assertNotIn("2020-01-01", md)
        self.assertIn("CtrlChar/Test", md)
        self.assertNotIn("\x0b", md)
        self.assertNotIn("\x00", md)
        # XLSX is valid XML with History & Imports sheets and stripped illegal control chars
        with zipfile.ZipFile(manifest["files"]["xlsx"]) as z:
            wb = z.read("xl/workbook.xml").decode("utf-8")
            self.assertIn('name="History"', wb)
            self.assertIn('name="Imports"', wb)
            sheet1 = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertNotIn("\x0b", sheet1)
            self.assertNotIn("\x00", sheet1)

    def test_p2_21_bare_discovery_and_init_db_and_perf_indexes(self) -> None:
        import os
        from academiq import cli
        old_cwd = os.getcwd()
        os.chdir(self.dir)
        try:
            # Bare `academiq discovery` and both `--db` orderings exit 0
            self.assertEqual(cli.main(["discovery", "--db", str(self.db_path)]), 0)
            self.assertEqual(cli.main(["discovery", "--db", str(self.db_path), "status"]), 0)
            self.assertEqual(cli.main(["discovery", "status", "--db", str(self.db_path)]), 0)
            # `academiq init --db` creates target DB cleanly without polluting repo root
            new_db = self.dir / "sub" / "custom.sqlite"
            self.assertEqual(cli.main(["init", "--db", str(new_db)]), 0)
            self.assertTrue(new_db.is_file())
        finally:
            os.chdir(old_cwd)
        # Stage C performance indexes exist after migration
        conn = sqlite3.connect(str(self.db_path))
        try:
            idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            for expected in (
                "idx_professors_country",
                "idx_program_deadlines_date",
                "idx_scholarships_archived_prog",
                "idx_applications_prog_sch",
                "idx_disc_candidates_country",
                "idx_disc_candidates_dup_of",
                "idx_disc_candidates_run_id",
            ):
                self.assertIn(expected, idx)
        finally:
            conn.close()

    def test_independent_review_followup_fixes(self) -> None:
        from academiq import backup
        from academiq.discovery import http as dhttp, store as dstore
        from academiq.scoring import digest as sc_digest
        import httpx

        # P1: stale .pre-restore-wal / -shm removed when clean backup replaces safety copy
        safety = self.db_path.with_name(self.db_path.name + ".pre-restore")
        stale_wal = self.db_path.with_name(safety.name + "-wal")
        stale_shm = self.db_path.with_name(safety.name + "-shm")
        stale_wal.write_bytes(b"stale")
        stale_shm.write_bytes(b"stale")
        backup._copy_safety_backup(self.db_path, safety, log=lambda *_: None)
        self.assertFalse(stale_wal.exists())
        self.assertFalse(stale_shm.exists())

        # P2-1: whitespace/comma-only allowed_hosts falls back to clean URL hostname
        conn = dstore.connect(self.db_path)
        try:
            ok, err = dstore.add_custom_source(
                conn, source_id="ws_allow_test", organization="WS Test",
                urls=["https://example.org/jobs"], connector="official_page",
                entity_types="scholarship", allowed_hosts=" , , ", resolve_dns=False,
            )
            self.assertTrue(ok, err)
            row = conn.execute("SELECT allowed_hosts FROM discovery_sources WHERE id='ws_allow_test'").fetchone()
            self.assertEqual(row["allowed_hosts"], "example.org")
        finally:
            conn.close()

        # P2-2: update_dedup_index respects entity_type gating
        conn = dstore.connect(self.db_path)
        try:
            idx = dstore.build_dedup_index(conn)
            cur = conn.execute(
                "INSERT INTO discovery_candidates (source_id, entity_type, name, url, dedup_key, payload_json, review_status) "
                "VALUES ('ror', 'scholarship', 'Grant A', 'https://example.org/g1', 'k-g1', ?, 'pending')",
                ('{"orcid":"0000-0002-1825-0097","doi":"10.1000/xyz"}',),
            )
            dstore.update_dedup_index(conn, idx, int(cur.lastrowid))
            self.assertEqual(idx["cands_by_orcid"], {})
            self.assertEqual(idx["cands_by_doi"], {})
            self.assertIn(("scholarship", "https://example.org/g1"), idx["cands_by_url"])
        finally:
            conn.close()

        # P2-5: non-ASCII digits and invalid duplicate_of rejected cleanly (no 500)
        c = TestClient(appmod.app, headers={"Origin": "http://testserver"})
        self.assertIsNone(appmod._parse_host_hostname("127.0.0.1:²"))
        conn = dstore.connect(self.db_path)
        try:
            cid = conn.execute(
                "INSERT INTO discovery_candidates (source_id, entity_type, name, url, dedup_key, review_status) "
                "VALUES ('ror', 'scholarship', 'Grant B', 'https://example.org/g2', 'k-g2', 'pending')"
            ).lastrowid
            conn.commit()
        finally:
            conn.close()
        r_dup = c.post(
            f"/discovery/candidate/{cid}/action",
            data={"action": "mark_duplicate", "duplicate_of": "²"},
            follow_redirects=False,
        )
        self.assertEqual(r_dup.status_code, 303)
        self.assertIn("error=", r_dup.headers.get("location", ""))

        # P2-7: safe_dblp_get rejects non-443 ports
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))) as hc:
            _, err_port = sc_digest.safe_dblp_get(hc, "https://api.dblp.org:8443/search/publ/api")
            self.assertIn("disallowed DBLP URL", err_port)

        # P3-4: malformed bracketed IPv6 / non-numeric port rejected in host allowlist
        for bad in ("[2001:db8::1]junk", "[::1]:abc", "example.com:abc", "example.com:0", "example.com:65536"):
            with self.assertRaises(dhttp.HttpError):
                dhttp.normalize_host_allowlist(bad)

    def test_final_rc_review_allowlist_orphans_ports_and_demo_reset(self) -> None:
        from datetime import date, timedelta
        from unittest import mock
        from academiq import demo
        from academiq.dashboard import db
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.official_pages import OfficialPageConnector
        from academiq.discovery.connectors.rss_feed import RssFeedConnector
        from academiq.discovery import http as dhttp

        # P2-1 (final RC): whitespace/comma-only allowed_hosts falls back to configured URLs, blocking ctx.query host
        ctx = ConnectorContext(query="https://evil.example/page", limit=5, access_date="2026-12-30")
        for cls in (OfficialPageConnector, RssFeedConnector):
            c_obj = cls("ws_src", {"urls": ["https://allowed.example/list"], "allowed_hosts": " , , "})
            with mock.patch("academiq.discovery.http.http_fetch") as m_fetch:
                with self.assertRaises(Exception):
                    c_obj.fetch(ctx)
                m_fetch.assert_not_called()

        # P2-2 (final RC): orphaned scholarship deadlines remain visible in get_university_detail and get_tier_board
        future = (date.today() + timedelta(days=30)).isoformat()
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO university_programs (id, university, location_country, track, program_name) "
                "VALUES ('up-rc-1', 'Orphan Test Uni', 'Germany', 'phd', 'CS PhD')"
            )
            conn.execute(
                "INSERT INTO scholarships (id, name, university, country, verification_status, eligibility_status, application_status) "
                "VALUES ('SCH-ORPHAN-RC', 'Orphan Fellowship', 'Orphan Test Uni', 'Germany', 'unverified', 'unknown', 'open')"
            )
            conn.execute(
                "INSERT INTO program_deadlines (university_program_id, scholarship_id, deadline_date, deadline_type) "
                "VALUES (NULL, 'SCH-ORPHAN-RC', ?, 'application_deadline')",
                (future,),
            )
            conn.commit()
        finally:
            conn.close()
        db.set_university_tier("Orphan Test Uni", "A")
        detail = db.get_university_detail("Orphan Test Uni")
        self.assertIsNotNone(detail)
        self.assertTrue(any(d.get("scholarship_id") == "SCH-ORPHAN-RC" for d in detail["deadlines"]))
        board = db.get_tier_board(include_hidden=True)
        tier_a = [u for u in board.get("A", []) if u["display_name"] == "Orphan Test Uni"]
        self.assertTrue(tier_a and tier_a[0].get("next_deadline") is not None)
        self.assertEqual(tier_a[0]["next_deadline"]["date"], future)

        # P3-5 (final RC): invalid port range rejected in Host header parser and allowlist parser
        self.assertIsNone(appmod._parse_host_hostname("127.0.0.1:0"))
        self.assertIsNone(appmod._parse_host_hostname("127.0.0.1:65536"))
        with self.assertRaises(dhttp.HttpError):
            dhttp.normalize_host_allowlist("[::1]:0")

        # P3-2 (final RC): demo.reset_db reuses _copy_safety_backup and cleans stale sidecars
        non_demo = self.dir / "nondemo_rc.sqlite"
        conn = sqlite3.connect(str(non_demo))
        try:
            conn.execute("CREATE TABLE keep_me (x INT)")
            conn.execute("INSERT INTO keep_me VALUES (42)")
            conn.commit()
        finally:
            conn.close()
        stale_wal = self.dir / "nondemo_rc.sqlite.pre-reset-wal"
        stale_wal.write_bytes(b"stale")
        demo.reset_db(non_demo, force=True)
        self.assertFalse(non_demo.exists())
        self.assertFalse(stale_wal.exists())
        self.assertTrue((self.dir / "nondemo_rc.sqlite.pre-reset").is_file())


class ResidualFindingsClosureTests(_TempDbCase):
    def test_p1_15_path_seg_encoding_and_redirect_safety(self) -> None:
        from urllib.parse import quote
        c = TestClient(appmod.app, headers={"Origin": "http://testserver"})
        # Filter encodes reserved chars and Unicode, preserves empty -> ""
        for raw, expected in (
            ("", ""),
            (0, "0"),
            ("a b", "a%20b"),
            ("café", "caf%C3%A9"),
            ("a%b", "a%25b"),
            ("a?b", "a%3Fb"),
            ("a#b", "a%23b"),
            ("a/b", "a%2Fb"),
        ):
            self.assertEqual(appmod._path_seg(raw), expected)

        # End-to-end route round-trip for spaces, Unicode, %, ?, #
        conn = sqlite3.connect(str(self.db_path))
        try:
            for pid, name in (
                ("prof space%1?q#h", "Prof Reserved"),
                ("prof-café-東京", "Prof Unicode"),
            ):
                conn.execute(
                    "INSERT INTO professors (id, professor, university, location_country, status) "
                    "VALUES (?, ?, 'Enc Uni', 'United States', 'not_contacted')",
                    (pid, name),
                )
            conn.commit()
        finally:
            conn.close()

        for pid, expected_name in (
            ("prof space%1?q#h", "Prof Reserved"),
            ("prof-café-東京", "Prof Unicode"),
        ):
            enc = quote(pid, safe="")
            r = c.get(f"/professor/{enc}")
            self.assertEqual(r.status_code, 200, (pid, enc, r.status_code))
            self.assertIn(expected_name, r.text)
            # Templates must emit encoded hrefs (not raw unencoded spaces/hashes/questions)
            lst = c.get("/professors")
            self.assertIn(f'/professor/{enc}"', lst.text)
            sr = c.get(f"/search?q={quote(expected_name, safe='')}")
            self.assertIn(f'/professor/{enc}"', sr.text)

        # Starlette decodes %2F prior to matching, so single-segment routes return 404 (not supported)
        r_slash = c.get(f"/professor/{quote('a/b', safe='')}", headers={"Accept": "application/json"})
        self.assertEqual(r_slash.status_code, 404)

        # _error_redirect encodes query-parameter delimiters safely
        redir = appmod._error_redirect("/scholarships/SCH-1#funding", "bad&val=1#x")
        self.assertEqual(redir.headers["location"], "/scholarships/SCH-1?error=bad%26val%3D1%23x#funding")
        # _application_tbody.html encodes pr.id, a.id, and e.id on remove/action forms
        from pathlib import Path
        app_tpl = (Path(__file__).resolve().parents[1] / "academiq" / "dashboard" / "templates" / "_application_tbody.html").read_text(encoding="utf-8")
        self.assertIn("/applications/{{ a.id|path_seg }}/professors/{{ pr.id|path_seg }}/remove", app_tpl)
        self.assertIn("/applications/{{ a.id|path_seg }}/events/{{ e.id|path_seg }}/delete", app_tpl)

    def test_http_500_security_headers_and_generic_body(self) -> None:
        from starlette.routing import Route

        def boom(request):
            raise RuntimeError("SECRET_INTERNAL_TRACE_MARKER")

        route = Route("/__test_boom__", boom, methods=["GET"])
        appmod.app.router.routes.append(route)
        try:
            c = TestClient(appmod.app, raise_server_exceptions=False)
            r = c.get("/__test_boom__", headers={"Accept": "text/html"})
            self.assertEqual(r.status_code, 500)
            self.assertNotIn("SECRET_INTERNAL_TRACE_MARKER", r.text)
            self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(r.headers.get("x-frame-options"), "DENY")
            self.assertEqual(r.headers.get("referrer-policy"), "same-origin")
            self.assertIn("default-src 'self'", r.headers.get("content-security-policy", ""))
            r_json = c.get("/__test_boom__", headers={"Accept": "application/json"})
            self.assertEqual(r_json.status_code, 500)
            self.assertEqual(r_json.json(), {"detail": "Internal Server Error"})
            self.assertEqual(r_json.headers.get("x-frame-options"), "DENY")
            # Fallback HTML 500 still emits headers even if template rendering raises (e.g. broken DB)
            from unittest import mock
            with mock.patch.object(appmod.templates, "TemplateResponse", side_effect=RuntimeError("DB_DOWN_INTERNAL")):
                r_fb = c.get("/__test_boom__", headers={"Accept": "text/html"})
            self.assertEqual(r_fb.status_code, 500)
            self.assertNotIn("DB_DOWN_INTERNAL", r_fb.text)
            self.assertEqual(r_fb.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(r_fb.headers.get("x-frame-options"), "DENY")
            self.assertIn("default-src 'self'", r_fb.headers.get("content-security-policy", ""))
        finally:
            appmod.app.router.routes.remove(route)

    def test_concurrent_duplicate_deadlines_prevented_inside_immediate_txn(self) -> None:
        import concurrent.futures
        from academiq.dashboard import scholarships_db as sdb

        sid = sdb.create_scholarship({"name": "Conc Sch", "university": "Conc Uni", "country": "DE"})
        payload = {"deadline_type": "Scholarship application", "deadline_date": "2027-06-01"}

        def attempt(_):
            try:
                return ("ok", sdb.add_deadline(sid, payload))
            except sdb.ValidationError as exc:
                return ("dup", str(exc))

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        statuses = sorted(r[0] for r in results)
        self.assertEqual(statuses, ["dup", "ok"], results)
        conn = sqlite3.connect(str(self.db_path))
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id=?", (sid,)
            ).fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

    def test_delete_custom_source_subquery_and_cross_source_duplicate_cleanup(self) -> None:
        from academiq.discovery import store as dstore

        conn = dstore.connect(self.db_path)
        try:
            ok, err = dstore.add_custom_source(
                conn, source_id="cust_del_src", organization="Del Org",
                urls=["https://del.example.org/list"], connector="official_page",
                entity_types="scholarship", resolve_dns=False,
            )
            self.assertTrue(ok, err)
            run_del = dstore.start_run(conn, "cust_del_src", "official_page", "q", "manual", "both")
            cid_del = conn.execute(
                "INSERT INTO discovery_candidates (source_id, run_id, entity_type, name, url, dedup_key, review_status) "
                "VALUES ('cust_del_src', ?, 'scholarship', 'Del Cand', 'https://del.example.org/1', 'd-1', 'pending')",
                (run_del,),
            ).lastrowid
            conn.execute(
                "INSERT INTO discovery_claims (candidate_id, field_name, claim_text, source_url) "
                "VALUES (?, 'funding', 'Stipend', 'https://del.example.org/1')",
                (cid_del,),
            )
            conn.execute(
                "INSERT INTO discovery_review_history (candidate_id, action, reviewer, at) "
                "VALUES (?, 'edit', 'test', '2026-12-30T00:00:00Z')",
                (cid_del,),
            )
            conn.execute(
                "INSERT INTO discovery_source_documents (source_id, url, fetched_at) "
                "VALUES ('cust_del_src', 'https://del.example.org/1', '2026-12-30T00:00:00Z')"
            )
            run_keep = dstore.start_run(conn, "ror", "ror_api", "q", "manual", "both")
            cid_keep = conn.execute(
                "INSERT INTO discovery_candidates (source_id, run_id, entity_type, name, url, dedup_key, duplicate_of, review_status) "
                "VALUES ('ror', ?, 'scholarship', 'Keep Cand', 'https://keep.example.org/1', 'k-1', ?, 'pending')",
                (run_keep, cid_del),
            ).lastrowid
            conn.commit()

            ok_rm, msg_rm = dstore.delete_custom_source(conn, "cust_del_src")
            self.assertTrue(ok_rm, msg_rm)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_candidates WHERE source_id='cust_del_src'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_claims WHERE candidate_id=?", (cid_del,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_review_history WHERE candidate_id=?", (cid_del,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_source_documents WHERE source_id='cust_del_src'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_runs WHERE source_id='cust_del_src'").fetchone()[0], 0)
            kept = conn.execute("SELECT duplicate_of FROM discovery_candidates WHERE id=?", (cid_keep,)).fetchone()
            self.assertIsNotNone(kept)
            self.assertIsNone(kept["duplicate_of"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_runs WHERE id=?", (run_keep,)).fetchone()[0], 1)
        finally:
            conn.close()

    def test_export_all_rolls_back_existing_dir_on_midway_failure(self) -> None:
        from pathlib import Path
        from unittest import mock
        from academiq import scholarships_export as sexp
        from academiq.dashboard import scholarships_db as sdb

        sdb.create_scholarship({"name": "Old Export Sch", "university": "U1", "country": "DE"})
        out = self.dir / "export_atomic"
        sexp.export_all(self.db_path, out)
        old_json = (out / "funding_database.json").read_text(encoding="utf-8")
        sentinel = out / "keep_unrelated.txt"
        sentinel.write_text("do not delete", encoding="utf-8")

        sdb.create_scholarship({"name": "New Export Sch", "university": "U2", "country": "FR"})
        real_replace = Path.replace
        calls = {"dst_count": 0}

        def flaky_replace(self_p: Path, target: Path):
            if target.parent == out and self_p.parent != out:
                calls["dst_count"] += 1
                if calls["dst_count"] == 3:
                    raise OSError("simulated disk failure mid-export")
            return real_replace(self_p, target)

        with mock.patch.object(Path, "replace", flaky_replace):
            with self.assertRaises(OSError):
                sexp.export_all(self.db_path, out)

        # Original export files and unrelated file are completely preserved
        self.assertEqual((out / "funding_database.json").read_text(encoding="utf-8"), old_json)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not delete")

    def test_gmail_token_only_deps_do_not_require_oauthlib(self) -> None:
        import sys
        import types
        from unittest import mock
        from academiq.gmail import client as gclient

        fake_google = types.ModuleType("google")
        fake_oauth2 = types.ModuleType("google.oauth2")
        fake_creds = types.ModuleType("google.oauth2.credentials")
        fake_creds.Credentials = object
        fake_auth = types.ModuleType("google.auth")
        fake_transport = types.ModuleType("google.auth.transport")
        fake_req = types.ModuleType("google.auth.transport.requests")
        fake_req.Request = object
        fake_api = types.ModuleType("googleapiclient")
        fake_disc = types.ModuleType("googleapiclient.discovery")
        fake_disc.build = lambda *a, **kw: None

        mods = {
            "google": fake_google,
            "google.oauth2": fake_oauth2,
            "google.oauth2.credentials": fake_creds,
            "google.auth": fake_auth,
            "google.auth.transport": fake_transport,
            "google.auth.transport.requests": fake_req,
            "googleapiclient": fake_api,
            "googleapiclient.discovery": fake_disc,
            "google_auth_oauthlib": None,
            "google_auth_oauthlib.flow": None,
        }
        with mock.patch.dict(sys.modules, mods):
            # Token-only Gmail operations succeed without google_auth_oauthlib
            gclient._require_google_libs()
            # Interactive OAuth setup still requires google_auth_oauthlib and raises GmailUnavailable
            with self.assertRaises(gclient.GmailUnavailable):
                gclient._require_oauth_libs()
            with self.assertRaises(gclient.GmailUnavailable):
                gclient.run_oauth_flow(self.dir / "client_secret.json")
