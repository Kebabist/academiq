"""Phase 3 TDD regression tests: Proposal #3 (_rebuild_table hardening),
Proposal #4 (schema_migrations.version parity), Proposal #6 (promotion vocabulary
alignment), migration transaction ownership, and optional static deliverables.json.

All tests operate strictly on isolated temporary SQLite databases and fixtures.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from academiq import migrations, schema
from academiq import scholarships_import as simp
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import scholarships_db as sdb
from academiq.discovery import store as dstore

MASTER_KEYS = [
    "id", "country", "university", "faculty", "programme", "scholarship", "administrator",
    "fclass", "iran", "status", "opens", "deadline", "start", "tuition", "fees", "monthly",
    "annual", "other", "insurance", "travel", "costs", "ce", "gpa", "english", "otherreq",
    "appfee", "portal", "purl", "surl", "evidence", "access", "priority", "confidence",
]


def _sample_record(**overrides):
    rec = {
        "id": "V01",
        "country": "Finland",
        "university": "Aalto University",
        "faculty": "CS",
        "programme": "MSc Machine Learning",
        "scholarship": "Aalto Excellence Scholarship",
        "administrator": "Aalto Admissions",
        "fclass": "FULLY FUNDED — VERIFIED",
        "iran": "CONFIRMED",
        "status": "OPEN NOW",
        "opens": "2026-12-01",
        "deadline": "2027-01-04 23:59 CET",
        "start": "Autumn 2027",
        "tuition": "Full tuition waiver",
        "fees": "Waived",
        "monthly": "EUR 1,000 per month",
        "annual": "EUR 12,000 per year",
        "other": "",
        "insurance": "Included",
        "travel": "EUR 800 travel grant",
        "costs": "Visa fee",
        "ce": "Strong ML/CV fit",
        "gpa": "Top 10%",
        "english": "IELTS 6.5",
        "otherreq": "CV, SOP, transcript",
        "appfee": "EUR 0",
        "portal": "https://example.org/apply",
        "purl": "https://example.org/programme",
        "surl": "https://example.org/scholarship",
        "evidence": "Checked official scholarship page.",
        "access": "2026-12-26",
        "priority": "1",
        "confidence": "High",
    }
    rec.update(overrides)
    return rec


def _write_deliverables_py(src: Path, verified, conditional, excluded, access="2026-12-26") -> None:
    src.mkdir(parents=True, exist_ok=True)
    text = (
        f"ACCESS = {access!r}\n"
        f"VERIFIED = {verified!r}\n"
        f"CONDITIONAL = {conditional!r}\n"
        f"EXCLUDED = {excluded!r}\n"
    )
    (src / "build_deliverables.py").write_text(text, encoding="utf-8")


def _write_deliverables_json(src: Path, payload: dict | str) -> None:
    src.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        (src / "deliverables.json").write_text(payload, encoding="utf-8")
    else:
        (src / "deliverables.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def _fresh_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _schema_snapshot(conn: sqlite3.Connection) -> dict:
    tables = [
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    info = {
        t: [tuple(r) for r in conn.execute(f"PRAGMA table_info({t})").fetchall()]
        for t in tables
    }
    fks = {
        t: sorted(tuple(r) for r in conn.execute(f"PRAGMA foreign_key_list({t})").fetchall())
        for t in tables
    }
    indexes = sorted(
        (r[0], r[1], " ".join((r[2] or "").split()))
        for r in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
        ).fetchall()
    )
    triggers = sorted(
        (r[0], r[1], " ".join((r[2] or "").split()))
        for r in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
        ).fetchall()
    )
    mig_rows = sorted(
        (r[0], r[1])
        for r in conn.execute("SELECT name, version FROM schema_migrations").fetchall()
    )
    return {
        "tables": tables,
        "table_info": info,
        "foreign_keys": fks,
        "indexes": indexes,
        "triggers": triggers,
        "migrations": mig_rows,
    }


class RebuildTableHardeningTests(unittest.TestCase):
    """Proposal #3: _rebuild_table preserves rows, PK, AUTOINCREMENT sequence,
    custom indexes, custom triggers, FKs, and compatible legacy columns; aborts
    clearly without losing data on incompatible columns or restore failures.
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p3_reb_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "reb.sqlite"

    def tearDown(self):
        self._td.cleanup()

    def _create_populated_legacy_deadlines_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA foreign_keys=ON")
        schema.create_all(conn)
        # Replace program_deadlines with a legacy layout lacking FKs and carrying an extra column
        conn.execute("DROP TABLE program_deadlines")
        conn.execute("""
            CREATE TABLE program_deadlines (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                university_program_id    TEXT NOT NULL,
                deadline_type            TEXT,
                deadline_date            TEXT,
                deadline_date_confidence TEXT,
                cycle_label              TEXT,
                description              TEXT,
                source_url               TEXT,
                calendar_event_created   INTEGER DEFAULT 0,
                calendar_event_id        TEXT,
                reminder_event_id        TEXT,
                deadline_time            TEXT,
                deadline_timezone        TEXT,
                scholarship_id           TEXT,
                legacy_extra_col         TEXT DEFAULT 'keep-me'
            )
        """)
        conn.execute("INSERT INTO university_programs (id, university, track) VALUES ('up1','MIT','phd')")
        conn.execute("INSERT INTO scholarships (id, name) VALUES ('SCH-1','MIT Award')")
        conn.execute(
            "INSERT INTO program_deadlines (id, university_program_id, scholarship_id, deadline_type, deadline_date, legacy_extra_col) "
            "VALUES (10, 'up1', 'SCH-1', 'application', '2027-02-01', 'legacy-value-10')"
        )
        # Push sqlite_sequence strictly above MAX(id)=10 -> 50
        conn.execute("UPDATE sqlite_sequence SET seq=50 WHERE name='program_deadlines'")
        # Custom index and custom trigger referencing retained columns
        conn.execute("CREATE INDEX idx_custom_pd_cycle ON program_deadlines(cycle_label, deadline_date)")
        conn.execute(
            "CREATE TRIGGER trg_custom_pd_check BEFORE INSERT ON program_deadlines "
            "WHEN NEW.deadline_type = 'forbidden' "
            "BEGIN SELECT RAISE(ABORT, 'custom trigger active'); END"
        )
        conn.commit()
        return conn

    def test_rebuild_preserves_rows_extra_col_index_trigger_fk_and_sequence(self):
        conn = self._create_populated_legacy_deadlines_db()
        try:
            # Direct _rebuild_table() calls require foreign_keys=OFF (run_migrations handles this automatically).
            conn.execute("PRAGMA foreign_keys=OFF")
            migrations._rebuild_table(conn, "program_deadlines")
            conn.commit()
            conn.execute("PRAGMA foreign_keys=ON")

            # Row + extra legacy column preserved
            cols = {r[1] for r in conn.execute("PRAGMA table_info(program_deadlines)")}
            self.assertIn("legacy_extra_col", cols)
            row = conn.execute(
                "SELECT id, legacy_extra_col, deadline_date FROM program_deadlines WHERE id=10"
            ).fetchone()
            self.assertEqual(row, (10, "legacy-value-10", "2027-02-01"))

            # FKs from canonical schema installed
            fks = {(r[2], r[3], str(r[6]).upper()) for r in conn.execute("PRAGMA foreign_key_list(program_deadlines)")}
            self.assertIn(("university_programs", "university_program_id", "CASCADE"), fks)
            self.assertIn(("scholarships", "scholarship_id", "CASCADE"), fks)

            # Custom index preserved
            idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='program_deadlines'")}
            self.assertIn("idx_custom_pd_cycle", idx_names)

            # Custom trigger preserved and fires
            trg_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='program_deadlines'")}
            self.assertIn("trg_custom_pd_check", trg_names)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO program_deadlines (university_program_id, deadline_type) VALUES ('up1','forbidden')"
                )

            # AUTOINCREMENT sequence preserved (>= 50 -> next inserted id is 51)
            new_id = conn.execute(
                "INSERT INTO program_deadlines (university_program_id, deadline_type, deadline_date) VALUES ('up1','application','2027-03-01')"
            ).lastrowid
            self.assertEqual(new_id, 51)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_rebuild_aborts_on_incompatible_extra_column_or_disabled_preservation(self):
        conn = self._create_populated_legacy_deadlines_db()
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            # Explicit disallow preservation with non-null data must abort cleanly
            with self.assertRaises(migrations.MigrationError) as cm:
                migrations._rebuild_table(conn, "program_deadlines", preserve_extra_columns=False)
            self.assertIn("legacy_extra_col", str(cm.exception))
            # Original table untouched
            self.assertEqual(
                conn.execute("SELECT legacy_extra_col FROM program_deadlines WHERE id=10").fetchone()[0],
                "legacy-value-10",
            )
        finally:
            conn.close()

    def test_rebuild_aborts_when_dropped_column_trigger_cannot_be_restored(self):
        conn = self._create_populated_legacy_deadlines_db()
        try:
            conn.execute(
                "CREATE TRIGGER trg_refs_dropped BEFORE UPDATE OF legacy_extra_col ON program_deadlines "
                "BEGIN SELECT RAISE(ABORT, 'dropped col'); END"
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys=OFF")
            with self.assertRaises(migrations.MigrationError) as cm:
                migrations._rebuild_table(conn, "program_deadlines", drop_columns={"legacy_extra_col"})
            self.assertIn("trg_refs_dropped", str(cm.exception))
            # Rolled back atomically: legacy_extra_col and row still intact
            cols = {r[1] for r in conn.execute("PRAGMA table_info(program_deadlines)")}
            self.assertIn("legacy_extra_col", cols)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM program_deadlines").fetchone()[0], 1)
        finally:
            conn.close()

    def test_rebuild_preserves_check_constraint_and_rolls_back_on_copy_failure(self):
        conn = self._create_populated_legacy_deadlines_db()
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            # Simulate legacy column with NULL where target schema requires NOT NULL (copy failure)
            conn.execute("DROP TABLE program_deadlines")
            conn.execute("""
                CREATE TABLE program_deadlines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    university_program_id TEXT,
                    deadline_type TEXT CHECK (deadline_type IS NULL OR length(deadline_type) > 0)
                )
            """)
            conn.execute("INSERT INTO program_deadlines (id, university_program_id, deadline_type) VALUES (1, NULL, 'application')")
            conn.commit()
            with self.assertRaises(migrations.MigrationError) as cm:
                migrations._rebuild_table(conn, "program_deadlines")
            self.assertIn("copying rows", str(cm.exception).lower())
            # Original row survives intact via savepoint rollback
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM program_deadlines").fetchone()[0], 1)
            self.assertIsNone(conn.execute("SELECT university_program_id FROM program_deadlines").fetchone()[0])
        finally:
            conn.close()


class SchemaParityAndTxOwnershipTests(unittest.TestCase):
    """Proposal #4 (schema_migrations.version parity) & Task Four (transaction ownership)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p3_par_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_fresh_schema_migrations_includes_version_and_matches_legacy_migrated(self):
        fresh_p = self.td / "fresh.sqlite"
        fresh = sqlite3.connect(str(fresh_p))
        schema.create_all(fresh)
        fresh_cols = {r[1] for r in fresh.execute("PRAGMA table_info(schema_migrations)")}
        self.assertIn("version", fresh_cols)
        migrations.run_migrations(fresh)
        fresh_snap = _schema_snapshot(fresh)
        fresh.close()

        # Legacy DB with pre-version schema_migrations table + core legacy tables
        legacy_p = self.td / "legacy.sqlite"
        legacy = sqlite3.connect(str(legacy_p))
        import re as _re
        skip_prefixes = ("scholarships", "scholarship_", "internships", "funding_", "discovery_")
        for stmt in schema.DDL:
            m = _re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", stmt, _re.I)
            tname = m.group(1) if m else ""
            if tname == "schema_migrations":
                legacy.execute("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT)")
            elif any(tname == p or tname.startswith(p) for p in skip_prefixes):
                continue
            elif tname == "program_deadlines":
                legacy.execute("""
                    CREATE TABLE program_deadlines (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        university_program_id TEXT NOT NULL,
                        deadline_type TEXT, deadline_date TEXT, deadline_date_confidence TEXT,
                        cycle_label TEXT, description TEXT, source_url TEXT,
                        calendar_event_created INTEGER DEFAULT 0,
                        calendar_event_id TEXT, reminder_event_id TEXT
                    )
                """)
            elif tname == "applications":
                legacy.execute("""
                    CREATE TABLE applications (
                        id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT,
                        name TEXT NOT NULL, url TEXT, status TEXT NOT NULL DEFAULT 'not_applied',
                        program_id TEXT, semester TEXT, notes TEXT
                    )
                """)
            else:
                legacy.execute(stmt)
        legacy.execute("INSERT INTO schema_migrations (name, applied_at) VALUES ('legacy-status-rename', '2025-01-01')")
        legacy.commit()

        applied = migrations.run_migrations(legacy)
        self.assertTrue(applied)
        # Idempotent rerun
        self.assertEqual(migrations.run_migrations(legacy), [])
        legacy_snap = _schema_snapshot(legacy)
        legacy.close()

        self.assertEqual(fresh_snap["tables"], legacy_snap["tables"])
        self.assertEqual(fresh_snap["table_info"]["schema_migrations"], legacy_snap["table_info"]["schema_migrations"])
        self.assertEqual(fresh_snap["foreign_keys"], legacy_snap["foreign_keys"])
        self.assertEqual(fresh_snap["triggers"], legacy_snap["triggers"])
        self.assertEqual(fresh_snap["indexes"], legacy_snap["indexes"])
        self.assertEqual(fresh_snap["migrations"], legacy_snap["migrations"])

    def test_run_migrations_refuses_to_commit_caller_open_transaction(self):
        p = self.td / "tx.sqlite"
        conn = sqlite3.connect(str(p))
        schema.create_all(conn)
        conn.execute("INSERT INTO config (key, value) VALUES ('uncommitted', '1')")
        self.assertTrue(conn.in_transaction)
        with self.assertRaises(migrations.MigrationError):
            migrations.run_migrations(conn)
        conn.rollback()
        self.assertIsNone(conn.execute("SELECT value FROM config WHERE key='uncommitted'").fetchone())
        conn.close()

    def test_run_migrations_attributes_fk_violation_to_foreign_key_check(self):
        p = self.td / "fkfail.sqlite"
        conn = sqlite3.connect(str(p))
        schema.create_all(conn)
        migrations.run_migrations(conn)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO scholarship_funding (scholarship_id, component_type, source_field) VALUES ('MISSING','stipend','s')")
        conn.execute("UPDATE schema_migrations SET version=0 WHERE name='applications-scholarship-link'")
        conn.commit()
        with self.assertRaises(migrations.MigrationError) as cm:
            migrations.run_migrations(conn)
        self.assertIn("foreign-key-check", str(cm.exception))
        conn.close()


class PromotionVocabularyAlignmentTests(unittest.TestCase):
    """Proposal #6: funding_category='discovery' and internship status='unknown'
    must survive promotion and unrelated edits through Python & dashboard UI.
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p3_voc_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "voc.sqlite"
        self._old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        conn = _fresh_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT OR IGNORE INTO discovery_sources (id, organization, connector, enabled) VALUES ('manual','Manual','official_page',1)")
        conn.commit()
        conn.close()

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_env
        self._td.cleanup()

    def test_promoted_scholarship_discovery_category_survives_unrelated_ui_edit(self):
        self.assertIn("discovery", sdb.FUNDING_CATEGORIES)
        conn = _fresh_db(self.db_path)
        cid, _ = dstore.stage_candidate(
            conn,
            {
                "source_id": "manual", "entity_type": "scholarship", "external_id": "voc-sch-1",
                "name": "Discovery Lead Scholarship", "university": "Example U", "country": "Germany",
                "url": "https://example.org/sch", "summary": "Stipend available.",
                "payload": {}, "claims": [], "evidence": [], "confidence": 0.7, "degree_track": "masters",
            },
            "manual", 1, "2026-12-26", {},
            {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None},
        )
        conn.close()
        res = dstore.review_action(self.db_path, cid, "approve", reviewer="test")
        self.assertTrue(res["ok"])
        sid = res["candidate"]["promoted_entity_id"]

        client = TestClient(dashboard_app.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})
        page = client.get(f"/scholarships/{sid}")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<option value="discovery" selected>', page.text)

        sch = sdb.get_scholarship(sid)
        upd = client.post(
            f"/scholarships/{sid}/update",
            data={
                "version": sch["version"],
                "name": sch["name"],
                "funding_category": sch["funding_category"],
                "funding_level": sch["funding_level"],
                "eligibility_status": sch["eligibility_status"],
                "verification_status": sch["verification_status"],
                "application_status": sch["application_status"],
                "degree_level": sch["degree_level"],
                "notes": "Updated unrelated note",
            },
            follow_redirects=False,
        )
        self.assertEqual(upd.status_code, 303, upd.text)
        after = sdb.get_scholarship(sid)
        self.assertEqual(after["funding_category"], "discovery")
        self.assertEqual(after["notes"], "Updated unrelated note")

    def test_promoted_internship_unknown_status_survives_unrelated_ui_edit(self):
        self.assertIn("unknown", sdb.INTERNSHIP_STATUSES)
        conn = _fresh_db(self.db_path)
        cid, _ = dstore.stage_candidate(
            conn,
            {
                "source_id": "manual", "entity_type": "internship", "external_id": "voc-int-1",
                "name": "ML Research Intern", "organization": "Lab X", "country": "Switzerland",
                "url": "https://example.org/int", "summary": "Summer research internship.",
                "payload": {}, "claims": [], "evidence": [], "confidence": 0.7, "degree_track": "masters",
            },
            "manual", 1, "2026-12-26", {},
            {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None},
        )
        conn.close()
        res = dstore.review_action(self.db_path, cid, "approve", reviewer="test")
        self.assertTrue(res["ok"], res.get("error"))
        iid = res["candidate"]["promoted_entity_id"]

        client = TestClient(dashboard_app.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})
        page = client.get(f"/internships/{iid}")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<option value="unknown" selected>', page.text)

        it = sdb.get_internship(iid)
        upd = client.post(
            f"/internships/{iid}/update",
            data={
                "version": it["version"],
                "position": it["position"],
                "status": it["status"],
                "mode": it["mode"] or "on-site",
                "paid": it["paid"] or "unknown",
                "verification_status": it["verification_status"],
                "notes": "Unrelated internship note",
            },
            follow_redirects=False,
        )
        self.assertEqual(upd.status_code, 303, upd.text)
        after = sdb.get_internship(iid)
        self.assertEqual(after["status"], "unknown")
        self.assertEqual(after["notes"], "Unrelated internship note")


