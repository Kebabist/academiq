"""TDD regression suite for Academiq follow-up critical remediation (Priorities 1-11)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from academiq import cli, migrations, schema, scholarships_import
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import db, scholarships_db as sdb
from academiq.discovery import normalize as N, service as dservice, store as dstore
from academiq.discovery.connectors.official_pages import OfficialPageConnector
from academiq.profile import load_profile
from academiq.workers import tasks


def _make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class CriticalRemediationTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "rem.sqlite"
        self._old_env = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        conn = _make_db(self.db_path)
        conn.close()

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_env
        self._td.cleanup()

    # --- Priority 1: DB connection lifecycle -------------------------------

    def test_p1_db_connect_closes_on_success_and_exception(self):
        holder = []
        with db.connect() as conn:
            holder.append(conn)
            conn.execute("INSERT INTO config (key, value) VALUES ('k1', 'v1')")
        with self.assertRaises(sqlite3.ProgrammingError):
            holder[0].execute("SELECT 1")

        # Committed before close
        with db.connect() as check:
            self.assertEqual(
                check.execute("SELECT value FROM config WHERE key='k1'").fetchone()[0], "v1"
            )

        # Rollback + close on exception inside transaction
        holder2 = []
        with self.assertRaises(RuntimeError):
            with db.connect() as conn, db.transaction(conn):
                holder2.append(conn)
                conn.execute("INSERT INTO config (key, value) VALUES ('k2', 'v2')")
                raise RuntimeError("boom")
        with self.assertRaises(sqlite3.ProgrammingError):
            holder2[0].execute("SELECT 1")
        with db.connect() as check:
            self.assertIsNone(
                check.execute("SELECT value FROM config WHERE key='k2'").fetchone()
            )

    def test_p1_nested_transaction_does_not_close_outer_connection(self):
        with db.connect() as conn:
            with db.transaction(conn):
                conn.execute("INSERT INTO config (key, value) VALUES ('nested', '1')")
            # Must still be open after inner transaction exits
            row = conn.execute("SELECT value FROM config WHERE key='nested'").fetchone()
            self.assertEqual(row[0], "1")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    # --- Priority 2: Security (safe_href + _application_tbody Alpine XSS) ---

    def test_p2_safe_href_filter_and_write_boundaries(self):
        self.assertEqual(N.safe_href("https://example.org/a?b=1"), "https://example.org/a?b=1")
        self.assertEqual(N.safe_href("http://example.org"), "http://example.org")
        self.assertEqual(N.safe_href("/professors?page=2"), "/professors?page=2")
        self.assertEqual(N.safe_href("mailto:prof@example.org", allow_mailto=True), "mailto:prof@example.org")
        for bad in (
            "javascript:alert(1)",
            "  JaVaScRiPt:alert(1)",
            "java\tscript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "file:///etc/passwd",
            "//evil.example/x",
            r"/\evil.example",
            "https://ok.example\r\nHeader: x",
        ):
            self.assertEqual(N.safe_href(bad), "", f"expected blocked for {bad!r}")

        # Write-boundary validation on discovery edit and application create/update
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute(
            "INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) "
            "VALUES ('ror','university','u-xss','Uni','pending','unknown')"
        )
        conn.commit()
        cid = conn.execute("SELECT id FROM discovery_candidates").fetchone()[0]
        conn.close()
        res = dstore.review_action(self.db_path, cid, "edit", edits={"url": "javascript:alert(1)"})
        self.assertFalse(res["ok"])

        with self.assertRaises(ValueError):
            db.create_application("Bad App", url="javascript:alert(1)")

    def test_p2_application_tbody_no_inline_js_quote_breakout_and_safe_href(self):
        app_id = db.create_application("Test'App", url="https://example.org/apply", semester="Fall'27")
        conn = _make_db(self.db_path)
        conn.execute("UPDATE applications SET url = ? WHERE id = ?", ("javascript:alert(1)", app_id))
        conn.commit()
        conn.close()
        client = TestClient(dashboard_app.app)
        resp = client.get("/applications")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('href="javascript:', resp.text)
        self.assertNotIn("$store.appOpen.toggle('", resp.text)
        self.assertNotIn("semester: 'Fall", resp.text)

    # --- Priority 3: Aggregation & ranking ---------------------------------

    def test_p3_aggregation_oracles_empty_and_populated(self):
        empty_pipe = db.get_pipeline_stats()
        self.assertEqual(empty_pipe["phd_hard_excluded"], 0)
        self.assertEqual(empty_pipe["masters_hard_excluded"], 0)
        self.assertEqual(empty_pipe["hard_excluded_distinct"], 0)
        self.assertEqual(empty_pipe["pending_task_count"], 0)

        tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
        conn = _make_db(self.db_path)
        conn.execute(
            "INSERT INTO professors (id, professor, university, location_country, status, stage, "
            "phd_hard_exclude, masters_hard_exclude, phd_recommendation, final_score_phd, "
            "masters_recommendation, final_score_masters) "
            "VALUES ('p1','Dual Excl','MIT','United States','not_contacted','deep_reviewed',1,1,'MUST APPLY',9,'GOOD FIT',8)"
        )
        conn.execute(
            "INSERT INTO professors (id, professor, university, location_country, status, stage, "
            "phd_recommendation, final_score_phd) "
            "VALUES ('p2','Null Status','M.I.T.','United States',NULL,'triaged','MUST APPLY',10)"
        )
        conn.execute(
            "INSERT INTO professors (id, professor, university, location_country, status, stage, "
            "phd_recommendation, final_score_phd, masters_recommendation, final_score_masters) "
            "VALUES ('p3','Solo Ten','ETH','Switzerland','not_contacted','deep_reviewed','GOOD FIT',10,NULL,NULL)"
        )
        conn.execute(
            "INSERT INTO professors (id, professor, university, location_country, status, stage, "
            "phd_recommendation, final_score_phd, masters_recommendation, final_score_masters) "
            "VALUES ('p4','Pair Eight Seven','EPFL','Switzerland','not_contacted','deep_reviewed','GOOD FIT',8,'GOOD FIT',7)"
        )
        conn.execute("INSERT INTO agent_tasks (professor_id, task_type, status) VALUES ('p1','fetch_papers','pending')")
        conn.execute("INSERT INTO agent_tasks (professor_id, task_type, status) VALUES ('p1','draft_email','pending')")
        conn.execute("INSERT INTO university_tiers (normalized_name, display_name, tier) VALUES ('mit','MIT','S')")
        conn.execute("INSERT INTO university_programs (id, university, location_country, track, program_name) VALUES ('up1','MIT','United States','phd','PhD')")
        conn.execute("INSERT INTO university_programs (id, university, location_country, track, program_name) VALUES ('up2','M.I.T.','United States','masters','MSc')")
        conn.execute("INSERT INTO applications (id, name, status, program_id) VALUES ('a1','A1','submitted','up1')")
        conn.execute("INSERT INTO applications (id, name, status, program_id) VALUES ('a2','A2','submitted','up2')")
        conn.execute("INSERT INTO program_deadlines (university_program_id, deadline_type, deadline_date) VALUES ('up1','application',?)", (tomorrow,))
        conn.execute("INSERT INTO scholarships (id, name, archived, application_status) VALUES ('SCH-1','S1',0,'open')")
        conn.execute("INSERT INTO program_deadlines (university_program_id, scholarship_id, deadline_type, deadline_date) VALUES ('up1','SCH-1','application',?)", (tomorrow,))
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','r1','U1','pending','unknown')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','r2','U2','duplicate','unknown')")
        conn.execute("INSERT INTO discovery_claims (candidate_id, field_name, claim_text, verification_status) VALUES (1,'name','ok','unverified')")
        conn.execute("INSERT INTO discovery_claims (candidate_id, field_name, claim_text, verification_status) VALUES (2,'name','dup','unverified')")
        conn.commit()
        dcs = dstore.candidate_stats(conn)
        conn.close()

        st = db.get_stats()
        self.assertEqual(st["total"], 4)
        self.assertEqual(st["not_contacted"], 3)
        self.assertEqual(st["unknown_status"], 1)
        self.assertIn("unknown", st["status_breakdown"])
        self.assertNotIn(None, st["status_breakdown"])

        pst = db.get_pipeline_stats()
        self.assertEqual(pst["hard_excluded_distinct"], 1)
        self.assertEqual(pst["pending_task_count"], 2)
        self.assertEqual(pst["pending_tasks"], 1)

        tb = db.get_tier_board()
        mit_applied = [u["applied"] for u in tb["S"] if u["normalized_name"] == "mit"]
        self.assertEqual(mit_applied, [2])

        oa = db.get_open_applications(limit=10, include_hidden=True)
        tmr_days = {r["kind"]: r["days_left"] for r in oa if r["closes_on"] == tomorrow}
        self.assertEqual(tmr_days, {"program": 1, "scholarship": 1})

        sl = [r["id"] for r in db.get_shortlist(track="both", min_score=7, include_hidden=True)]
        # p3 (10, NULL) must rank above p4 (8, 7) within GOOD FIT tier
        self.assertLess(sl.index("p3"), sl.index("p4"))

        self.assertEqual(dcs["needs_verification_active"], 1)
        self.assertEqual(dcs["needs_verification"], 2)

        client = TestClient(dashboard_app.app)
        phtml = client.get("/pipeline-stats").text
        self.assertIn("pending/in-progress tasks", phtml)
        self.assertIn("1 professor(s)", phtml)

    # --- Priority 4: Concurrency & bulk review -----------------------------

    def test_p4_scholarship_optimistic_concurrency_blocks_lost_update(self):
        sid = sdb.create_scholarship({"name": "Race Sch", "country": "Germany"})
        conn = _make_db(self.db_path)
        raw_sch = dict(conn.execute("SELECT * FROM scholarships WHERE id=?", (sid,)).fetchone())
        conn.close()
        ver = sdb._row_version(raw_sch)
        results = []
        barrier = threading.Barrier(2)

        def worker(note_val):
            barrier.wait()
            try:
                sdb.update_scholarship(sid, {"notes": note_val}, expected_version=ver)
                results.append(("ok", note_val))
            except sdb.ValidationError as exc:
                results.append(("conflict", str(exc)))

        t1 = threading.Thread(target=worker, args=("edit-A",))
        t2 = threading.Thread(target=worker, args=("edit-B",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(sum(1 for kind, _ in results if kind == "ok"), 1)
        self.assertEqual(sum(1 for kind, _ in results if kind == "conflict"), 1)

    def test_p4_bulk_review_deduplicates_and_reports_counts(self):
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','b1','B1','pending','unknown')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','b2','B2','pending','unknown')")
        conn.commit()
        ids = [r[0] for r in conn.execute("SELECT id FROM discovery_candidates ORDER BY id").fetchall()]
        conn.close()
        res = dstore.bulk_review_action(self.db_path, [ids[0], ids[0], ids[1], 999999], "reject", note="dup-check")
        self.assertEqual(res["succeeded"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["skipped_duplicates"], 1)

    # --- Priority 5: Discovery ETag / cache reliability --------------------

    def test_p5_failed_staging_does_not_commit_etag_and_track_change_bypasses_304(self):
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute(
            "INSERT OR REPLACE INTO discovery_sources (id, organization, connector, enabled, config_json) "
            "VALUES ('manual','Manual Test','official_page',1,?)",
            (json.dumps({"urls": ["https://uni.example/programmes"], "respect_robots": False}),),
        )
        conn.commit()
        conn.close()

        class FakePageConnector(OfficialPageConnector):
            pass

        html = b'<html><body><a href="https://uni.example/msc-ai">MSc Artificial Intelligence Programme</a></body></html>'
        from academiq.discovery import http as dhttp

        def fake_get_ok(url, **kw):
            return dhttp.HttpResponse(200, url, {"etag": '"v1"', "content-type": "text/html"}, html)

        # Fail staging -> ETag MUST NOT be committed
        with mock.patch("academiq.discovery.store.stage_candidate", side_effect=RuntimeError("db fail")):
            r_fail = dservice.run_source(self.db_path, "manual", tracks=("masters",), http_get=fake_get_ok)
        self.assertEqual(r_fail["status"], "failed")
        conn = dstore.connect(self.db_path)
        self.assertEqual(dstore.document_cache(conn, "manual"), {})
        conn.close()

        # Succeed with masters -> ETag committed
        r_ok = dservice.run_source(self.db_path, "manual", tracks=("masters",), http_get=fake_get_ok)
        self.assertEqual(r_ok["status"], "completed")
        conn = dstore.connect(self.db_path)
        self.assertIn("https://uni.example/programmes", dstore.document_cache(conn, "manual"))
        conn.close()

        # Change tracks to phd -> MUST NOT send If-None-Match from masters run
        seen_etags = []
        def fake_get_check(url, **kw):
            seen_etags.append(kw.get("etag"))
            return dhttp.HttpResponse(200, url, {"etag": '"v1"', "content-type": "text/html"}, html)

        dservice.run_source(self.db_path, "manual", tracks=("phd",), http_get=fake_get_check)
        self.assertEqual(seen_etags, [None])

        # 304 must NOT refresh fetched_at of previous changed=1 row
        conn = dstore.connect(self.db_path)
        conn.execute("UPDATE discovery_source_documents SET fetched_at='2020-01-01T00:00:00Z' WHERE source_id='manual'")
        conn.commit()
        dstore.record_document(conn, "manual", {"url": "https://uni.example/programmes", "status_code": 304, "etag": '"v1"', "changed": 0})
        old_row = conn.execute("SELECT fetched_at FROM discovery_source_documents WHERE source_id='manual' AND changed=1").fetchone()
        self.assertEqual(old_row["fetched_at"], "2020-01-01T00:00:00Z")
        conn.close()

    # --- Priority 6: Worker progress & idempotency -------------------------

    def test_p6_worker_batch_size_validation_and_atomic_fetch_and_draft_idempotency(self):
        conn = _make_db(self.db_path)
        with self.assertRaises(ValueError):
            tasks.claim_pending_tasks(conn, -1)
        with self.assertRaises(ValueError):
            tasks.claim_pending_tasks(conn, 0)
        conn.execute("INSERT INTO professors (id, professor, university, email) VALUES ('p-w','Ada Lovelace','MIT','ada@mit.edu')")
        conn.execute("INSERT INTO paper_recommendations (professor_id, title, venue, year, rank) VALUES ('p-w','Paper 1','NeurIPS',2025,1)")
        tid = conn.execute(
            "INSERT INTO agent_tasks (professor_id, task_type, status, requested_at, started_at, result_payload) "
            "VALUES ('p-w','draft_email','in_progress','2026-12-26T00:00:00Z','2026-12-26T00:00:00Z',?)",
            (json.dumps({"gmail_saved": True, "gmail_draft_id": "draft-123"}),),
        ).lastrowid
        conn.commit()

        # Already saved draft must NOT call gmail_client.create_draft again
        task_row = dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (tid,)).fetchone())
        with mock.patch("academiq.workers.tasks.gmail_client.create_draft") as m_create:
            tasks.process_draft_email(conn, task_row, load_profile(), mock.MagicMock())
            m_create.assert_not_called()
        conn.close()

    # --- Priority 7: Manual edits & import integrity -----------------------

    def test_p7_import_respects_manually_edited_docs_funding_and_links(self):
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor) VALUES ('p-ed','Ada')")
        conn.execute(
            "INSERT INTO scholarships (id, name, manually_edited) VALUES ('V01','Sch',1)"
        )
        conn.execute(
            "INSERT INTO scholarship_documents (scholarship_id, name, completed, submission_status) "
            "VALUES ('V01','Official Transcript',1,'ready')"
        )
        conn.execute(
            "INSERT INTO scholarship_professors (scholarship_id, professor_id, fit_explanation, match_confidence) "
            "VALUES ('V01','p-ed','manual note','institution_match')"
        )
        conn.commit()

        imp = scholarships_import.Importer(self.db_path, self.td)
        imp._add_document_if_missing(conn, "V01", "Official Transcript", completed=False, update_existing=True, manual_edit=True)
        imp._add_funding_if_missing(conn, "V01", {"component_type": "stipend", "source_field": "monthly", "description": "auto"}, manual_edit=True)
        imp._add_link_if_missing(conn, "V01", "p-ed", fit_explanation="auto", match_confidence="scored_plan", manual_edit=True)
        conn.commit()

        doc = conn.execute("SELECT completed FROM scholarship_documents WHERE scholarship_id='V01'").fetchone()
        fund_cnt = conn.execute("SELECT COUNT(*) FROM scholarship_funding WHERE scholarship_id='V01'").fetchone()[0]
        link = conn.execute("SELECT fit_explanation FROM scholarship_professors WHERE scholarship_id='V01'").fetchone()
        conn.close()
        self.assertEqual(doc[0], 1)
        self.assertEqual(fund_cnt, 0)
        self.assertEqual(link[0], "manual note")

        # Distinct degree documents must not collide in _doc_matches
        self.assertFalse(scholarships_import._doc_matches("Official Transcript Bachelor Degree", "Official Transcript Master Degree"))

    def test_p7_import_links_and_cross_day_idempotency(self):
        # Cross-day re-import with identical content must not bump access_date/updated_at
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor) VALUES ('p-lnk','Ada')")
        conn.execute(
            "INSERT INTO scholarships (id, name, university, country, manually_edited, access_date, last_verified_date, updated_at) "
            "VALUES ('V02','Stable Sch','Uni','Germany',0,'2026-12-01','2026-12-01','2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO internships (id, position, organization, manually_edited, access_date, updated_at) "
            "VALUES ('GI99','Stable Intern','Org',0,'2026-12-01','2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO scholarships (id, name, manually_edited) VALUES ('V03','Manual Link Sch',1)"
        )
        conn.execute(
            "INSERT INTO scholarship_professors (scholarship_id, professor_id, fit_explanation, match_confidence) "
            "VALUES ('V03','p-lnk','human link','institution_match')"
        )
        conn.commit()
        conn.close()

        plans_dir = self.td / "application-plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        (plans_dir / "V03_plan.md").write_text(
            "# V03\n\n## Scored professor matches\n- **Ada** — score 9/10, MUST APPLY. auto fit.\n",
            encoding="utf-8",
        )
        imp = scholarships_import.Importer(self.db_path, self.td)
        imp.today = "2026-12-26"
        imp.now = "2026-12-26T12:00:00Z"
        conn = _make_db(self.db_path)
        imp._upsert_scholarship(conn, {
            "id": "V02", "name": "Stable Sch", "university": "Uni", "country": "Germany",
            "access_date": "2026-12-26", "last_verified_date": "2026-12-26",
        })
        imp._upsert_internship(conn, {
            "id": "GI99", "position": "Stable Intern", "organization": "Org",
            "access_date": "2026-12-26",
        })
        imp._import_links(conn)
        conn.commit()
        sch_v02 = conn.execute("SELECT updated_at, access_date FROM scholarships WHERE id='V02'").fetchone()
        int_99 = conn.execute("SELECT updated_at, access_date FROM internships WHERE id='GI99'").fetchone()
        link_v03 = conn.execute("SELECT fit_explanation, match_confidence FROM scholarship_professors WHERE scholarship_id='V03'").fetchone()
        conn.close()
        self.assertEqual((sch_v02[0], sch_v02[1]), ("2026-12-01T00:00:00Z", "2026-12-01"))
        self.assertEqual((int_99[0], int_99[1]), ("2026-12-01T00:00:00Z", "2026-12-01"))
        self.assertEqual((link_v03[0], link_v03[1]), ("human link", "institution_match"))

    def test_p4_add_scholarship_professor_concurrent_and_p9_get_applications_tiebreak(self):
        sid = sdb.create_scholarship({"name": "Link Race", "country": "Germany"})
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor) VALUES ('p-race','Grace Hopper')")
        conn.execute(
            "INSERT INTO applications (id, name, status, updated_at) VALUES ('app-b','B','preparing_application','2026-12-26T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO applications (id, name, status, updated_at) VALUES ('app-a','A','preparing_application','2026-12-26T10:00:00Z')"
        )
        conn.commit()
        conn.close()
        outcomes = []
        barrier = threading.Barrier(2)

        def add_once():
            barrier.wait()
            try:
                sdb.add_scholarship_professor(sid, {"professor_id": "p-race"})
                outcomes.append("ok")
            except sdb.ValidationError:
                outcomes.append("dup")

        t1 = threading.Thread(target=add_once)
        t2 = threading.Thread(target=add_once)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(sorted(outcomes), ["dup", "ok"])
        self.assertEqual([a["id"] for a in db.get_applications()], ["app-a", "app-b"])

    def test_p6_process_fetch_papers_rolls_back_atomically_on_mark_done_failure(self):
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor, university) VALUES ('p-at','Alan Turing','Cambridge')")
        tid = conn.execute(
            "INSERT INTO agent_tasks (professor_id, task_type, status, requested_at, started_at) "
            "VALUES ('p-at','fetch_papers','in_progress','2026-12-26T00:00:00Z','2026-12-26T00:00:00Z')"
        ).lastrowid
        conn.commit()
        # Trigger simulates DB failure when updating agent_tasks to 'done'
        conn.execute(
            "CREATE TRIGGER fail_done BEFORE UPDATE OF status ON agent_tasks "
            "WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT, 'simulated done failure'); END"
        )
        conn.commit()
        task_row = dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (tid,)).fetchone())
        sample_papers = [{"title": "On Computable AI", "venue": "NeurIPS", "year": 2026, "dblp_url": "https://dblp.org/rec/1", "ee_url": "", "type": "Conference and Workshop Papers"}]
        with mock.patch("academiq.workers.tasks.fetch_dblp_xml", return_value="<r/>"), \
             mock.patch("academiq.workers.tasks.get_author_name", return_value="Alan Turing"), \
             mock.patch("academiq.workers.tasks.parse_dblp_xml", return_value=sample_papers), \
             mock.patch("academiq.workers.tasks.select_relevant_papers", return_value=sample_papers):
            with self.assertRaises(sqlite3.IntegrityError):
                tasks.process_fetch_papers(conn, task_row, load_profile(), mock.MagicMock())
        rec_cnt = conn.execute("SELECT COUNT(*) FROM paper_recommendations WHERE professor_id='p-at'").fetchone()[0]
        status = conn.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]
        conn.close()
        self.assertEqual(rec_cnt, 0)
        self.assertEqual(status, "in_progress")

    # --- Priority 8: Funding & promotion correctness -----------------------

    def test_p8_glorno_funding_parser_and_unpaid_promotion(self):
        self.assertNotEqual(scholarships_import._funding_level_from_glorno("All admitted students pay tuition"), "full")
        self.assertEqual(scholarships_import._funding_level_from_glorno("No tuition waiver, no stipend"), "unknown")
        self.assertNotEqual(scholarships_import._funding_level_from_glorno("Full scholarship (tuition only; living expenses excluded)"), "full")
        self.assertEqual(scholarships_import._funding_level_from_glorno("Tuition waiver only — plus EUR 500/month stipend"), "partial")

        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute(
            "INSERT OR IGNORE INTO discovery_sources (id, organization, connector, enabled) VALUES ('manual','Manual','official_page',1)"
        )
        rel = N.score_relevance(
            "scholarship",
            "Unpaid fellowship; travel reimbursement and EUR 1,200 per month stipend. Iranian nationals are not eligible. Deadline 2027-03-15.",
            {"degree_track": "phd"},
            citizenship="Iran",
        )
        cand = {
            "source_id": "manual", "entity_type": "scholarship", "external_id": "unp-1",
            "name": "Unpaid Travel Fellowship", "organization": "New Lab U", "university": "New Lab U",
            "country": "Germany", "url": "https://newlab.example/fellowship",
            "summary": "Unpaid fellowship; travel reimbursement. Iranian nationals are not eligible. Deadline 2027-03-15.",
            "payload": {}, "claims": [], "evidence": [], "confidence": 0.7, "degree_track": "phd",
        }
        cid, _ = dstore.stage_candidate(conn, cand, "manual", 1, "2026-12-26", rel, {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None, "match_reason": "new", "duplicate_of": None})
        conn.close()
        res = dstore.review_action(self.db_path, cid, "approve", reviewer="test")
        self.assertTrue(res["ok"], res.get("error"))
        sid = res["candidate"]["promoted_entity_id"]
        conn = _make_db(self.db_path)
        sch = dict(conn.execute("SELECT * FROM scholarships WHERE id=?", (sid,)).fetchone())
        dls = conn.execute("SELECT deadline_type FROM program_deadlines WHERE scholarship_id=?", (sid,)).fetchall()
        conn.close()
        self.assertIn("unpaid", (sch["funding_summary"] or "").lower())
        self.assertIn("not eligible", (sch["eligibility_notes"] or "").lower())
        self.assertTrue(dls)
        self.assertEqual(dls[0][0], "application")

    # --- Priority 9: SQL LIKE escaping, compact JSON, tie-breakers ---------

    def test_p9_like_escaping_and_compact_json_ror_match(self):
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','programme','p1','100% Funded AI Programme','pending','masters')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','programme','p2','1000 Dollar Fee Programme','pending','masters')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','programme','p3','AI_ML Track','pending','masters')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','programme','p4','AIXML Track','pending','masters')")
        conn.execute("INSERT INTO university_programs (id, university, location_country, track, program_name, notes) VALUES ('up-ror','ETH Zurich','Switzerland','university_discovery','ETH Zurich','{\"ror_id\":\"05a28rw58\"}')")
        conn.commit()
        res_pct = [r["name"] for r in dstore.list_candidates(conn, {"search": "100%"})]
        res_und = [r["name"] for r in dstore.list_candidates(conn, {"search": "AI_ML"})]
        dup = dstore.resolve_duplicate(conn, {"entity_type": "university", "name": "Eidgenössische Technische Hochschule", "payload": {"ror_id": "05a28rw58"}}, "ror")
        conn.close()
        self.assertEqual(res_pct, ["100% Funded AI Programme"])
        self.assertEqual(res_und, ["AI_ML Track"])
        self.assertEqual(dup["match_confidence"], "confident")

    # --- Priority 10: CLI scheduler XML & exit codes -----------------------

    def test_p10_windows_scheduler_xml_daily_and_nonzero_exit(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["schtasks", "/Create"] and "/XML" in cmd:
                captured["cmd"] = cmd
                xml_path = Path(cmd[cmd.index("/XML") + 1])
                captured["xml"] = xml_path.read_text(encoding="utf-16")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: The system cannot find the file specified.")

        args = cli.build_parser().parse_args(["discovery", "scheduler", "--db", str(self.db_path), "--interval", "1440", "--apply"])
        buf = io.StringIO()
        with mock.patch.object(cli.sys, "platform", "win32"), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             redirect_stdout(buf):
            cli.cmd_discovery(args)
        self.assertIn("/XML", captured["cmd"])
        self.assertIn("<WorkingDirectory>", captured["xml"])
        self.assertIn("<CalendarTrigger>", captured["xml"])

        # Schedule --interval 0 must exit non-zero
        bad_args = cli.build_parser().parse_args(["discovery", "schedule", "--db", str(self.db_path), "--interval", "0"])
        with self.assertRaises(SystemExit) as cm:
            cli.cmd_discovery(bad_args)
        self.assertNotEqual(cm.exception.code, 0)

    # --- Priority 11: resolve_duplicate cache index matches uncached -------

    def test_p11_resolve_duplicate_index_matches_uncached(self):
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO professors (id, professor, university, orcid, homepage) VALUES ('p1','Alice Smith','MIT','0000-0001-0000-0001','https://mit.edu/alice')")
        conn.execute("INSERT INTO professors (id, professor, university, orcid) VALUES ('p2','Bob Lee','MIT',NULL)")
        conn.execute("INSERT INTO professors (id, professor, university, orcid) VALUES ('p3','Bob Lee','UCLA',NULL)")
        conn.commit()
        idx = dstore.build_dedup_index(conn)
        for cand in (
            {"entity_type": "professor", "name": "Alice Smith", "university": "MIT", "payload": {"orcid": "0000-0001-0000-0001"}},
            {"entity_type": "professor", "name": "Bob Lee", "university": "UCLA", "payload": {}},
            {"entity_type": "professor", "name": "Alice Smith", "university": "MIT", "url": "https://mit.edu/alice", "payload": {"orcid": "0000-0009-0000-0009"}},
        ):
            self.assertEqual(
                dstore.resolve_duplicate(conn, cand, "orcid", dedup_index=idx),
                dstore.resolve_duplicate(conn, cand, "orcid"),
            )
        conn.close()


if __name__ == "__main__":
    unittest.main()
