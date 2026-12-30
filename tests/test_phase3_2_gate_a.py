"""Phase 3.2 Gate A TDD regression suite covering Tasks A through I.

All tests run strictly against isolated disposable temporary SQLite databases
and synthetic fixtures; no production database or external account is touched.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from academiq import backup, cli, migrations, schema
from academiq import scholarships_import as simp
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import db
from academiq.discovery import normalize as N, service as dservice, store as dstore


def _fresh_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _load_preflight():
    spec = importlib.util.spec_from_file_location(
        "db_preflight_p32",
        Path(__file__).resolve().parents[1] / "scripts" / "db_preflight.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_deliv_rec(**ov):
    r = {
        "id": "V01",
        "country": "Finland",
        "university": "Test Uni",
        "scholarship": "Test Award",
        "surl": "https://example.org/sch",
        "evidence": "Official page.",
        "access": "2026-12-26",
    }
    r.update(ov)
    return r


class TaskAFundingClassifierTests(unittest.TestCase):
    def test_glorno_funding_level_matrix(self):
        cases = [
            ("Full tuition waiver and EUR 1200/month stipend", "full"),
            ("Full tuition waiver", "tuition_only"),
            ("Tuition waiver only — plus EUR 500/month stipend", "partial"),
            ("Partial tuition waiver and EUR 500/month stipend", "partial"),
            ("Tuition waiver only", "tuition_only"),
            ("EUR 900/month living stipend", "partial"),
            ("Full scholarship covering tuition and living expenses", "full"),
            ("Full scholarship (tuition only; living expenses excluded)", "tuition_only"),
            ("No tuition waiver, no stipend", "unknown"),
            ("No full tuition waiver, no stipend", "unknown"),
            ("Conditional award — funding not guaranteed", "unknown"),
            ("Funding details to be announced", "unknown"),
            ("Full scholarship; living costs not covered", "tuition_only"),
            ("All admitted students pay tuition", "unknown"),
            ("Stipend is not provided; full tuition waiver", "tuition_only"),
            ("No full scholarship", "unknown"),
            ("Not a full scholarship", "unknown"),
            ("Full scholarship excludes living expenses", "tuition_only"),
            ("Full scholarship — conditional", "unknown"),
            ("Full scholarship (not guaranteed)", "unknown"),
            ("Full tuition waiver and EUR 1200/month stipend (not guaranteed)", "unknown"),
            ("Full tuition waiver (value EUR 15,000)", "tuition_only"),
            ("Full tuition waiver; students pay EUR 12,000 living costs", "tuition_only"),
            ("Full tuition waiver; EUR 0/month stipend", "tuition_only"),
            ("No stipend or tuition waiver", "unknown"),
            ("No tuition fee waiver, no stipend", "unknown"),
            ("Not a full tuition waiver", "unknown"),
            ("No waiver, no stipend", "unknown"),
            ("Tuition waiver: none; stipend: none", "unknown"),
            ("100% tuition waiver and EUR 1200/month stipend", "full"),
            ("Tuition waiver; open only to non-EU; EUR 8000/year stipend", "partial"),
            ("Fully funded", "unknown"),
            (None, "unknown"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(simp._funding_level_from_glorno(text), expected)


class TaskBApplicationErrorsTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_app_", ignore_cleanup_errors=True)
        self.db_path = Path(self._td.name) / "app.sqlite"
        self._old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        _fresh_db(self.db_path).close()
        self.client = TestClient(dashboard_app.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_env
        self._td.cleanup()

    def test_create_and_update_error_messages_and_urls(self):
        # Invalid URL on create must NOT say "Invalid status"
        for bad_url in (
            "javascript:alert(1)",
            "data:text/html,x",
            "https://[bad",
            "https:///no-host",
            "https://example.org\\evil",
            "https://example.org/\x00bad",
        ):
            with self.subTest(create_bad_url=bad_url):
                r = self.client.post("/applications/create", data={"name": "App", "url": bad_url, "status": "not_applied"})
                self.assertEqual(r.status_code, 400)
                self.assertIn("url", r.json()["detail"].lower())
                self.assertNotIn("status", r.json()["detail"].lower())

        # Invalid status on create still reports invalid status
        r_st = self.client.post("/applications/create", data={"name": "App", "url": "https://example.org", "status": "bogus"})
        self.assertEqual(r_st.status_code, 400)
        self.assertIn("status", r_st.json()["detail"].lower())

        # Valid create
        r_ok = self.client.post(
            "/applications/create",
            data={"name": "Valid App", "url": "https://example.org/apply", "status": "not_applied"},
            follow_redirects=False,
        )
        self.assertEqual(r_ok.status_code, 303)
        aid = db.get_applications()[0]["id"]

        # Invalid URL on update must return 400 (NOT 500)
        r_upd_bad = self.client.post(
            f"/applications/{aid}/update",
            data={"name": "Valid App", "url": "javascript:alert(1)"},
        )
        self.assertEqual(r_upd_bad.status_code, 400)
        self.assertIn("url", r_upd_bad.json()["detail"].lower())

        # Nonexistent update returns 404
        r_404 = self.client.post("/applications/no-such-id/update", data={"name": "X", "url": ""})
        self.assertEqual(r_404.status_code, 404)

        # Valid update persists empty URL
        r_upd_ok = self.client.post(
            f"/applications/{aid}/update",
            data={"name": "Updated App", "url": ""},
            follow_redirects=False,
        )
        self.assertEqual(r_upd_ok.status_code, 303)
        self.assertEqual(db.get_applications()[0]["name"], "Updated App")


class TaskCDeliverablesHardeningTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_deliv_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "deliv.sqlite"
        _fresh_db(self.db_path).close()

    def tearDown(self):
        self._td.cleanup()

    def _write_py(self, src: Path):
        src.mkdir(parents=True, exist_ok=True)
        (src / "build_deliverables.py").write_text("ACCESS='2026-12-26'\nVERIFIED=[]\nCONDITIONAL=[]\nEXCLUDED=[]\n", encoding="utf-8")

    def test_directory_named_deliverables_json_fails_closed_no_python_fallback(self):
        src = self.td / "src_dir"
        self._write_py(src)
        (src / "deliverables.json").mkdir()
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py:
            with self.assertRaises(ValueError):
                simp.run_import(self.db_path, src, self.td / "rep1")
            m_py.assert_not_called()

    def test_broken_symlink_fails_closed_if_symlinks_supported(self):
        src = self.td / "src_sym"
        self._write_py(src)
        link = src / "deliverables.json"
        try:
            link.symlink_to(self.td / "does_not_exist.json")
        except (OSError, NotImplementedError):
            self.skipTest("OS/user policy disallows creating symlinks")
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py:
            with self.assertRaises(ValueError):
                simp.run_import(self.db_path, src, self.td / "rep_sym")
            m_py.assert_not_called()

    def test_mocked_broken_and_escaping_symlinks_fail_closed(self):
        src = self.td / "src_msym"
        self._write_py(src)
        jpath = src / "deliverables.json"
        orig_is_symlink = Path.is_symlink
        orig_exists = Path.exists
        orig_resolve = Path.resolve

        # Broken symlink simulation (is_symlink=True, exists=False)
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py, \
             mock.patch.object(Path, "is_symlink", lambda p: True if p == jpath else orig_is_symlink(p)), \
             mock.patch.object(Path, "exists", lambda p: False if p == jpath else orig_exists(p)):
            with self.assertRaises(ValueError):
                simp.run_import(self.db_path, src, self.td / "rep_mbrok")
            m_py.assert_not_called()

        # Escaping symlink simulation (resolves outside source_dir)
        outside = (self.td / "outside_target.json").resolve()
        outside.write_text('{"schema_version":1,"access":"2026-12-26","verified":[],"conditional":[],"excluded":[]}', encoding="utf-8")
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py, \
             mock.patch.object(Path, "is_symlink", lambda p: True if p == jpath else orig_is_symlink(p)), \
             mock.patch.object(Path, "exists", lambda p: True if p == jpath else orig_exists(p)), \
             mock.patch.object(Path, "resolve", lambda p, strict=False: outside if p == jpath else orig_resolve(p, strict=strict)):
            with self.assertRaises(ValueError):
                simp.run_import(self.db_path, src, self.td / "rep_mesc")
            m_py.assert_not_called()

    def test_oversized_deep_nested_bad_encoding_and_strict_urls(self):
        src = self.td / "src_edge"
        src.mkdir(parents=True, exist_ok=True)
        # Deeply nested JSON -> ValueError (NOT RecursionError)
        deep = "[" * 3000 + "]" * 3000
        (src / "deliverables.json").write_text(deep, encoding="utf-8")
        with self.assertRaises(ValueError):
            simp._load_deliverables_json(src / "deliverables.json")

        # Invalid UTF-8 bytes -> ValueError
        (src / "deliverables.json").write_bytes(b"\xff\xfe\x00\x01")
        with self.assertRaises(ValueError):
            simp._load_deliverables_json(src / "deliverables.json")

        # Lone UTF-16 surrogate -> ValueError
        (src / "deliverables.json").write_text('{"schema_version":1,"access":"2026-12-26","verified":[],"conditional":[],"excluded":[],"note":"\\ud800"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            simp._load_deliverables_json(src / "deliverables.json")

        # Oversized file -> ValueError
        with mock.patch.object(simp, "MAX_DELIVERABLES_JSON_BYTES", 64):
            (src / "deliverables.json").write_text('{"schema_version":1,"verified":[],"conditional":[],"excluded":[],"access":"' + "a" * 100 + '"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                simp._load_deliverables_json(src / "deliverables.json")

        # Strict URL checks aligned with safe_href(allow_relative=False)
        for bad_url in (
            "https://example.org\\evil",
            "https://example.org/\x00a",
            "https://[bad",
            "https:///nohost",
            "//evil.example/x",
            "javascript:alert(1)",
        ):
            with self.subTest(bad_url=bad_url):
                payload = {"schema_version": 1, "access": "2026-12-26", "verified": [_sample_deliv_rec(surl=bad_url)], "conditional": [], "excluded": []}
                (src / "deliverables.json").write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    simp._load_deliverables_json(src / "deliverables.json")

    def test_symlink_escaping_source_dir_rejected_and_relative_provenance(self):
        src = self.td / "src_prov"
        src.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "access": "2026-12-26", "verified": [_sample_deliv_rec()], "conditional": [], "excluded": []}
        (src / "deliverables.json").write_text(json.dumps(payload), encoding="utf-8")
        simp.run_import(self.db_path, src, self.td / "rep_prov")
        conn = sqlite3.connect(str(self.db_path))
        sf = conn.execute("SELECT source_file FROM scholarships WHERE id='V01'").fetchone()[0]
        conn.close()
        self.assertEqual(sf, "deliverables.json")
        self.assertNotIn(str(self.td), sf)

        # Escaping symlink check
        outside = self.td / "outside.json"
        outside.write_text(json.dumps(payload), encoding="utf-8")
        src2 = self.td / "src_esc"
        src2.mkdir()
        try:
            (src2 / "deliverables.json").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("OS/user policy disallows creating symlinks")
        with self.assertRaises(ValueError):
            simp.run_import(self.db_path, src2, self.td / "rep_esc")


class TaskDDedupParityTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_dedup_", ignore_cleanup_errors=True)
        self.db_path = Path(self._td.name) / "dedup.sqlite"
        self.conn = _fresh_db(self.db_path)
        dstore.seed_sources(self.conn)
        self.conn.execute(
            "INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, university, url, payload_json, dedup_key, review_status, degree_track) "
            "VALUES ('openalex_authors','professor','A1','Ada Lovelace','MIT','https://mit.edu/ada',?, 'dk-oa', 'pending', 'unknown')",
            (json.dumps({"openalex_id": "https://openalex.org/a1234567890"}),),
        )
        self.conn.execute(
            "INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, university, url, payload_json, dedup_key, review_status, degree_track) "
            "VALUES ('orcid','professor','0000-0001-0000-0001','Grace Hopper','Yale','https://orcid.org/0000-0001-0000-0001',?, 'dk-or', 'pending', 'unknown')",
            (json.dumps({"orcid": "0000-0001-0000-0001"}),),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self._td.cleanup()

    def test_indexed_matches_uncached_for_url_and_raw_openalex_ids_and_conflicts(self):
        idx = dstore.build_dedup_index(self.conn)
        cases = [
            {"entity_type": "professor", "name": "A. Lovelace", "university": "MIT", "payload": {"openalex_id": "A1234567890"}},
            {"entity_type": "professor", "name": "A. Lovelace", "university": "MIT", "payload": {"openalex_id": "  https://openalex.org/a1234567890/  "}},
            {"entity_type": "professor", "name": "Grace Hopper", "university": "Yale", "payload": {"orcid": "0000-0009-0000-0009"}},
            {"entity_type": "professor", "name": "Nobody", "university": "Nowhere", "payload": {"openalex_id": "   "}},
        ]
        for cand in cases:
            with self.subTest(cand=cand):
                self.assertEqual(
                    dstore.resolve_duplicate(self.conn, cand, "semantic_scholar", dedup_index=idx),
                    dstore.resolve_duplicate(self.conn, cand, "semantic_scholar"),
                )
        # Explicit expected outcome: raw and URL-form OpenAlex match the OpenAlex candidate; conflicting ORCID stays new.
        r_oa = dstore.resolve_duplicate(self.conn, cases[0], "semantic_scholar", dedup_index=idx)
        self.assertEqual(r_oa["match_confidence"], "possible")
        self.assertEqual(r_oa["matched_entity_type"], "candidate")
        self.assertIsNotNone(r_oa["duplicate_of"])
        r_conf = dstore.resolve_duplicate(self.conn, cases[2], "semantic_scholar", dedup_index=idx)
        self.assertEqual(r_conf["match_confidence"], "new")

    def test_precedence_order_dedup_key_orcid_id_and_url_form_university_notes(self):
        # Row 1 matches URL only; Row 2 matches ORCID -> BOTH indexed and uncached must pick Row 2!
        self.conn.execute(
            "INSERT INTO discovery_candidates (id, source_id, entity_type, external_id, name, university, url, payload_json, dedup_key, review_status, degree_track) "
            "VALUES (100,'s1','professor','e1','Alan','Uni','https://uni.edu/alan',?,'dk-ord1','pending','unknown'),"
            "       (101,'s2','professor','e2','Alan T','Uni','https://uni.edu/other',?,'dk-ord2','pending','unknown')",
            (json.dumps({}), json.dumps({"orcid_id": "0000-0002-0000-0002"})),
        )
        # dedup_key collision with conflicting ORCID under orcid_id must NOT merge
        self.conn.execute(
            "INSERT INTO university_programs (id, university, track, notes) VALUES ('u-ror','ETH Zurich','phd',?)",
            (json.dumps({"ror_id": " https://ror.org/05a28rw58/ ", "openalex_id": "https://openalex.org/i35440088"}),),
        )
        self.conn.commit()
        idx = dstore.build_dedup_index(self.conn)
        probe = {"entity_type": "professor", "name": "Alan Turing", "university": "Uni", "url": "https://uni.edu/alan", "payload": {"orcid": "0000-0002-0000-0002"}}
        ri = dstore.resolve_duplicate(self.conn, probe, "s3", dedup_index=idx)
        ru = dstore.resolve_duplicate(self.conn, probe, "s3")
        self.assertEqual(ri, ru)
        self.assertEqual(ri["duplicate_of"], 101)

        # URL-form university notes match bare ROR and OpenAlex IDs
        u_ror = dstore.resolve_duplicate(self.conn, {"entity_type": "university", "name": "Other Name", "payload": {"ror_id": "05A28RW58"}}, "ror", dedup_index=idx)
        self.assertEqual((u_ror["match_confidence"], u_ror["matched_entity_id"]), ("confident", "ETH Zurich"))
        u_oa = dstore.resolve_duplicate(self.conn, {"entity_type": "university", "name": "Other Name", "payload": {"openalex_id": "I35440088"}}, "openalex_institutions", dedup_index=idx)
        self.assertEqual((u_oa["match_confidence"], u_oa["matched_entity_id"]), ("confident", "ETH Zurich"))

        # dedup_key collision with orcid_id conflict stays new
        dk = dstore.hashlib.sha1(f"professor|{N.norm_name('Alan T')}|{N.norm_name('Uni')}".encode()).hexdigest()
        self.conn.execute("UPDATE discovery_candidates SET dedup_key=? WHERE id=101", (dk,))
        self.conn.commit()
        idx2 = dstore.build_dedup_index(self.conn)
        conflict_probe = {"entity_type": "professor", "name": "Alan T", "university": "Uni", "payload": {"orcid": "0000-0009-9999-9999"}}
        self.assertEqual(dstore.resolve_duplicate(self.conn, conflict_probe, "s3", dedup_index=idx2)["match_confidence"], "new")
        self.assertEqual(dstore.resolve_duplicate(self.conn, conflict_probe, "s3")["match_confidence"], "new")


class TaskERebuildAndExtensionPreservationTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_reb_", ignore_cleanup_errors=True)
        self.db_path = Path(self._td.name) / "reb.sqlite"

    def tearDown(self):
        self._td.cleanup()

    def test_rebuild_guards_fk_on_and_preserves_mixed_case_triggers_and_extension(self):
        conn = _fresh_db(self.db_path)
        conn.execute("INSERT INTO university_programs (id, university, track) VALUES ('up1','MIT','phd')")
        conn.execute("INSERT INTO scholarships (id, name, university_program_id) VALUES ('SCH-1','S1','up1')")
        conn.execute("INSERT INTO scholarship_funding (scholarship_id, component_type, source_field) VALUES ('SCH-1','stipend','m')")
        conn.commit()
        # Direct rebuild with PRAGMA foreign_keys=ON MUST abort instead of cascading child rows
        conn.execute("PRAGMA foreign_keys=ON")
        with self.assertRaises(migrations.MigrationError) as cm:
            migrations._rebuild_table(conn, "scholarships")
        self.assertIn("foreign_keys", str(cm.exception).lower())
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarship_funding").fetchone()[0], 1)

        # Now disable FKs and test mixed-case tbl_name + synthetic change_log trigger preservation
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("CREATE TABLE change_log (id INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT, entity_id TEXT, operation TEXT)")
        conn.execute(
            'CREATE TRIGGER trg_cl_scholarships_ai AFTER INSERT ON "SCHOLARSHIPS" '
            "BEGIN INSERT INTO change_log(entity_type, entity_id, operation) VALUES ('scholarship', NEW.id, 'insert'); END"
        )
        conn.commit()
        migrations._rebuild_table(conn, "scholarships")
        conn.commit()
        trg = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name='trg_cl_scholarships_ai'").fetchone()
        self.assertIsNotNone(trg)
        conn.execute("INSERT INTO scholarships (id, name) VALUES ('SCH-2','S2')")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM change_log WHERE entity_id='SCH-2'").fetchone()[0], 1)
        conn.close()

    def test_rebuild_rejects_default_expression_generated_col_view_dep_and_quoted_dropped_trigger(self):
        conn = _fresh_db(self.db_path)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE program_deadlines")
        conn.execute("""
            CREATE TABLE program_deadlines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                university_program_id TEXT NOT NULL,
                deadline_type TEXT,
                deadline_date TEXT,
                legacy_col TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("INSERT INTO program_deadlines (id, university_program_id, deadline_type) VALUES (1,'up1','application')")
        conn.commit()
        with self.assertRaises(migrations.MigrationError):
            migrations._rebuild_table(conn, "program_deadlines")

        # Cross-table view dependency must fail safely with MigrationError
        conn2_path = Path(self._td.name) / "reb_view.sqlite"
        c2 = _fresh_db(conn2_path)
        c2.execute("PRAGMA foreign_keys=OFF")
        c2.execute("CREATE VIEW v_deadlines AS SELECT id, deadline_date FROM program_deadlines")
        c2.commit()
        with self.assertRaises(migrations.MigrationError) as cm_v:
            migrations._rebuild_table(c2, "program_deadlines")
        self.assertIn("view", str(cm_v.exception).lower())
        c2.close()

        # Quoted NEW."legacy_col" referencing dropped column must fail
        conn.execute(
            'CREATE TRIGGER trg_quoted_drop BEFORE UPDATE ON program_deadlines '
            'WHEN NEW."legacy_col" IS NOT NULL BEGIN SELECT RAISE(ABORT, \'x\'); END'
        )
        conn.commit()
        with self.assertRaises(migrations.MigrationError):
            migrations._rebuild_table(conn, "program_deadlines", drop_columns={"legacy_col"})

        # Uppercase NEW.DEADLINE_TYPE referencing kept column deadline_type must SUCCEED
        c3_path = Path(self._td.name) / "reb_case.sqlite"
        c3 = _fresh_db(c3_path)
        c3.execute("PRAGMA foreign_keys=OFF")
        c3.execute(
            "CREATE TRIGGER trg_upper BEFORE INSERT ON program_deadlines "
            "WHEN NEW.DEADLINE_TYPE = 'bad' BEGIN SELECT RAISE(ABORT, 'x'); END"
        )
        c3.commit()
        migrations._rebuild_table(c3, "program_deadlines")
        self.assertIsNotNone(c3.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_upper'").fetchone())
        c3.close()
        conn.close()

    def test_rebuild_lexer_handles_comment_like_literals_and_hidden_col_collision(self):
        # '--' inside single quotes must NOT hide NEW.old_extra in trigger validation
        p_lex = Path(self._td.name) / "reb_lex.sqlite"
        c = _fresh_db(p_lex)
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("ALTER TABLE config ADD COLUMN old_extra TEXT")
        c.execute(
            "CREATE TRIGGER trg_bypass BEFORE UPDATE ON config "
            "WHEN NEW.value = '--' AND NEW.old_extra = 'x' BEGIN SELECT 1; END"
        )
        c.commit()
        with self.assertRaises(migrations.MigrationError):
            migrations._rebuild_table(c, "config", drop_columns={"old_extra"})
        c.close()

        # Quoted schema prefix on UPDATE OF dropped column must fail
        p_qs = Path(self._td.name) / "reb_qs.sqlite"
        cq = _fresh_db(p_qs)
        cq.execute("PRAGMA foreign_keys=OFF")
        cq.execute("ALTER TABLE config ADD COLUMN old_col TEXT")
        cq.execute('CREATE TRIGGER trg_qs AFTER UPDATE OF old_col ON "main".config BEGIN SELECT 1; END')
        cq.commit()
        with self.assertRaises(migrations.MigrationError):
            migrations._rebuild_table(cq, "config", drop_columns={"old_col"})
        cq.close()

        # Generated/hidden column colliding with target column name must abort instead of NULLing data
        p_gen = Path(self._td.name) / "reb_gen.sqlite"
        cg = _fresh_db(p_gen)
        cg.execute("PRAGMA foreign_keys=OFF")
        cg.execute("DROP TABLE config")
        cg.execute("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT GENERATED ALWAYS AS (key || '!') VIRTUAL)")
        cg.execute("INSERT INTO config (key) VALUES ('k1')")
        cg.commit()
        with self.assertRaises(migrations.MigrationError) as cm_g:
            migrations._rebuild_table(cg, "config")
        self.assertIn("generated/hidden", str(cm_g.exception).lower())
        cg.close()

    def test_rebuild_removes_stale_sqlite_sequence_when_target_lacks_autoincrement(self):
        conn = _fresh_db(self.db_path)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("CREATE TABLE config_tmp (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, value TEXT)")
        conn.execute("DROP TABLE config")
        conn.execute("ALTER TABLE config_tmp RENAME TO config")
        conn.execute("INSERT INTO config (key, value) VALUES ('k','v')")
        conn.commit()
        self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_sequence WHERE name='config'").fetchone())
        migrations._rebuild_table(conn, "config", drop_columns={"id"})
        self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_sequence WHERE name='config'").fetchone())
        conn.close()


class TaskFBackupAndMigrationEntryTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_bk_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "bk.sqlite"
        _fresh_db(self.db_path).close()

    def tearDown(self):
        self._td.cleanup()

    def test_backup_before_migrate_uses_encryption_when_passphrase_set(self):
        with mock.patch.dict(os.environ, {"ACADEMIQ_BACKUP_PASSPHRASE": "test-passphrase-xyz"}), \
             mock.patch("academiq.backup.backup", return_value=self.td / "b.sqlite.gz.gpg") as m_bk:
            cli._backup_before_migrate(self.db_path, quiet=True)
            self.assertTrue(m_bk.call_args.kwargs.get("encrypt"))

    def test_ensure_migrated_skips_backup_when_no_pending_and_discovery_status_readonly(self):
        # Already migrated DB -> no backup created when running ensure_migrated
        with mock.patch("academiq.backup.backup") as m_bk:
            applied = cli._ensure_migrated(self.db_path)
            self.assertEqual(applied, [])
            m_bk.assert_not_called()

        # Legacy unmigrated DB -> backup created when pending migrations exist
        leg = self.td / "leg.sqlite"
        c = sqlite3.connect(str(leg))
        schema.create_all(c)
        c.execute("INSERT INTO professors (id, professor, status) VALUES ('p1','Ada','new')")
        c.commit()
        c.close()
        with mock.patch("academiq.cli._backup_before_migrate") as m_pre:
            applied = cli._ensure_migrated(leg)
            self.assertTrue(applied)
            m_pre.assert_called_once()

    def test_cmd_serve_migrates_before_opening_browser_and_discovery_status_skips_migrate(self):
        import argparse

        order: list[str] = []
        args = argparse.Namespace(db=str(self.db_path), port=8765, host="127.0.0.1", no_open=False)
        with mock.patch.dict(os.environ, {"ACADEMIQ_DB_PATH": str(self.db_path)}), \
             mock.patch("academiq.cli.paths.find_db", return_value=self.db_path), \
             mock.patch("academiq.cli._ensure_migrated", side_effect=lambda *a, **k: order.append("migrate") or []), \
             mock.patch("academiq.cli.webbrowser.open", side_effect=lambda *a, **k: order.append("browser")), \
             mock.patch("uvicorn.run", side_effect=lambda *a, **k: order.append("serve")):
            cli.cmd_serve(args)
        self.assertEqual(order, ["migrate", "browser", "serve"])

        # discovery status on an already-migrated DB must NOT call _ensure_migrated
        with mock.patch.dict(os.environ, {"ACADEMIQ_DB_PATH": str(self.db_path)}), \
             mock.patch("academiq.cli._ensure_migrated") as m_mig:
            got_path = cli._discovery_db(argparse.Namespace(db=str(self.db_path)), read_only=True)
            self.assertEqual(got_path, self.db_path)
            m_mig.assert_not_called()

    def test_restore_cleans_pre_restore_tmp_on_backup_failure(self):
        bk = backup.backup(self.db_path, dest_dir=self.td / "bks", log=lambda *_: None)
        orig_connect = sqlite3.connect

        class FailingBackupConn(sqlite3.Connection):
            def backup(self, target, **kw):
                raise sqlite3.OperationalError("simulated backup fail")

        def fake_connect(database, *args, **kwargs):
            if str(database) == str(self.db_path):
                kwargs["factory"] = FailingBackupConn
            return orig_connect(database, *args, **kwargs)

        with mock.patch("academiq.backup.sqlite3.connect", side_effect=fake_connect):
            with self.assertRaises(sqlite3.OperationalError):
                backup.restore(bk, self.db_path, log=lambda *_: None)
        self.assertFalse(self.db_path.with_name(f".{self.db_path.name}.pre-restore.tmp").exists())


class TaskGPreflightHardeningTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_pf_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_preflight_detects_protected_extension_integrity_and_does_not_mutate(self):
        pf_mod = _load_preflight()
        # '?' is illegal on NTFS; test spaces, '#', and '%' which are valid Windows filename characters.
        dbp = self.td / "ext #1 100%.sqlite"
        conn = _fresh_db(dbp)
        conn.execute("CREATE TABLE change_log (id INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT, entity_id TEXT, operation TEXT)")
        conn.execute("INSERT INTO change_log (entity_type, entity_id, operation) VALUES ('claim','1','insert')")
        conn.execute("CREATE TABLE unexpected_temp (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO status_history (professor_id, status, confirmed, rejected, gmail_message_id) VALUES ('p1','contacted',1,0,'m1')")
        conn.execute("INSERT INTO status_history (professor_id, status, confirmed, rejected, gmail_message_id) VALUES ('p1','replied_rejected',0,1,'m1')")
        conn.execute("INSERT INTO status_history (professor_id, status, gmail_message_id) VALUES ('p1','contacted','   ')")
        conn.commit()
        conn.close()
        sha_before = hashlib.sha256(dbp.read_bytes()).hexdigest()
        rep = pf_mod.run_preflight(dbp)
        sha_after = hashlib.sha256(dbp.read_bytes()).hexdigest()
        self.assertEqual(sha_before, sha_after)
        self.assertEqual(rep["query_only"], 1)
        self.assertEqual(rep["integrity_check"], ["ok"])
        self.assertEqual(rep["protected_extensions"]["change_log"]["rows"], 1)
        self.assertIn("unexpected_temp", rep["table_classification"]["unexpected"])
        self.assertEqual(rep["gmail_audit"]["whitespace_or_empty_gmail_id"], 1)
        self.assertEqual(rep["duplicate_gmail_per_professor"][0]["has_flag_conflict"], True)

        # Partial schema must not crash on missing scholarship_funding columns
        part = self.td / "partial.sqlite"
        cp = sqlite3.connect(str(part))
        cp.execute("CREATE TABLE scholarship_funding (id INTEGER PRIMARY KEY, scholarship_id TEXT)")
        cp.commit()
        cp.close()
        rep_part = pf_mod.run_preflight(part)
        self.assertEqual(rep_part["integrity_check"], ["ok"])


class TaskIMiscSafetyTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p32_misc_", ignore_cleanup_errors=True)
        self.db_path = Path(self._td.name) / "misc.sqlite"
        self._old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        _fresh_db(self.db_path).close()

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_env
        self._td.cleanup()

    def test_empty_status_is_not_counted_as_contacted(self):
        conn = _fresh_db(self.db_path)
        # Drop status trigger to simulate a legacy pre-trigger empty status row.
        for (trg,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='professors'").fetchall():
            conn.execute(f'DROP TRIGGER IF EXISTS "{trg}"')
        conn.execute("INSERT INTO professors (id, professor, status) VALUES ('p1','Empty',''), ('p2','Real','contacted')")
        conn.commit()
        conn.close()
        st = db.get_stats()
        self.assertEqual(st["contacted"], 1)
        self.assertEqual(st["unknown_status"], 1)

    def test_safe_mailto_blocks_header_injection(self):
        self.assertEqual(N.safe_mailto("prof@example.org"), "mailto:prof@example.org")
        self.assertEqual(N.safe_mailto("first.last+tag@cs.ox.ac.uk"), "mailto:first.last+tag@cs.ox.ac.uk")
        for bad in (
            "prof@example.org?bcc=evil@x.com",
            "prof@example.org\r\nBcc: evil@x.com",
            "not-an-email",
            "a@b.org&cc=c@d.org",
            "prof@example.org\x1f",
        ):
            self.assertEqual(N.safe_mailto(bad), "")

    def test_safe_href_strict_hostname_port_controls_and_mailto_delegation(self):
        self.assertEqual(N.safe_href("https://example.org/path"), "https://example.org/path")
        for bad in (
            "https://:8080/x",
            "https://user@/x",
            "https://user:pass@/x",
            "https://example.org:badport/x",
            "https://example.org:99999/x",
            "https://exa mple.org/x",
            "\x1fhttps://example.org/x",
            "https://example.org/a\x85b",
            "https://example.org/a\u202eb",
            'https://example.org/"><script>',
        ):
            with self.subTest(bad_href=bad):
                self.assertEqual(N.safe_href(bad), "")
        self.assertEqual(N.safe_href("https://good.edu@evil.com/x", allow_relative=False), "")
        self.assertEqual(N.safe_href("mailto:prof@example.org?bcc=evil@x.com", allow_mailto=True), "")
        self.assertEqual(N.safe_href("mailto:prof@example.org", allow_mailto=True), "mailto:prof@example.org")

    def test_get_stats_accumulates_unknown_and_strips_tabs(self):
        conn = _fresh_db(self.db_path)
        for (trg,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='professors'").fetchall():
            conn.execute(f'DROP TRIGGER IF EXISTS "{trg}"')
        conn.execute(
            "INSERT INTO professors (id, professor, status) VALUES "
            "('a','A',NULL),('b','B',''),('c','C','   '),('d','D','\t\n'),('e','E','contacted')"
        )
        conn.commit()
        conn.close()
        st = db.get_stats()
        self.assertEqual(st["total"], 5)
        self.assertEqual(st["contacted"], 1)
        self.assertEqual(st["unknown_status"], 4)
        self.assertEqual(st["status_breakdown"]["unknown"], 4)
        self.assertEqual(sum(st["status_breakdown"].values()), 5)

    def test_empty_university_and_skipped_deadlines_do_not_create_placeholder(self):
        conn = _fresh_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO university_programs (id, university, track) VALUES ('up-empty','','masters')")
        conn.execute("INSERT OR IGNORE INTO discovery_sources (id, organization, connector, enabled) VALUES ('manual','M','official_page',1)")
        cid, _ = dstore.stage_candidate(
            conn,
            {"source_id": "manual", "entity_type": "scholarship", "external_id": "emp-u", "name": "No Uni Award", "university": "", "country": "Germany", "url": "https://ex.org/s", "summary": "Award", "payload": {}, "claims": [], "evidence": [], "confidence": 0.5, "degree_track": "masters"},
            "manual", 1, "2026-12-26",
            {"deadline_signals": [{"date": ""}]},
            {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None},
        )
        conn.close()
        res = dstore.review_action(self.db_path, cid, "approve", reviewer="t")
        self.assertTrue(res["ok"])
        conn = _fresh_db(self.db_path)
        sch = conn.execute("SELECT university_program_id FROM scholarships WHERE id=?", (res["candidate"]["promoted_entity_id"],)).fetchone()
        cnt_disc = conn.execute("SELECT COUNT(*) FROM university_programs WHERE id LIKE 'disc-prog-%'").fetchone()[0]
        conn.close()
        self.assertIsNone(sch[0])
        self.assertEqual(cnt_disc, 0)

    def test_etag_not_committed_when_connector_has_errors(self):
        from academiq.discovery import http as dhttp
        conn = _fresh_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT OR REPLACE INTO discovery_sources (id, organization, connector, enabled, config_json) VALUES ('manual','M','official_page',1,'{\"urls\":[\"https://ex.org/p\"]}')")
        conn.commit()
        conn.close()

        class PartialConnector:
            errors = ["page 2 timed out"]
            rejected = []
            items_seen = 1
            provider_total = 1
            truncated = 0
            documents = [{"url": "https://ex.org/p", "status_code": 200, "etag": '"partial-v1"', "content_hash": "abc", "changed": 1}]
            def fetch(self, ctx):
                return [{"entity_type": "programme", "external_id": "p1", "name": "MSc AI", "url": "https://ex.org/p", "summary": "MSc"}]

        dservice.run_source(self.db_path, "manual", connector=PartialConnector(), http_get=lambda *a, **k: dhttp.HttpResponse(200, "https://ex.org/p", {}, b""))
        conn = dstore.connect(self.db_path)
        self.assertEqual(dstore.document_cache(conn, "manual"), {})
        conn.close()


if __name__ == "__main__":
    unittest.main()
