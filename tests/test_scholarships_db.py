"""Tests for the SQLite-backed scholarship/funding/internship integration."""
from __future__ import annotations

import asyncio
import csv
import gc
import json
import shutil
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from academiq import migrations
from academiq import schema
from academiq.dashboard import scholarships_db as sdb
from academiq import scholarships_export as sexp
from academiq import scholarships_import as simp

MASTER_KEYS = [
    "id", "country", "university", "faculty", "programme", "scholarship", "administrator",
    "fclass", "iran", "status", "opens", "deadline", "start", "tuition", "fees", "monthly",
    "annual", "other", "insurance", "travel", "costs", "ce", "gpa", "english", "otherreq",
    "appfee", "portal", "purl", "surl", "evidence", "access", "priority", "confidence",
]

PROFESSOR_ID = "ada-lovelace-0001-test-university"
PROFESSOR2_ID = "alan-turing-0001-test-university"


def _write_synthetic_sources(root: Path) -> Path:
    src = root / "research" / "scholarships-2027"
    (src / "application-plans").mkdir(parents=True, exist_ok=True)
    (src / "professor-outreach" / "exports").mkdir(parents=True, exist_ok=True)

    keys_repr = repr(MASTER_KEYS)
    (src / "build_deliverables.py").write_text(f'''# synthetic test source
KEYS = {keys_repr}
ACCESS = "2026-12-19"
def row(**kw):
    base = {{k: "" for k in KEYS}}
    base.update(kw)
    return base
COMMON = dict(
    university="Test University", faculty="CS", programme="MSc Computer Science",
    administrator="Test Admin", opens="2026-11-01", start="Autumn 2027",
    tuition="Tuition covered in full", fees="Fees covered", monthly="EUR 1,000 per month",
    annual="EUR 12,000 per year", other="Travel support", insurance="Included",
    travel="Airfare covered", costs="Visa and residence permit costs",
    ce="Computer Engineering accepted", gpa="Strong grades", english="IELTS 6.5",
    otherreq="CV and transcript", appfee="None", portal="https://example.org/apply",
    purl="https://example.org/programme", surl="https://example.org/scholarship",
    access="2026-12-19", confidence="High",
)
VERIFIED = [row(id="V01", country="Finland", scholarship="Test Scholarship",
    fclass="FULLY FUNDED — VERIFIED", iran="CONFIRMED", status="OPEN NOW",
    deadline="2027-01-04 23:59 CET (English test results by 2027-01-18)",
    evidence="Official page says open to all nationalities.", priority="1", **COMMON)]
CONDITIONAL = [row(id="C01", country="Germany", scholarship="Conditional Scholarship",
    fclass="FULLY FUNDED — CONDITIONAL", iran="LIKELY", status="UPCOMING — NEXT CYCLE",
    deadline="Expected February 2027 (2026 round was 10 Jan-20 Feb 2026)",
    evidence="Iran not explicitly named.", priority="C1", **COMMON)]
EXCLUDED = [("E01", "Hungary", "Test Excluded Scholarship", "NOT FULLY FUNDED",
             "Stipend does not cover living costs.", "https://example.org/e1")]
''', encoding="utf-8")

    master_headers = ["ID", "Country / Region", "University / Consortium", "Faculty / Department",
                      "Master's Programme", "Scholarship", "Scholarship Administrator",
                      "Funding Classification", "Iranian Eligibility", "Application Status",
                      "Applications Open", "Application Deadline", "Programme Start",
                      "Tuition Coverage", "Compulsory Fees", "Monthly Stipend", "Annual Stipend",
                      "Other Financial Benefits", "Health Insurance", "Travel / Relocation",
                      "Costs Candidate Must Pay", "Computer Engineering Fit", "GPA / Grade Requirement",
                      "English Requirement", "Other Admission Requirements", "Application Fee",
                      "Application Portal URL", "Programme Official URL", "Scholarship Official URL",
                      "Iranian Eligibility / Funding Evidence and Caveats", "Access Date",
                      "Priority Rank", "Evidence Confidence"]
    with (src / "Iranian_Fully_Funded_MSc_Scholarships_2027_Master.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(master_headers)
        w.writerow(["V01", "Finland", "Test University", "CS", "MSc Computer Science",
                    "Test Scholarship", "Test Admin", "FULLY FUNDED — VERIFIED", "CONFIRMED",
                    "OPEN NOW", "2026-11-01", "DIFFERENT DEADLINE STRING", "Autumn 2027",
                    "Tuition covered in full", "Fees covered", "EUR 1,000 per month",
                    "EUR 12,000 per year", "Travel support", "Included", "Airfare covered",
                    "Visa and residence permit costs", "Computer Engineering accepted",
                    "Strong grades", "IELTS 6.5", "CV and transcript", "None",
                    "https://example.org/apply", "https://example.org/programme",
                    "https://example.org/scholarship", "Official page says open to all nationalities.",
                    "2026-12-19", "1", "High"])

    (src / "application-plans" / "DOCUMENT_TRACKER.md").write_text(
        "# Tracker\n\n## V01 TEST SCHOLARSHIP\n"
        "- Deadline: 2027-01-04 23:59 CET. Confirmed on the official admission page.\n"
        "- English test result deadline: 2027-01-18. Confirmed.\n"
        "- Status: OPEN.\n"
        "- [x] CV\n"
        "- [ ] Official transcript and grading scale\n", encoding="utf-8")

    (src / "application-plans" / "V01_TEST.md").write_text(
        "# V01 TEST SCHOLARSHIP — application plan\n\n"
        "## Status\n- Current status as of 2026-12-20: OPEN.\n\n"
        "## Required documents\n- Completed application form.\n- CV.\n"
        "- Official transcript and grading scale.\n- Passport.\n\n"
        "## Supervisor steps\n- Contact a supervisor after admission.\n\n"
        "## Blockers and next actions\n- Transcript: missing.\n\n"
        "## ML, AI, and computer-vision fit\nFits ML programmes.\n\n"
        "## Supervisor research areas to target\n- Machine learning.\n\n"
        "## Scored professor matches\n"
        "- **Ada Lovelace 0001** — score 8/10, GOOD FIT. Research: machine learning, computer vision. "
        "Links: [lab](https://example.org/lab). MSc supervision is evidenced.\n", encoding="utf-8")

    (src / "Verified_Scholarships_Application_Readiness.md").write_text(
        "# Readiness\n\n## V01 TEST SCHOLARSHIP\n- Transcript: missing.\n"
        "- Readiness: not ready until transcript is complete.\n", encoding="utf-8")

    (src / "Scholarships_2027_Deadlines_Checklist.md").write_text(
        "# Checklist\n\n## 1. Open now — act first\n"
        "- [ ] **V01 TEST — 2027-01-04 23:59 CET:** Application deadline. English results accepted to 2027-01-18.\n"
        "- [ ] **V01 TEST — 2027-01-18:** English test results deadline.\n"
        "- [ ] **C01 UPCOMING — expected February 2027:** Window expected; not yet published.\n", encoding="utf-8")

    with (src / "Glorno_Funding_CS_CE_2026-12-20.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["ID", "Opportunity", "Country", "Funding", "Deadline", "Status", "Iran_Eligibility",
                    "CS_CE_Fit", "Official_URL", "Verification", "Notes"])
        w.writerow(["GF01", "Test Uni — Inspiring Scholarship", "Belgium",
                    "Full tuition waiver + EUR 13,200/year", "2027-01-15 23:59 CET", "Open now",
                    "All nationalities", "Eligible MSc CS", "https://example.org/gf01",
                    "Official checked", "Submit application."])
        w.writerow(["GF02", "Second Uni — Lead Scholarship", "Sweden",
                    "100% tuition fee waiver only; living not covered", "Not announced", "Upcoming",
                    "Non-EU/EEA eligible", "Eligible MSc CS", "https://example.org/gf02",
                    "Glorno lead", "Needs verification."])

    with (src / "Glorno_Internships_CS_Tech_2026-12-20.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["ID", "Internship", "Organization", "Location", "Mode", "Pay_or_Funding",
                    "Travel_Support", "Eligibility", "Deadline", "Status", "Official_URL",
                    "Verification", "Notes"])
        w.writerow(["GI01", "Visiting Research Program", "Test Lab", "Saudi Arabia", "On-site",
                    "USD 1,000/month stipend", "Airfare + accommodation", "Enrolled students",
                    "Rolling all year", "Open", "https://example.org/gi01", "Official checked",
                    "2-6 months."])
        w.writerow(["GI02", "Summer Internship", "Old Lab", "Japan (Tokyo)", "On-site",
                    "Unpaid; monthly subsidy", "None", "Currently enrolled", "2026 cycle closed",
                    "Closed; next not announced", "https://example.org/gi02", "Glorno lead", "Lead only."])
        w.writerow(["GI03", "Remote Data Internship", "Remote Org", "Remote", "Remote",
                    "Unpaid", "None", "Graduates", "2027-02-01 23:59 JST", "Open",
                    "https://example.org/gi03", "Official checked", "Remote role."])

    with (src / "professor-outreach" / "exports" / "Programme_Supervisor_Links.csv").open(
            "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["link_id", "scholarship_id", "professor_id", "professor_name",
                    "university_id", "programme_id", "programme_name", "programme_category",
                    "funding_classification", "iran_classification", "programme_deadline",
                    "link_basis", "department_or_route_check", "supervisor_suitability",
                    "masters_recommendation", "final_score_masters", "outreach_status",
                    "research_group_url", "official_homepage", "evidence_refs", "linked_at"])
        w.writerow([f"LINK-V01-{PROFESSOR_ID}", "V01", PROFESSOR_ID, "Ada Lovelace 0001",
                    "uni-test", "prog-v01-msc-cs", "MSc Computer Science", "Verified",
                    "FULLY FUNDED — VERIFIED", "CONFIRMED", "2027-01-04",
                    "Institution name match", "Route check note", "unassessed", "", "8",
                    "not_contacted", "https://example.org/ada", "https://example.org/ada",
                    "academiq:evidence rows=2", "2026-12-20"])
    return src


