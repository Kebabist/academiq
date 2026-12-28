"""P1 importer regression tests.

Covers multi-date deadlines, GI05 second cohort, C22 undated deadline text,
changed-source conflicts, tracker checkbox propagation, and single-transaction
imports. Every test uses an isolated temporary database and source copy.
"""
from __future__ import annotations

import csv
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from academiq import migrations, schema
from academiq import scholarships_import as simp

MASTER_KEYS = [
    "id", "country", "university", "faculty", "programme", "scholarship", "administrator",
    "fclass", "iran", "status", "opens", "deadline", "start", "tuition", "fees", "monthly",
    "annual", "other", "insurance", "travel", "costs", "ce", "gpa", "english", "otherreq",
    "appfee", "portal", "purl", "surl", "evidence", "access", "priority", "confidence",
]


def _write_sources(root: Path) -> Path:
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
    university="Test University", faculty="CS", programme="MSc CS",
    administrator="Admin", opens="2026-11-01", start="Autumn 2027",
    tuition="Tuition covered", fees="Fees covered", monthly="EUR 1,000 per month",
    annual="EUR 12,000 per year", other="", insurance="Included", travel="Airfare",
    costs="Visa", ce="CE accepted", gpa="Strong", english="IELTS 6.5",
    otherreq="CV", appfee="None", portal="https://example.org/apply",
    purl="https://example.org/programme", surl="https://example.org/scholarship",
    access="2026-12-19", confidence="High",
)
VERIFIED = [row(id="V01", country="Finland", scholarship="Test Scholarship",
    fclass="FULLY FUNDED — VERIFIED", iran="CONFIRMED", status="OPEN NOW",
    deadline="2027-01-04 23:59 CET", evidence="Official page.", priority="1", **COMMON)]
CONDITIONAL = [row(id="C22", country="Germany", scholarship="DAAD EPOS",
    fclass="FULLY FUNDED — CONDITIONAL", iran="CONFIRMED", status="UPCOMING — DATE NOT ANNOUNCED",
    deadline="Course-specific; no firm 2027 deadline published; check 2028 intake",
    evidence="Iran is eligible.", priority="C22", **COMMON)]