class DeliverablesJsonFormatTests(unittest.TestCase):
    """Task Two: Optional static deliverables.json with strict validation and
    backwards-compatible fallback to trusted local build_deliverables.py.
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pd_p3_deliv_", ignore_cleanup_errors=True)
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _valid_json_doc(self, **overrides):
        doc = {
            "schema_version": 1,
            "access": "2026-12-26",
            "verified": [_sample_record()],
            "conditional": [_sample_record(id="C01", scholarship="Cond Award", fclass="FULLY FUNDED — CONDITIONAL", surl="https://example.org/c01")],
            "excluded": [
                {
                    "id": "E01",
                    "country": "UK",
                    "university": "Excluded College",
                    "classification": "INELIGIBLE",
                    "reason": "Iran is not eligible.",
                    "url": "https://example.org/e01",
                }
            ],
        }
        doc.update(overrides)
        return doc

    def test_01_valid_json_loading_and_unicode_and_optional_fields(self):
        src = self.td / "src_ok"
        rec = _sample_record(id="V01", university="Universität Zürich", scholarship="Türkiye-Bursları 奖学金", other="", notes=None)
        rec.pop("other")
        rec.pop("notes")
        _write_deliverables_json(src, self._valid_json_doc(verified=[rec]))
        self.assertEqual(simp.find_source_dir(src), src.resolve())
        dbp = self.td / "ok.sqlite"
        _fresh_db(dbp).close()
        rep = simp.run_import(dbp, src, self.td / "rep")
        self.assertEqual(rep["records_discovered"]["master_verified"], 1)
        conn = sqlite3.connect(str(dbp))
        name, uni = conn.execute("SELECT name, university FROM scholarships WHERE id='V01'").fetchone()
        conn.close()
        self.assertEqual(name, "Türkiye-Bursları 奖学金")
        self.assertEqual(uni, "Universität Zürich")

    def test_02_missing_optional_json_falls_back_to_python(self):
        src = self.td / "src_py"
        _write_deliverables_py(src, [_sample_record()], [], [])
        dbp = self.td / "py.sqlite"
        _fresh_db(dbp).close()
        rep = simp.run_import(dbp, src, self.td / "rep_py")
        self.assertEqual(rep["scholarships"]["inserted"], 1)

    def test_03_malformed_json_fails_without_python_fallback(self):
        src = self.td / "src_bad_json"
        _write_deliverables_py(src, [_sample_record()], [], [])
        _write_deliverables_json(src, "{not valid json")
        dbp = self.td / "bad.sqlite"
        _fresh_db(dbp).close()
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py:
            with self.assertRaises(ValueError):
                simp.run_import(dbp, src, self.td / "rep_bad")
            m_py.assert_not_called()

    def test_04_rejects_unsupported_schema_version(self):
        src = self.td / "src_ver"
        _write_deliverables_json(src, self._valid_json_doc(schema_version=99))
        dbp = self.td / "ver.sqlite"
        _fresh_db(dbp).close()
        with self.assertRaises(ValueError) as cm:
            simp.run_import(dbp, src, self.td / "rep_ver")
        self.assertIn("schema_version", str(cm.exception))

    def test_05_rejects_missing_required_fields_and_unknown_fields(self):
        src = self.td / "src_miss"
        bad_rec = _sample_record()
        del bad_rec["scholarship"]
        _write_deliverables_json(src, self._valid_json_doc(verified=[bad_rec]))
        dbp = self.td / "miss.sqlite"
        _fresh_db(dbp).close()
        with self.assertRaises(ValueError) as cm:
            simp.run_import(dbp, src, self.td / "rep_miss")
        self.assertIn("scholarship", str(cm.exception))

        src_unk = self.td / "src_unk"
        _write_deliverables_json(src_unk, self._valid_json_doc(unexpected_top=True))
        with self.assertRaises(ValueError) as cm2:
            simp.run_import(dbp, src_unk, self.td / "rep_unk")
        self.assertIn("unexpected_top", str(cm2.exception))

    def test_06_rejects_invalid_types_urls_dates_and_non_finite_values(self):
        dbp = self.td / "types.sqlite"
        _fresh_db(dbp).close()
        cases = [
            ("type_list", self._valid_json_doc(verified="not-a-list")),
            ("bad_url", self._valid_json_doc(verified=[_sample_record(surl="javascript:alert(1)")])),
            ("bad_access", self._valid_json_doc(access="2026-13-45")),
            ("nan", '{"schema_version":1,"access":"2026-12-26","verified":[],"conditional":[],"excluded":[],"bad":NaN}'),
            ("dup_key", '{"schema_version":1,"schema_version":1,"access":"2026-12-26","verified":[],"conditional":[],"excluded":[]}'),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                src = self.td / f"src_{label}"
                _write_deliverables_json(src, payload)
                with self.assertRaises(ValueError):
                    simp.run_import(dbp, src, self.td / f"rep_{label}")

    def test_07_rejects_duplicate_identifiers_across_sections(self):
        src = self.td / "src_dup_id"
        _write_deliverables_json(
            src,
            self._valid_json_doc(
                verified=[_sample_record(id="DUP1")],
                conditional=[_sample_record(id="DUP1", scholarship="Second")],
            ),
        )
        dbp = self.td / "dupid.sqlite"
        _fresh_db(dbp).close()
        with self.assertRaises(ValueError) as cm:
            simp.run_import(dbp, src, self.td / "rep_dupid")
        self.assertIn("DUP1", str(cm.exception))

    def test_08_json_precedes_python_when_both_present(self):
        src = self.td / "src_both"
        _write_deliverables_py(src, [_sample_record(id="V01", scholarship="FROM PYTHON")], [], [])
        _write_deliverables_json(src, self._valid_json_doc(verified=[_sample_record(id="V01", scholarship="FROM JSON")]))
        dbp = self.td / "both.sqlite"
        _fresh_db(dbp).close()
        with mock.patch("academiq.scholarships_import._load_deliverables") as m_py:
            simp.run_import(dbp, src, self.td / "rep_both")
            m_py.assert_not_called()
        conn = sqlite3.connect(str(dbp))
        self.assertEqual(conn.execute("SELECT name FROM scholarships WHERE id='V01'").fetchone()[0], "FROM JSON")
        conn.close()

    def test_09_idempotent_repeat_import_and_equivalence_with_python(self):
        v = [_sample_record(id="V01")]
        c = [_sample_record(id="C01", scholarship="Cond Award", fclass="FULLY FUNDED — CONDITIONAL", surl="https://example.org/c01")]
        e_tuple = [("E01", "UK", "Excluded College", "INELIGIBLE", "Iran is not eligible.", "https://example.org/e01")]
        e_obj = [{"id": "E01", "country": "UK", "university": "Excluded College", "classification": "INELIGIBLE", "reason": "Iran is not eligible.", "url": "https://example.org/e01"}]

        src_py = self.td / "eq_py"
        src_js = self.td / "eq_js"
        _write_deliverables_py(src_py, v, c, e_tuple)
        _write_deliverables_json(src_js, {"schema_version": 1, "access": "2026-12-26", "verified": v, "conditional": c, "excluded": e_obj})

        db_py = self.td / "eq_py.sqlite"
        db_js = self.td / "eq_js.sqlite"
        _fresh_db(db_py).close()
        _fresh_db(db_js).close()

        simp.run_import(db_py, src_py, self.td / "rep_eq_py")
        simp.run_import(db_js, src_js, self.td / "rep_eq_js")
        r2 = simp.run_import(db_js, src_js, self.td / "rep_eq_js2")
        self.assertEqual(r2["scholarships"]["inserted"], 0)
        self.assertEqual(r2["scholarships"]["updated"], 0)

        def dump_rows(dbp):
            conn = sqlite3.connect(str(dbp))
            conn.row_factory = sqlite3.Row
            sch = []
            for r in conn.execute("SELECT * FROM scholarships ORDER BY id"):
                d = dict(r)
                for k in ("created_at", "updated_at", "imported_at", "import_run_id", "source_file"):
                    d.pop(k, None)
                sch.append(d)
            fund = [
                {k: v for k, v in dict(r).items() if k not in ("id", "created_at", "updated_at")}
                for r in conn.execute("SELECT * FROM scholarship_funding ORDER BY scholarship_id, component_type, source_field")
            ]
            dls = [
                {k: v for k, v in dict(r).items() if k != "id"}
                for r in conn.execute("SELECT * FROM program_deadlines ORDER BY scholarship_id, deadline_date, deadline_type")
            ]
            conn.close()
            return sch, fund, dls

        self.assertEqual(dump_rows(db_py), dump_rows(db_js))

    def test_10_read_only_preflight_script_does_not_mutate_db(self):
        import hashlib
        import importlib.util

        dbp = self.td / "preflight.sqlite"
        conn = _fresh_db(dbp)
        conn.execute("INSERT INTO professors (id, professor, status) VALUES ('p1','Alice','not_contacted')")
        conn.execute("INSERT INTO status_history (professor_id, status, gmail_message_id) VALUES ('p1','contacted','m1')")
        conn.execute("INSERT INTO status_history (professor_id, status, gmail_message_id) VALUES ('p1','replied_interested','m1')")
        conn.execute("INSERT INTO scholarships (id, name, funding_category) VALUES ('SCH-1','S','discovery')")
        conn.execute("INSERT INTO scholarship_funding (scholarship_id, component_type, source_field, description, guaranteed) VALUES ('SCH-1','airfare','t','Not covered',0)")
        conn.execute("INSERT INTO scholarship_documents (scholarship_id, name, submission_status) VALUES ('SCH-1','CV','not_submitted')")
        conn.commit()
        conn.close()
        before_sha = hashlib.sha256(dbp.read_bytes()).hexdigest()

        spec = importlib.util.spec_from_file_location(
            "db_preflight", Path(__file__).resolve().parents[1] / "scripts" / "db_preflight.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rep = mod.run_preflight(dbp)
        after_sha = hashlib.sha256(dbp.read_bytes()).hexdigest()
        self.assertEqual(before_sha, after_sha)
        self.assertEqual(rep["duplicate_gmail_per_professor"][0]["count"], 2)
        self.assertEqual(rep["funding_ambiguity"]["likely_not_covered"], 1)
        self.assertEqual(rep["invalid_enums"]["scholarship_documents.submission_status"]["not_submitted"], 1)


if __name__ == "__main__":
    unittest.main()