def _create_fresh_db(path: Path, seed_professors: bool = True) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    if seed_professors:
        conn.execute(
            """INSERT INTO professors (id, professor, university, location_country, homepage,
                                       status, stage, masters_recommendation, final_score_masters)
               VALUES (?, ?, ?, ?, ?, 'not_contacted', 'deep_reviewed', 'GOOD FIT', 8)""",
            (PROFESSOR_ID, "Ada Lovelace 0001", "Test University", "United Kingdom", "https://example.org/ada"))
        conn.execute(
            """INSERT INTO professors (id, professor, university, location_country, homepage,
                                       status, stage, masters_recommendation, final_score_masters)
               VALUES (?, ?, ?, ?, ?, 'not_contacted', 'triaged', '', NULL)""",
            (PROFESSOR2_ID, "Alan Turing 0001", "Test University", "United Kingdom", "https://example.org/alan"))
        conn.execute(
            """INSERT INTO evidence (professor_id, stage, field_name, claim, source_url)
               VALUES (?, 'deep_reviewed', 'research_fit', 'Works on machine learning and vision', 'https://example.org/ada')""",
            (PROFESSOR_ID,))
        conn.commit()
    conn.close()


def _create_legacy_db(path: Path) -> None:
    """Simulate a database created by the original Academiq (before this feature)."""
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE professors (
            id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, professor TEXT NOT NULL,
            university TEXT, location_city TEXT, location_country TEXT, homepage TEXT,
            dblp_url TEXT, orcid TEXT, scholar TEXT, email TEXT, csrankings_rank INTEGER,
            prestige_band TEXT, status TEXT DEFAULT 'not_contacted', last_contacted_at TEXT,
            next_action_at TEXT, notes TEXT, stage TEXT DEFAULT 'triaged', fit_tier TEXT,
            reviewed_at TEXT, masters_hard_exclude INTEGER DEFAULT 0,
            masters_exclusion_reason TEXT, masters_funding_confidence TEXT,
            masters_springboard_signal TEXT, masters_recommendation TEXT, masters_why TEXT,
            final_score_masters INTEGER, phd_hard_exclude INTEGER DEFAULT 0,
            phd_exclusion_reason TEXT, phd_funding_confidence TEXT, phd_recommendation TEXT,
            phd_why TEXT, final_score_phd INTEGER, last_csv_sync_at TEXT,
            exclusion_reason TEXT, funding_confidence TEXT
        );
        CREATE TABLE evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT, professor_id TEXT NOT NULL, stage TEXT NOT NULL,
            field_name TEXT, claim TEXT, source_type TEXT, source_url TEXT,
            quote_or_paraphrase TEXT, fetched_at TEXT
        );
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT, professor_id TEXT NOT NULL, source_type TEXT NOT NULL,
            url TEXT, fetched_at TEXT, raw_text_path TEXT, sha256 TEXT, fetch_method TEXT
        );
        CREATE TABLE university_programs (
            id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, university TEXT NOT NULL,
            location_country TEXT, department_url TEXT, track TEXT, program_name TEXT,
            admission_requirements TEXT, english_requirements TEXT, tuition_info TEXT,
            funding_info TEXT, funding_confidence TEXT, application_components TEXT,
            visa_notes TEXT, notable_faculty TEXT, source_urls TEXT, raw_research_text TEXT,
            research_date TEXT, uncited_claims TEXT, notes TEXT
        );
        CREATE TABLE program_deadlines (
            id INTEGER PRIMARY KEY AUTOINCREMENT, university_program_id TEXT NOT NULL,
            deadline_type TEXT, deadline_date TEXT, deadline_date_confidence TEXT,
            cycle_label TEXT, description TEXT, source_url TEXT,
            calendar_event_created INTEGER DEFAULT 0, calendar_event_id TEXT, reminder_event_id TEXT
        );
    """)
    for i in range(3):
        conn.execute(
            "INSERT INTO professors (id, professor, university, location_country, status, stage) VALUES (?, ?, 'Legacy University', 'Germany', 'not_contacted', 'deep_reviewed')",
            (f"legacy-{i}", f"Legacy Professor {i}"))
        conn.execute(
            "INSERT INTO sources (professor_id, source_type, url) VALUES (?, 'homepage', 'https://example.org')",
            (f"legacy-{i}",))
    conn.execute("INSERT INTO evidence (professor_id, stage, field_name, claim) VALUES ('legacy-0', 'deep_reviewed', 'research_fit', 'Legacy claim')")
    conn.commit()
    conn.close()


class MigrationTests(unittest.TestCase):
    def test_migration_on_existing_database_preserves_data(self):
        with tempfile.TemporaryDirectory() as d:
            dbp = Path(d) / "legacy.sqlite"
            _create_legacy_db(dbp)
            conn = sqlite3.connect(str(dbp))
            before = conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0]
            applied = migrations.run_migrations(conn)
            self.assertIn("scholarships-funding-schema", applied)
            conn.close()
            conn = sqlite3.connect(str(dbp))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for t in ("scholarships", "scholarship_funding", "scholarship_documents",
                      "scholarship_professors", "internships", "funding_history", "funding_imports"):
                self.assertIn(t, tables)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(program_deadlines)")}
            self.assertTrue({"deadline_time", "deadline_timezone", "scholarship_id"} <= cols)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            # Running again is safe and applies nothing new (history is recorded).
            applied2 = migrations.run_migrations(conn)
            self.assertEqual(applied2, [])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], before)
            conn.close()

    def test_foreign_keys_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            dbp = Path(d) / "fk.sqlite"
            _create_fresh_db(dbp)
            os.environ["ACADEMIQ_DB_PATH"] = str(dbp)
            with self.assertRaises(sdb.ValidationError):
                sdb.add_document("NO-SUCH-SCHOLARSHIP", {"name": "CV"})
            sdb.create_scholarship({"name": "FK Test", "id": "SCH-FK"})
            with self.assertRaises(sdb.ValidationError):
                sdb.add_scholarship_professor("SCH-FK", {"professor_id": "missing-prof"})
            conn = sqlite3.connect(str(dbp))
            conn.execute("PRAGMA foreign_keys=ON")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO scholarship_documents (scholarship_id, name) VALUES ('missing', 'CV')")
            conn.close()


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.src = _write_synthetic_sources(cls.root)
        cls.dbp = cls.root / "academiq.sqlite"
        _create_fresh_db(cls.dbp)
        cls._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.dbp)
        cls.report_dir = cls.root / "reports"
        cls.r1 = simp.run_import(cls.dbp, cls.src, cls.report_dir)
        cls.r2 = simp.run_import(cls.dbp, cls.src, cls.report_dir)

    @classmethod
    def tearDownClass(cls):
        if cls._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = cls._old_db
        gc.collect()
        shutil.rmtree(cls._tmp.name, ignore_errors=True)

    def test_all_sources_processed_and_discovered(self):
        self.assertEqual(self.r1["source_files_processed"], 9)
        d = self.r1["records_discovered"]
        self.assertEqual((d["master_verified"], d["master_conditional"], d["master_excluded"]), (1, 1, 1))
        self.assertEqual(d["glorno_funding"], 2)
        self.assertEqual(d["glorno_internships"], 3)
        self.assertEqual(d["tracker_scholarships"], 1)
        self.assertEqual(d["application_plans"], 1)
        self.assertGreaterEqual(d["checklist_items"], 2)

    def test_imported_counts_and_provenance(self):
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarships").fetchone()[0], 5)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM internships").fetchone()[0], 3)
        v01 = dict(conn.execute("SELECT * FROM scholarships WHERE id='V01'").fetchone())
        self.assertEqual(v01["verification_status"], "verified")
        self.assertEqual(v01["application_status"], "open")
        self.assertEqual(v01["funding_level"], "full")
        self.assertIn("build_deliverables.py", v01["source_file"])
        self.assertEqual(v01["access_date"], "2026-12-19")
        self.assertIn("Fits ML programmes", v01["description"])
        self.assertIn("Transcript: missing", v01["blockers"])
        self.assertEqual(v01["transcript_status"], "missing")
        self.assertIn("not ready", v01["readiness"])
        gf1 = dict(conn.execute("SELECT * FROM scholarships WHERE id='GF01'").fetchone())
        self.assertEqual(gf1["verification_status"], "source_checked")
        self.assertNotEqual(gf1["verification_status"], "verified")
        gf2 = dict(conn.execute("SELECT * FROM scholarships WHERE id='GF02'").fetchone())
        self.assertEqual(gf2["verification_status"], "unverified")
        self.assertEqual(gf2["funding_level"], "tuition_only")
        e01 = dict(conn.execute("SELECT * FROM scholarships WHERE id='E01'").fetchone())
        self.assertEqual(e01["verification_status"], "excluded")
        self.assertEqual(e01["eligibility_status"], "unknown")
        # professor rows untouched
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 2)
        conn.close()

    def test_deadlines_parsed_with_time_timezone_and_types(self):
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM program_deadlines WHERE scholarship_id='V01' ORDER BY deadline_date").fetchall()]
        kinds = {(r["deadline_date"], r["deadline_type"]) for r in rows}
        self.assertIn(("2027-01-04", "Scholarship application"), kinds)
        self.assertIn(("2027-01-18", "English test"), kinds)
        self.assertEqual(len(rows), 2, "duplicate V01 deadlines should be prevented")
        app = next(r for r in rows if r["deadline_date"] == "2027-01-04")
        self.assertEqual(app["deadline_time"], "23:59")
        self.assertEqual(app["deadline_timezone"], "Europe/Paris")
        # deadlines are linked to university_programs for the existing Deadlines page
        prog = conn.execute("SELECT 1 FROM university_programs WHERE id = ?", (app["university_program_id"],)).fetchone()
        self.assertTrue(prog)
        # no invented deadline for the expected-window item
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id='C01'").fetchone()[0], 0)
        c01 = dict(conn.execute("SELECT * FROM scholarships WHERE id='C01'").fetchone())
        self.assertIn("Expected", c01["next_cycle"])
        self.assertIn("expected February 2027", c01["notes"])
        conn.close()

    def test_documents_separate_requirement_and_completion(self):
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        docs = [dict(r) for r in conn.execute(
            "SELECT * FROM scholarship_documents WHERE scholarship_id='V01' ORDER BY id").fetchall()]
        by_name = {d["name"]: d for d in docs}
        self.assertEqual(by_name["CV"]["completed"], 1)
        self.assertEqual(by_name["Official transcript and grading scale"]["completed"], 0)
        # plan doc "Completed application form." should not duplicate tracker docs
        self.assertTrue(any("application form" in d["name"].lower() for d in docs))
        self.assertEqual(len(docs), 4)
        conn.close()

    def test_funding_components_and_tuition_only_semantics(self):
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        comps = [dict(r) for r in conn.execute(
            "SELECT * FROM scholarship_funding WHERE scholarship_id='V01'").fetchall()]
        types = {c["component_type"] for c in comps}
        self.assertEqual(types, {"tuition", "fees", "stipend", "other", "insurance", "airfare"})
        gf2 = dict(conn.execute("SELECT * FROM scholarships WHERE id='GF02'").fetchone())
        self.assertEqual(gf2["funding_level"], "tuition_only")
        self.assertNotEqual(gf2["funding_level"], "full")
        conn.close()

    def test_professor_links_use_database_relationships(self):
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        links = [dict(r) for r in conn.execute(
            "SELECT * FROM scholarship_professors WHERE scholarship_id='V01'").fetchall()]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["professor_id"], PROFESSOR_ID)
        self.assertEqual(links[0]["match_confidence"], "scored_plan")
        self.assertEqual(links[0]["supervision_status"], "unconfirmed")
        self.assertIn("Application plan", links[0]["evidence"])
        conn.close()
        by_prof = sdb.links_for_professor(PROFESSOR_ID)
        self.assertEqual(len(by_prof), 1)
        self.assertEqual(by_prof[0]["scholarship_id"], "V01")
        grouped = sdb.list_links_grouped()
        self.assertIn(PROFESSOR_ID, grouped)
        self.assertEqual(grouped[PROFESSOR_ID]["outreach_status"], "not_contacted")

    def test_conflicts_reported_and_source_value_kept(self):
        conflicts = self.r1["conflicts"]
        self.assertTrue(any(c["id"] == "V01" and c["field"] == "deadline" for c in conflicts))
        conn = sqlite3.connect(str(self.dbp))
        row = conn.execute("SELECT application_cycle FROM scholarships WHERE id='V01'").fetchone()
        conn.close()
        self.assertEqual(row[0], "OPEN NOW")

    def test_report_files_written(self):
        files = list(self.report_dir.glob("import_report_*.md"))
        self.assertTrue(files)
        text = files[0].read_text(encoding="utf-8")
        self.assertIn("Conflicts identified: 1", text)
        self.assertIn("Source research files were not modified", text)
        self.assertTrue(list(self.report_dir.glob("import_report_*.json")))

    def test_second_import_is_idempotent(self):
        self.assertEqual(self.r2["scholarships"]["inserted"], 0)
        self.assertEqual(self.r2["scholarships"]["updated"], 0)
        self.assertEqual(self.r2["internships"]["inserted"], 0)
        self.assertEqual(self.r2["internships"]["updated"], 0)
        self.assertEqual(self.r2["funding_components"]["inserted"], 0)
        self.assertEqual(self.r2["deadlines"]["inserted"], 0)
        self.assertEqual(self.r2["documents"]["inserted"], 0)
        self.assertEqual(self.r2["professor_links"]["inserted"], 0)
        self.assertGreater(self.r2["duplicates_prevented"], 0)
        self.assertEqual(self.r2["database_totals"], self.r1["database_totals"])

    def test_manual_edits_survive_reimport(self):
        os.environ["ACADEMIQ_DB_PATH"] = str(self.dbp)
        # Edit a deadline and a document completion, then re-import.
        sdb.update_scholarship("C01", {"name": "Conditional Scholarship (edited)", "source_evidence": "manual"})
        row = sdb.get_scholarship("V01")
        deadline = next(d for d in row["deadlines"] if d["deadline_date"] == "2027-01-04")
        sdb.update_deadline(deadline["id"], {
            "deadline_type": "Scholarship application", "deadline_date": "2027-01-06",
            "deadline_time": "12:00", "deadline_timezone": "CET",
            "cycle_label": "edited", "description": "edited deadline",
            "source_url": "", "deadline_date_confidence": "confirmed"})
        first_doc = row["documents"][0]
        sdb.update_document(first_doc["id"], {"notes": "passport renewed"})
        r3 = simp.run_import(self.dbp, self.src, self.report_dir)
        self.assertGreaterEqual(r3["scholarships"]["manual_edits_kept"], 2)
        self.assertEqual(r3["scholarships"]["inserted"], 0)
        again = sdb.get_scholarship("V01")
        self.assertTrue(any(d["deadline_date"] == "2027-01-06" for d in again["deadlines"]))
        self.assertTrue(any(d["notes"] == "passport renewed" for d in again["documents"]))
        self.assertEqual(sdb.get_scholarship("C01")["name"], "Conditional Scholarship (edited)")


class EditingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.src = _write_synthetic_sources(cls.root)
        cls.dbp = cls.root / "edit.sqlite"
        _create_fresh_db(cls.dbp)
        cls._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.dbp)
        simp.run_import(cls.dbp, cls.src, cls.root / "reports")

    @classmethod
    def tearDownClass(cls):
        if cls._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = cls._old_db
        gc.collect()
        shutil.rmtree(cls._tmp.name, ignore_errors=True)

    def test_create_update_archive_and_persist(self):
        sid = sdb.create_scholarship({
            "name": "New Dashboard Scholarship", "university": "New University",
            "country": "Austria", "funding_level": "partial", "eligibility_status": "likely",
            "verification_status": "unverified", "application_status": "open",
            "official_url": "example.org/new", "source_evidence": "not yet checked",
        })
        self.assertEqual(sid, "SCH-001")
        sch = sdb.get_scholarship(sid)
        self.assertEqual(sch["official_url"], "https://example.org/new")
        self.assertEqual(sch["degree_level"], "master")
        changed = sdb.update_scholarship(sid, {"name": "Renamed Scholarship", "country": "Austria"})
        self.assertEqual(changed, ["name"])
        # archived rows leave the default list but remain available in archived view
        self.assertTrue(sdb.set_archived(sid, True))
        self.assertNotIn(sid, [r["id"] for r in sdb.list_scholarships()])
        self.assertIn(sid, [r["id"] for r in sdb.list_scholarships(filters={"archived": "1"})])
        self.assertTrue(sdb.set_archived(sid, False))
        # reopen a fresh connection to simulate restart
        conn = sqlite3.connect(str(self.dbp))
        name = conn.execute("SELECT name FROM scholarships WHERE id = ?", (sid,)).fetchone()[0]
        conn.close()
        self.assertEqual(name, "Renamed Scholarship")
        hist = [h["action"] for h in sdb.history_for("scholarship", sid)]
        self.assertIn("create", hist)
        self.assertIn("archive", hist)
        self.assertIn("unarchive", hist)

    def test_validation_rules(self):
        with self.assertRaises(sdb.ValidationError):
            sdb.create_scholarship({"name": ""})
        with self.assertRaises(sdb.ValidationError):
            sdb.create_scholarship({"name": "Bad URL", "official_url": "not a url"})
        with self.assertRaises(sdb.ValidationError):
            sdb.create_scholarship({"name": "Bad date", "opens_date": "2027-13-40"})
        sid = sdb.create_scholarship({"name": "Proof Needed", "source_url": "", "source_evidence": ""})
        with self.assertRaises(sdb.ValidationError):
            sdb.update_scholarship(sid, {"verification_status": "verified"})
        sdb.update_scholarship(sid, {"source_url": "https://example.org/proof"})
        sdb.update_scholarship(sid, {"verification_status": "verified"})
        self.assertEqual(sdb.get_scholarship(sid)["verification_status"], "verified")
        with self.assertRaises(sdb.ValidationError):
            sdb.add_deadline(sid, {"deadline_date": "2027-01-01", "deadline_time": "25:99"})
        with self.assertRaises(sdb.ValidationError):
            sdb.add_funding(sid, {"component_type": "bogus", "description": "x"})
        with self.assertRaises(sdb.ValidationError):
            sdb.add_scholarship_professor(sid, {"professor_id": PROFESSOR_ID, "supervision_status": "confirmed"})

    def test_funding_deadline_document_professor_crud(self):
        sid = sdb.create_scholarship({"name": "CRUD Test", "university": "Test University"})
        fid = sdb.add_funding(sid, {"component_type": "tuition", "description": "Full tuition",
                                    "amount_text": "EUR 9,000/year", "amount_value": "9000",
                                    "currency": "eur", "frequency": "annual", "guaranteed": "1"})
        sdb.update_funding(fid, {"component_type": "tuition", "description": "Updated tuition",
                                 "amount_text": "EUR 9,000/year", "amount_value": "9500",
                                 "currency": "EUR", "frequency": "annual", "guaranteed": "0",
                                 "conditions": "conditional on admission"})
        f = sdb.get_scholarship(sid)["funding"][0]
        self.assertEqual(f["description"], "Updated tuition")
        self.assertEqual(f["amount_value"], 9500.0)
        self.assertEqual(f["guaranteed"], 0)

        did = sdb.add_deadline(sid, {"deadline_type": "Scholarship application",
                                     "deadline_date": "2027-03-01", "deadline_time": "23:59",
                                     "deadline_timezone": "CET", "deadline_date_confidence": "confirmed"})
        sdb.update_deadline(did, {"deadline_type": "Documents", "deadline_date": "2027-03-05",
                                  "deadline_time": "12:00", "deadline_timezone": "CET",
                                  "deadline_date_confidence": "confirmed"})
        dls = sdb.get_scholarship(sid)["deadlines"]
        self.assertEqual(len(dls), 1)
        self.assertEqual((dls[0]["deadline_date"], dls[0]["deadline_time"], dls[0]["deadline_type"]),
                         ("2027-03-05", "12:00", "Documents"))
        # existing Deadlines page query sees the new scholarship deadline
        from academiq.dashboard import db as dashdb
        rows, total = dashdb.get_all_deadlines(search="CRUD Test", upcoming_only=False, limit=50)
        self.assertGreaterEqual(total, 1)

        doc = sdb.add_document(sid, {"name": "Official transcript", "notes": "request from registrar"})
        with self.assertRaises(sdb.ValidationError):
            sdb.add_document(sid, {"name": "Official transcript"})
        updated = sdb.toggle_document(doc)
        self.assertEqual(updated["completed"], 1)
        self.assertIsNotNone(updated["completed_at"])
        sdb.update_document(doc, {"notes": "received scan", "submission_status": "ready"})
        self.assertEqual(sdb.get_scholarship(sid)["documents"][0]["notes"], "received scan")
        self.assertEqual(sdb.toggle_document(doc)["completed"], 0)

        self.assertTrue(sdb.add_scholarship_professor(sid, {
            "professor_id": PROFESSOR_ID, "fit_explanation": "Strong fit", "research_areas": "ML",
            "evidence": "official page", "match_confidence": "manual",
            "supervision_status": "unconfirmed"}))
        with self.assertRaises(sdb.ValidationError):
            sdb.add_scholarship_professor(sid, {"professor_id": PROFESSOR_ID})
        sdb.update_scholarship_professor(sid, PROFESSOR_ID, {
            "fit_explanation": "Updated fit", "research_areas": "ML, CV", "evidence": "email 2027-01-05",
            "match_confidence": "manual", "supervision_status": "confirmed"})
        link = sdb.get_scholarship(sid)["professors"][0]
        self.assertEqual(link["supervision_status"], "confirmed")
        self.assertEqual(link["professor_name"], "Ada Lovelace 0001")
        self.assertTrue(sdb.remove_scholarship_professor(sid, PROFESSOR_ID))
        self.assertEqual(len(sdb.get_scholarship(sid)["professors"]), 0)

        # deletes are logged and remove rows
        self.assertTrue(sdb.delete_funding(fid))
        self.assertTrue(sdb.delete_document(doc))
        self.assertTrue(sdb.delete_deadline(did))
        sch = sdb.get_scholarship(sid)
        self.assertEqual((sch["funding"], sch["documents"], sch["deadlines"]), ([], [], []))
        actions = [h["action"] for h in sch["history"]]
        for action in ("funding_add", "funding_update", "funding_delete", "deadline_add",
                       "deadline_delete", "document_add", "document_toggle", "document_delete",
                       "professor_add", "professor_update", "professor_remove"):
            self.assertIn(action, actions)

    def test_internship_crud(self):
        iid = sdb.create_internship({
            "position": "Research Intern", "organization": "Test Org", "country": "Japan",
            "mode": "remote", "paid": "paid", "pay_text": "JPY 2,400 per working day",
            "amount_value": "2400", "currency": "jpy", "frequency": "daily",
            "deadline_date": "2027-04-15", "deadline_time": "23:59", "deadline_timezone": "JST",
            "official_url": "intern.example.org/apply", "status": "open",
            "verification_status": "unverified"})
        self.assertEqual(iid, "INT-001")
        it = sdb.get_internship(iid)
        self.assertEqual(it["official_url"], "https://intern.example.org/apply")
        self.assertEqual(it["amount_value"], 2400.0)
        changed = sdb.update_internship(iid, {"position": "Senior Research Intern",
                                              "travel_support": "Flights covered",
                                              "status": "open"})
        self.assertIn("position", changed)
        self.assertEqual(sdb.get_internship(iid)["travel_support"], "Flights covered")
        self.assertTrue(sdb.set_internship_archived(iid, True))
        self.assertNotIn(iid, [r["id"] for r in sdb.list_internships()])
        self.assertIn(iid, [r["id"] for r in sdb.list_internships(filters={"archived": "1"})])
        with self.assertRaises(sdb.ValidationError):
            sdb.create_internship({"position": ""})


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.src = _write_synthetic_sources(cls.root)
        cls.dbp = cls.root / "routes.sqlite"
        _create_fresh_db(cls.dbp)
        cls._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.dbp)
        simp.run_import(cls.dbp, cls.src, cls.root / "reports")
        from academiq.dashboard.app import app
        cls.app = app

    @classmethod
    def tearDownClass(cls):
        if cls._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = cls._old_db
        gc.collect()
        shutil.rmtree(cls._tmp.name, ignore_errors=True)

    def _run(self, fn):
        return asyncio.run(fn())

    def test_pages_render_and_use_database(self):
        import httpx
        async def go():
            t = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50001))
            async with httpx.AsyncClient(transport=t, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"}) as c:
                for path in ["/scholarships", "/scholarships?verification=verified&status=open&funding=full",
                             "/scholarships/new", "/scholarships/V01", "/scholarships/GF02",
                             "/scholarship-links", "/internships", "/internships/new", "/internships/GI01",
                             "/deadlines?upcoming=0&track=scholarship",
                             f"/professor/{PROFESSOR_ID}", "/", "/professors", "/applications"]:
                    r = await c.get(path)
                    self.assertEqual(r.status_code, 200, path)
                r = await c.get("/scholarships")
                self.assertIn("Test Scholarship", r.text)
                self.assertIn("Conditional Scholarship", r.text)
                self.assertIn("Source-checked lead", r.text)
                self.assertIn("Unverified lead", r.text)
                # filtering reads SQLite, not files
                r = await c.get("/scholarships?verification=verified")
                self.assertIn("Test Scholarship", r.text)
                self.assertNotIn("Conditional Scholarship", r.text)
                r = await c.get("/scholarship-links")
                self.assertIn("Ada Lovelace 0001", r.text)
                self.assertIn("Test Scholarship", r.text)
                r = await c.get("/deadlines?upcoming=0&track=scholarship")
                self.assertIn("Test University", r.text)
                # old CSV is not read by the page: break the CSV and check links still render
                csv_path = self.src / "professor-outreach/exports/Programme_Supervisor_Links.csv"
                csv_path.write_text("link_id\n1\n", encoding="utf-8")
                r = await c.get("/scholarship-links")
                self.assertIn("Ada Lovelace 0001", r.text)
        self._run(go)

    def test_edit_workflow_and_persistence(self):
        import httpx
        async def go():
            t = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50002))
            async with httpx.AsyncClient(transport=t, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"}) as c:
                # create
                r = await c.post("/scholarships/create", data={
                    "name": "Form Created Scholarship", "university": "Form University",
                    "country": "Netherlands", "degree_level": "master",
                    "funding_level": "full", "funding_category": "government",
                    "eligibility_status": "likely", "verification_status": "unverified",
                    "application_status": "open", "source_evidence": "official page to verify",
                }, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                sid = r.headers["location"].split("/scholarships/")[1].split("?")[0]
                # validation error re-renders with message and keeps values
                r = await c.post(f"/scholarships/{sid}/update", data={
                    "name": "Form Created Scholarship", "official_url": "not a url"}, follow_redirects=False)
                self.assertEqual(r.status_code, 400)
                self.assertIn("not a valid URL", r.text)
                # edit
                r = await c.post(f"/scholarships/{sid}/update", data={
                    "name": "Form Renamed Scholarship", "country": "Netherlands",
                    "application_status": "in_progress", "source_evidence": "official page checked",
                }, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                # funding add
                r = await c.post(f"/scholarships/{sid}/funding/add", data={
                    "component_type": "stipend", "description": "Monthly stipend",
                    "amount_text": "EUR 1,200/month", "amount_value": "1200", "currency": "EUR",
                    "frequency": "monthly", "guaranteed": "1"}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                # deadline add
                r = await c.post(f"/scholarships/{sid}/deadlines/add", data={
                    "deadline_type": "Scholarship application", "deadline_date": "2027-05-01",
                    "deadline_time": "23:59", "deadline_timezone": "CET",
                    "deadline_date_confidence": "confirmed", "description": "Added in test"},
                    follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                # document add + toggle
                r = await c.post(f"/scholarships/{sid}/documents/add", data={
                    "name": "Motivation letter", "notes": "draft"}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                doc = sdb.get_scholarship(sid)["documents"][0]
                r = await c.post(f"/documents/{doc['id']}/toggle", follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                r = await c.post(f"/documents/{doc['id']}/update", data={
                    "name": "Motivation letter", "submission_status": "ready",
                    "notes": "final version"}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                # professor link add
                r = await c.post(f"/scholarships/{sid}/professors/add", data={
                    "professor_id": PROFESSOR2_ID, "fit_explanation": "Manual match",
                    "research_areas": "Algorithms", "evidence": "",
                    "supervision_status": "unconfirmed", "match_confidence": "manual"},
                    follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                # detail page shows saved data
                r = await c.get(f"/scholarships/{sid}")
                self.assertEqual(r.status_code, 200)
                self.assertIn("Form Renamed Scholarship", r.text)
                self.assertIn("Monthly stipend", r.text)
                self.assertIn("2027-05-01", r.text)
                self.assertIn("Motivation letter", r.text)
                self.assertIn("Alan Turing 0001", r.text)
                # internship create/update via routes
                r = await c.post("/internships/create", data={
                    "position": "Route Intern", "organization": "Route Org", "mode": "hybrid",
                    "paid": "paid", "pay_text": "EUR 900/month", "deadline_date": "2027-06-01",
                    "status": "open", "verification_status": "unverified"}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                iid = r.headers["location"].split("/internships/")[1].split("?")[0]
                r = await c.post(f"/internships/{iid}/update", data={
                    "position": "Route Intern Updated", "organization": "Route Org",
                    "mode": "remote", "paid": "paid", "pay_text": "EUR 900/month",
                    "deadline_date": "2027-06-01", "status": "open",
                    "verification_status": "source_checked"}, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                r = await c.get(f"/internships/{iid}")
                self.assertIn("Route Intern Updated", r.text)
                # export from dashboard
                r = await c.post("/scholarships/export", follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                self.assertIn("exported=", r.headers["location"])
                # archive through route
                r = await c.post(f"/scholarships/{sid}/archive", data={"archived": "1", "next": "/scholarships"},
                                 follow_redirects=False)
                self.assertEqual(r.status_code, 303)
        self._run(go)
        # verify persisted through new SQLite connections and match export
        conn = sqlite3.connect(str(self.dbp))
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM scholarships WHERE name='Form Renamed Scholarship'").fetchone())
        self.assertEqual(row["application_status"], "in_progress")
        self.assertEqual(row["archived"], 1)
        self.assertEqual(conn.execute("SELECT completed FROM scholarship_documents WHERE scholarship_id=?", (row["id"],)).fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT deadline_date FROM program_deadlines WHERE scholarship_id=?", (row["id"],)).fetchone()[0], "2027-05-01")
        self.assertEqual(conn.execute("SELECT amount_value FROM scholarship_funding WHERE scholarship_id=?", (row["id"],)).fetchone()[0], 1200.0)
        conn.close()
        exports = self.root / "exports"
        manifest = sexp.export_all(self.dbp, exports)
        data = json.loads((exports / "funding_database.json").read_text(encoding="utf-8"))
        exported = next(s for s in data["scholarships"] if s["id"] == row["id"])
        self.assertEqual(exported["name"], "Form Renamed Scholarship")
        self.assertEqual(exported["deadlines"][0]["deadline_date"], "2027-05-01")
        self.assertEqual(exported["documents"][0]["completed"], 1)
        self.assertEqual(exported["funding"][0]["amount_value"], 1200.0)
        self.assertEqual(exported["professors"][0]["professor_id"], PROFESSOR2_ID)
        self.assertTrue(Path(manifest["files"]["xlsx"]).is_file())

    def test_localhost_only_and_bad_ids(self):
        import httpx
        async def go():
            remote = httpx.ASGITransport(app=self.app, client=("203.0.113.9", 50003))
            async with httpx.AsyncClient(transport=remote, base_url="http://127.0.0.1") as c:
                r = await c.get("/scholarships")
                self.assertEqual(r.status_code, 403)
                r = await c.post("/scholarships/create", data={"name": "Blocked"})
                self.assertEqual(r.status_code, 403)
                r = await c.get("/internships")
                self.assertEqual(r.status_code, 403)
            local = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50004))
            async with httpx.AsyncClient(transport=local, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"}) as c:
                r = await c.get("/scholarships/DOES-NOT-EXIST")
                self.assertEqual(r.status_code, 404)
                r = await c.get("/internships/DOES-NOT-EXIST")
                self.assertEqual(r.status_code, 404)
                r = await c.post("/documents/999999/toggle")
                self.assertEqual(r.status_code, 404)
        self._run(go)


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        src = _write_synthetic_sources(cls.root)
        cls.dbp = cls.root / "export.sqlite"
        _create_fresh_db(cls.dbp)
        cls._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(cls.dbp)
        simp.run_import(cls.dbp, src, cls.root / "reports")
        # make one database change after import; exports must reflect SQLite state
        sdb.update_scholarship("V01", {"notes": "export freshness check"})
        cls.out = cls.root / "out"
        cls.manifest = sexp.export_all(cls.dbp, cls.out)

    @classmethod
    def tearDownClass(cls):
        if cls._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = cls._old_db
        gc.collect()
        shutil.rmtree(cls._tmp.name, ignore_errors=True)

    def test_csv_exports_parse_and_match_database(self):
        with (self.out / "scholarships.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["snapshot_type"], sexp.SNAPSHOT_FLAG)
        self.assertTrue(rows[0]["generated_at"])
        v01 = next(r for r in rows if r["id"] == "V01")
        self.assertEqual(v01["notes"], "export freshness check")
        with (self.out / "deadlines.csv").open(encoding="utf-8-sig", newline="") as f:
            dl = list(csv.DictReader(f))
        self.assertTrue(any(r["scholarship_id"] == "V01" and r["deadline_date"] == "2027-01-04" for r in dl))
        self.assertTrue(any(r["deadline_timezone"] == "Europe/Paris" for r in dl))
        with (self.out / "documents.csv").open(encoding="utf-8-sig", newline="") as f:
            docs = list(csv.DictReader(f))
        self.assertTrue(any(r["name"] == "CV" and r["completed"] == "1" for r in docs))
        with (self.out / "professor_matches.csv").open(encoding="utf-8-sig", newline="") as f:
            links = list(csv.DictReader(f))
        self.assertTrue(any(r["professor_id"] == PROFESSOR_ID and r["scholarship_id"] == "V01" for r in links))
        with (self.out / "funding_components.csv").open(encoding="utf-8-sig", newline="") as f:
            comps = list(csv.DictReader(f))
        self.assertTrue(any(r["component_type"] == "tuition" and r["scholarship_name"] == "Test Scholarship" for r in comps))
        with (self.out / "internships.csv").open(encoding="utf-8-sig", newline="") as f:
            ints = list(csv.DictReader(f))
        self.assertEqual(len(ints), 3)
        self.assertTrue(any(r["mode"] == "remote" for r in ints))

    def test_json_export_valid_and_relational(self):
        data = json.loads((self.out / "funding_database.json").read_text(encoding="utf-8"))
        self.assertEqual(data["metadata"]["snapshot"], sexp.SNAPSHOT_FLAG)
        self.assertIn("generated_at", data["metadata"])
        self.assertEqual(data["metadata"]["counts"]["scholarships"], 5)
        v01 = next(s for s in data["scholarships"] if s["id"] == "V01")
        self.assertEqual(len(v01["deadlines"]), 2)
        self.assertGreaterEqual(len(v01["documents"]), 4)
        self.assertEqual(len(v01["professors"]), 1)
        self.assertEqual(v01["professors"][0]["professor_id"], PROFESSOR_ID)
        self.assertEqual(v01["notes"], "export freshness check")
        self.assertEqual(len(data["internships"]), 3)
        self.assertTrue(any(h["entity_id"] == "V01" for h in data["history"]))

    def test_xlsx_export_opens_and_has_sheets(self):
        path = self.out / "funding_database.xlsx"
        self.assertTrue(path.is_file() and path.stat().st_size > 1000)
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("[Content_Types].xml", names)
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            sheet_names = [s.attrib["name"] for s in wb.findall(".//m:sheet", ns)]
            self.assertEqual(sheet_names, ["Scholarships", "Funding_Components", "Deadlines",
                                           "Documents", "Professor_Matches", "Internships",
                                           "History", "Imports", "Export_Info"])
            # every sheet XML parses and contains expected values
            for i in range(1, len(sheet_names) + 1):
                ET.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
            sheet1 = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("export freshness check", sheet1)
            self.assertIn("Test Scholarship", sheet1)
            info = z.read(f"xl/worksheets/sheet{len(sheet_names)}.xml").decode("utf-8")
            self.assertIn("generated_at", info)
            self.assertIn(sexp.SNAPSHOT_FLAG, info)

    def test_markdown_reports_generated_snapshot(self):
        for name in ("funding_database_report.md", "deadlines_report.md",
                     "document_tracker_report.md", "professor_matches_report.md",
                     "internships_report.md"):
            path = self.out / name
            self.assertTrue(path.is_file(), name)
            text = path.read_text(encoding="utf-8")
            self.assertIn(sexp.SNAPSHOT_FLAG, text)
            self.assertIn("Generated:", text)
        self.assertIn("Test Scholarship", (self.out / "funding_database_report.md").read_text(encoding="utf-8"))
        self.assertIn("- [x] CV", (self.out / "document_tracker_report.md").read_text(encoding="utf-8"))
        self.assertIn("Ada Lovelace 0001", (self.out / "professor_matches_report.md").read_text(encoding="utf-8"))
        manifest = json.loads((self.out / "export_manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["files"]["json"].endswith("funding_database.json"))
        # original sources untouched
        self.assertTrue((self.root / "research/scholarships-2027/build_deliverables.py").is_file())


if __name__ == "__main__":
    unittest.main()