EXCLUDED = []
''', encoding="utf-8")

    (src / "application-plans" / "DOCUMENT_TRACKER.md").write_text(
        "# Tracker\n\n## V01 TEST SCHOLARSHIP\n"
        "- Deadline: 2027-01-04 23:59 CET.\n"
        "- Status: OPEN.\n"
        "- [ ] Application form\n"
        "- [x] CV\n", encoding="utf-8")

    (src / "Scholarships_2027_Deadlines_Checklist.md").write_text(
        "# Checklist\n\n## 1. Close soon\n"
        "- [ ] **V01 TEST — 2027-01-04 23:59 CET:** Application deadline.\n"
        "- [ ] **C22 DAAD EPOS:** Course-specific; no central firm 2027 deadline published.\n",
        encoding="utf-8")

    with (src / "Glorno_Funding_CS_CE_2026-12-20.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["ID", "Opportunity", "Country", "Funding", "Deadline", "Status",
                    "Iran_Eligibility", "CS_CE_Fit", "Official_URL", "Verification", "Notes"])
        w.writerow(["GF04", "Chalmers — Scholarship", "Sweden", "Full tuition waiver",
                    "Programme 2027-01-15; scholarship window mid-Dec-2027-02-01", "Open now",
                    "Iran on list", "CS", "https://example.org/gf04", "Official checked", "Note"])
        w.writerow(["GF05", "Gothenburg — Scholarship", "Sweden", "Full tuition waiver",
                    "Programme 2027-01-15; scholarship 2027-02-10 to 2027-03-08", "Open now",
                    "All nationalities", "CS", "https://example.org/gf05", "Official checked", "Note"])
        w.writerow(["GF06", "Test — Scholarship", "Sweden", "Tuition waiver",
                    "2027-02-15", "Open now", "All nationalities", "CS",
                    "https://example.org/gf06", "Official checked", "Note"])
        w.writerow(["GF10", "Padua — Scholarship", "Italy", "EUR 8,000/year",
                    "Main round 2026-11-15 passed; second round 2026-12-01 to 2027-03-01",
                    "Near closed / main round passed", "Non-Italian degree", "CS",
                    "https://example.org/gf10", "Official checked", "Note"])

    with (src / "Glorno_Internships_CS_Tech_2026-12-20.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["ID", "Internship", "Organization", "Location", "Mode", "Pay_or_Funding",
                    "Travel_Support", "Eligibility", "Deadline", "Status", "Official_URL",
                    "Verification", "Notes"])
        w.writerow(["GI05", "Japan Internship 2027", "Woven by Toyota", "Japan (Tokyo)",
                    "On-site (no remote)", "Hourly wage", "Flights + accommodation",
                    "Overseas visa route", "Cohort 1: 2027-02-01 23:59 JST; Cohort 2: 2027-04-05",
                    "Open", "https://example.org/gi05", "Official checked", "Note"])
    return src


def _fresh_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


class P1ImporterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pd_p1_")
        self.root = Path(self._tmp.name)
        self.src = _write_sources(self.root)
        self.db = self.root / "copy.sqlite"
        _fresh_db(self.db)
        self.reports = self.root / "reports"
        self.r1 = simp.run_import(self.db, self.src, self.reports)

    def tearDown(self):
        self._tmp.cleanup()

    def _rows(self, sql, params=()):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def test_keeps_all_dates_gi05_second_cohort_and_c22_text(self):
        by_id = {}
        for r in self._rows(
                "SELECT scholarship_id, deadline_date FROM program_deadlines "
                "WHERE scholarship_id IN ('GF04','GF05','GF10') ORDER BY scholarship_id, deadline_date"):
            by_id.setdefault(r["scholarship_id"], []).append(r["deadline_date"])
        self.assertEqual(by_id["GF04"], ["2027-01-15", "2027-02-01"])
        self.assertEqual(by_id["GF05"], ["2027-01-15", "2027-02-10", "2027-03-08"])
        self.assertEqual(by_id["GF10"], ["2026-11-15", "2026-12-01", "2027-03-01"])

        self.assertEqual(self._rows(
            "SELECT COUNT(*) AS n FROM program_deadlines WHERE scholarship_id='C22'")[0]["n"], 0)
        c22 = self._rows("SELECT notes FROM scholarships WHERE id='C22'")[0]["notes"]
        self.assertIn("no firm 2027 deadline published", c22)
        self.assertIn("no central firm 2027 deadline published", c22)

        gi05 = self._rows("SELECT * FROM internships WHERE id='GI05'")[0]
        self.assertEqual((gi05["deadline_date"], gi05["deadline_time"], gi05["deadline_timezone"]),
                         ("2027-02-01", "23:59", "JST"))
        self.assertIn("Cohort 2: 2027-04-05", gi05["deadline_text"])
        self.assertIn("Additional deadline: Cohort 2: 2027-04-05", gi05["notes"])

        r2 = simp.run_import(self.db, self.src, self.reports)
        self.assertEqual(r2["deadlines"]["inserted"], 0)
        self.assertEqual(r2["internships"]["updated"], 0)
        self.assertEqual(self._rows(
            "SELECT notes FROM scholarships WHERE id='C22'")[0]["notes"], c22)

    def test_changed_source_flags_conflict_instead_of_stale_duplicate(self):
        gf = self.src / "Glorno_Funding_CS_CE_2026-12-20.csv"
        with gf.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        for row in rows:
            if row["ID"] == "GF06":
                row["Deadline"] = "2027-02-20"
        with gf.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        tracker = self.src / "application-plans" / "DOCUMENT_TRACKER.md"
        tracker.write_text(tracker.read_text(encoding="utf-8").replace(
            "- Deadline: 2027-01-04 23:59 CET.", "- Deadline: 2027-01-07 23:59 CET."), encoding="utf-8")

        rep = simp.run_import(self.db, self.src, self.reports)
        gf_dates = [r["deadline_date"] for r in self._rows(
            "SELECT deadline_date FROM program_deadlines WHERE scholarship_id='GF06'")]
        self.assertEqual(gf_dates, ["2027-02-15"])
        v01_dates = sorted(r["deadline_date"] for r in self._rows(
            "SELECT deadline_date FROM program_deadlines WHERE scholarship_id='V01'"))
        self.assertEqual(v01_dates, ["2027-01-04"])
        conflicts = {(c["id"], c["field"]) for c in rep["conflicts"]}
        self.assertIn(("GF06", "deadline"), conflicts)
        self.assertIn(("V01", "deadline"), conflicts)
        self.assertEqual(rep["deadlines"]["inserted"], 0)

    def test_tracker_checkbox_updates_existing_documents(self):
        docs = {d["name"]: d for d in self._rows(
            "SELECT * FROM scholarship_documents WHERE scholarship_id='V01'")}
        self.assertEqual((docs["Application form"]["completed"], docs["CV"]["completed"]), (0, 1))

        tracker = self.src / "application-plans" / "DOCUMENT_TRACKER.md"
        text = tracker.read_text(encoding="utf-8")
        text = text.replace("- [ ] Application form", "- [x] Application form", 1)
        text = text.replace("- [x] CV", "- [ ] CV", 1)
        tracker.write_text(text, encoding="utf-8")

        rep = simp.run_import(self.db, self.src, self.reports)
        self.assertEqual(rep["documents"]["updated"], 2)
        docs = {d["name"]: d for d in self._rows(
            "SELECT * FROM scholarship_documents WHERE scholarship_id='V01'")}
        self.assertEqual(docs["Application form"]["completed"], 1)
        self.assertEqual(docs["Application form"]["submission_status"], "ready")
        self.assertTrue(docs["Application form"]["completed_at"])
        self.assertEqual(docs["CV"]["completed"], 0)
        self.assertEqual(docs["CV"]["submission_status"], "not_started")
        self.assertIsNone(docs["CV"]["completed_at"])

        rep2 = simp.run_import(self.db, self.src, self.reports)
        self.assertEqual(rep2["documents"]["updated"], 0)

    def test_import_commits_in_one_transaction_and_rolls_back(self):
        before = {
            "deadlines": self._rows("SELECT COUNT(*) AS n FROM program_deadlines")[0]["n"],
            "imports": self._rows("SELECT COUNT(*) AS n FROM funding_imports")[0]["n"],
            "notes": self._rows("SELECT notes FROM scholarships WHERE id='C22'")[0]["notes"],
        }
        # Change a source row so the import would write before the forced failure.
        gi = self.src / "Glorno_Internships_CS_Tech_2026-12-20.csv"
        gi.write_text(gi.read_text(encoding="utf-8-sig").replace("Hourly wage", "CHANGED WAGE"),
                      encoding="utf-8")
        with mock.patch.object(simp.Importer, "_finalize", side_effect=RuntimeError("forced failure")):
            with self.assertRaises(RuntimeError):
                simp.run_import(self.db, self.src, self.reports)
        after = {
            "deadlines": self._rows("SELECT COUNT(*) AS n FROM program_deadlines")[0]["n"],
            "imports": self._rows("SELECT COUNT(*) AS n FROM funding_imports")[0]["n"],
            "notes": self._rows("SELECT notes FROM scholarships WHERE id='C22'")[0]["notes"],
            "pay": self._rows("SELECT pay_text FROM internships WHERE id='GI05'")[0]["pay_text"],
        }
        self.assertEqual(after["deadlines"], before["deadlines"])
        self.assertEqual(after["imports"], before["imports"])
        self.assertEqual(after["notes"], before["notes"])
        self.assertEqual(after["pay"], "Hourly wage")


if __name__ == "__main__":
    unittest.main()
