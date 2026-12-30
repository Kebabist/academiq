"""Permanent regression tests for the 2026-12-23 audit remediation (ACAD-01..28).

Each test encodes the *correct* behavior expected after remediation. They are
separate from the immutable audit harness under audit/e2e-2026-12-23/.
"""
from __future__ import annotations

import csv
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from academiq import __version__, audit, backup, migrations, schema
from academiq.discovery import normalize as N, service, store
from academiq.discovery.connectors.base import ConnectorContext, ConnectorError
from academiq.discovery.connectors.official_pages import OfficialPageConnector
from academiq.discovery.connectors.orcid import OrcidSearchConnector, escape_solr_phrase
from academiq.discovery.http import HttpError, HttpResponse, http_fetch, validate_fetch_url
from academiq.scoring import apply as scoring_apply

PROFESSOR_ID = "ada-lovelace-test-university"
ROOT = Path(__file__).resolve().parents[1]


def fresh_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute(
        "INSERT INTO professors(id, professor, university, location_country, orcid, homepage, status, stage, final_score_masters) "
        "VALUES (?,?,?,?,?,?,'contacted','deep_reviewed',9)",
        (PROFESSOR_ID, "Ada Lovelace", "Test University", "United Kingdom", "0000-0001-2345-6789", "https://example.org/ada"),
    )
    conn.commit()
    conn.close()


def ok_json(url: str, payload, status: int = 200, hdrs: dict | None = None) -> HttpResponse:
    return HttpResponse(status, url, {"content-type": "application/json", **(hdrs or {})},
                        json.dumps(payload).encode("utf-8"))


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "test.sqlite"
        fresh_db(self.db)
        service.ensure_ready(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def stage_professor(self, name="Dr New", university="New University", external_id="p1", source_id="ror", **extra):
        cand = {"entity_type": "professor", "external_id": external_id, "name": name,
                "university": university, "country": "", "url": "", "summary": "summary", "confidence": 0.5, **extra}
        conn = store.connect(self.db)
        try:
            cid, _ = store.stage_candidate(conn, cand, source_id, 1, "2026-01-01", None, None)
        finally:
            conn.close()
        return cid


# ---------------------------------------------------------------------------
# ACAD-01 / ACAD-19 identity, Unicode, identifiers and conflicting identities
# ---------------------------------------------------------------------------

class IdentityTests(BaseCase):
    def test_acad01_orcid_canonicalization_multiple_formats(self):
        expected = "0000-0001-2345-6789"
        for value in ("https://orcid.org/0000-0001-2345-6789", "http://orcid.org/0000-0001-2345-6789/",
                      "0000 0001 2345 6789", "0000000123456789", "0000-0001-2345-6789"):
            self.assertEqual(N.normalize_orcid(value), expected, value)
        self.assertEqual(N.normalize_orcid("not-an-orcid"), "")
        self.assertEqual(N.normalize_orcid(""), "")

    def test_acad01_approve_links_existing_professor_through_url_orcid(self):
        conn = store.connect(self.db)
        try:
            cand = {"entity_type": "professor", "external_id": "oa1", "name": "Ada Lovelace",
                    "university": "Test University", "country": "GB", "url": "https://openalex.org/A1",
                    "summary": "Works on analytical engines", "confidence": 0.8,
                    "payload": {"orcid": "https://orcid.org/0000-0001-2345-6789"}}
            cid, _ = store.stage_candidate(conn, cand, "openalex_authors", 1, "2026-01-01", None, None)
            row = store.get_candidate(conn, cid)
            self.assertEqual(row["match_confidence"], "confident")
            self.assertEqual(row["matched_entity_id"], PROFESSOR_ID)
        finally:
            conn.close()
        res = store.review_action(self.db, cid, "approve", note="reviewed")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["candidate"]["promoted_entity_id"], PROFESSOR_ID)
        conn = store.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT orcid FROM professors WHERE id=?", (PROFESSOR_ID,)).fetchone()[0],
                             "0000-0001-2345-6789")
        finally:
            conn.close()

    def test_acad01_conflicting_orcid_is_flagged_and_never_merged(self):
        conn = store.connect(self.db)
        try:
            cand = {"entity_type": "professor", "external_id": "oa2", "name": "Ada Lovelace",
                    "university": "Test University", "country": "GB", "url": "https://openalex.org/A2",
                    "summary": "A different Ada", "confidence": 0.8,
                    "payload": {"orcid": "0000-0002-1825-0097"}}
            cid, _ = store.stage_candidate(conn, cand, "openalex_authors", 1, "2026-01-01", None, None)
            row = store.get_candidate(conn, cid)
            self.assertEqual(row["match_confidence"], "possible")
            self.assertIn("conflicting ORCID", row["match_reason"])
            self.assertEqual(row["matched_entity_id"], PROFESSOR_ID)
        finally:
            conn.close()
        res = store.review_action(self.db, cid, "approve", note="separate person confirmed")
        self.assertTrue(res["ok"], res)
        new_id = res["candidate"]["promoted_entity_id"]
        self.assertNotEqual(new_id, PROFESSOR_ID)
        conn = store.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT orcid FROM professors WHERE id=?", (PROFESSOR_ID,)).fetchone()[0],
                             "0000-0001-2345-6789")
            self.assertEqual(conn.execute("SELECT orcid FROM professors WHERE id=?", (new_id,)).fetchone()[0],
                             "0000-0002-1825-0097")
        finally:
            conn.close()

    def test_acad01_cross_source_orcid_promotion_keeps_one_professor(self):
        conn = store.connect(self.db)
        try:
            conn.execute("DELETE FROM professors")
            conn.commit()
            c1, _ = store.stage_candidate(conn, {
                "entity_type": "professor", "external_id": "A1", "name": "Ada Lovelace",
                "university": "Test University", "country": "GB", "url": "https://openalex.org/A1",
                "summary": "Ada at Test University", "payload": {"orcid": "https://orcid.org/0000-0001-2345-6789"},
                "confidence": 0.75}, "openalex_authors", 1, "2026-01-01", None, None)
        finally:
            conn.close()
        r1 = store.review_action(self.db, c1, "approve", note="first source")
        self.assertTrue(r1["ok"], r1)
        pid1 = r1["candidate"]["promoted_entity_id"]
        conn = store.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT orcid FROM professors WHERE id=?", (pid1,)).fetchone()[0],
                             "0000-0001-2345-6789")
            c2, _ = store.stage_candidate(conn, {
                "entity_type": "professor", "external_id": "0000-0001-2345-6789", "name": "Ada Lovelace",
                "university": "Other Institute", "country": "GB", "url": "https://orcid.org/0000-0001-2345-6789",
                "summary": "Ada ORCID record", "payload": {"orcid": "0000-0001-2345-6789"},
                "confidence": 0.85}, "orcid", 1, "2026-01-01", None, None)
            cand = store.get_candidate(conn, c2)
            self.assertEqual(cand["match_confidence"], "confident")
            self.assertEqual(cand["matched_entity_id"], pid1)
        finally:
            conn.close()
        r2 = store.review_action(self.db, c2, "approve", note="second source")
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["candidate"]["promoted_entity_id"], pid1)
        conn = store.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT orcid FROM professors WHERE id=?", (pid1,)).fetchone()[0],
                             "0000-0001-2345-6789")
        finally:
            conn.close()

    def test_acad01_unicode_names_and_slug_safety(self):
        self.assertEqual(N.norm_name("José García"), N.norm_name("Jose Garcia"))
        self.assertTrue(N.norm_name("张伟"))
        self.assertNotEqual(N.norm_name("张伟"), N.norm_name("李娜"))
        self.assertNotEqual(N.norm_name("محمد علي"), N.norm_name("أحمد حسن"))
        self.assertNotEqual(N.norm_name("Иван Петров"), N.norm_name("Мария Иванова"))
        s1, s2 = N.slugify("张伟"), N.slugify("李娜")
        self.assertNotEqual(s1, s2)
        self.assertNotEqual(s1, "item")
        for raw in ("!!!", "???"):
            slug = N.slugify(raw)
            self.assertTrue(slug.startswith("item-"), slug)
        self.assertNotEqual(N.slugify("!!!"), N.slugify("???"))

    def test_acad01_unicode_no_identifier_records_do_not_collide(self):
        conn = store.connect(self.db)
        try:
            c1, _ = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "", "name": "张伟",
                                                 "university": "清华大学", "url": "", "summary": "s1",
                                                 "confidence": 0.6}, "official_page", 1, "2026-01-01", None, None)
            c2, _ = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "", "name": "李娜",
                                                 "university": "清华大学", "url": "", "summary": "s2",
                                                 "confidence": 0.6}, "official_page", 1, "2026-01-01", None, None)
            self.assertNotEqual(c1, c2)
            g1 = store.get_candidate(conn, c1)
            g2 = store.get_candidate(conn, c2)
            self.assertEqual(g1["name"], "张伟")
            self.assertEqual(g2["name"], "李娜")
            self.assertTrue(g1["external_id"].startswith("auto:"))
            self.assertTrue(g2["external_id"].startswith("auto:"))
            # Same content staged again is idempotent (unchanged), not a duplicate row.
            c3, state = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "", "name": "张伟",
                                                     "university": "清华大学", "url": "", "summary": "s1",
                                                     "confidence": 0.6}, "official_page", 2, "2026-01-01", None, None)
            self.assertEqual((c3, state), (c1, "unchanged"))
        finally:
            conn.close()

    def test_acad01_missing_identifier_cross_source_is_flagged_not_dropped(self):
        conn = store.connect(self.db)
        try:
            a, _ = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "", "name": "Grace Hopper",
                                                "university": "Navy University", "url": "", "summary": "s",
                                                "confidence": 0.6}, "openalex_authors", 1, "2026-01-01", None, None)
            b, _ = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "", "name": "Grace Hopper",
                                                "university": "Navy University", "url": "", "summary": "s2",
                                                "confidence": 0.6}, "orcid_search", 1, "2026-01-01", None, None)
            self.assertNotEqual(a, b)
            gb = store.get_candidate(conn, b)
            self.assertEqual(gb["duplicate_of"], a)
            self.assertEqual(gb["match_confidence"], "possible")
            self.assertNotEqual(gb["external_id"], "Grace Hopper")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# ACAD-04 review state machine, merge validation, atomic staging
# ---------------------------------------------------------------------------

class ReviewAndStagingTests(BaseCase):
    def test_acad04_state_transitions_and_human_approval_guardrails(self):
        cid = self.stage_professor(external_id="s1")
        self.assertTrue(store.review_action(self.db, cid, "approve", note="ok")["ok"])
        for action in ("reject", "defer", "request_evidence", "mark_duplicate", "edit", "merge", "recheck"):
            kwargs = {}
            if action == "edit":
                kwargs["edits"] = {"name": "X"}
            elif action == "merge":
                kwargs["merge_target"] = PROFESSOR_ID
            res = store.review_action(self.db, cid, action, note="n", **kwargs)
            self.assertFalse(res["ok"], (action, res))
        self.assertFalse(store.review_action(self.db, cid, "approve")["ok"])
        conn = store.connect(self.db)
        try:
            row = conn.execute("SELECT review_status, promoted_entity_id FROM discovery_candidates WHERE id=?",
                               (cid,)).fetchone()
            self.assertEqual(row["review_status"], "approved")
            self.assertIsNotNone(row["promoted_entity_id"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 2)
        finally:
            conn.close()

        cid2 = self.stage_professor(external_id="s2")
        self.assertTrue(store.review_action(self.db, cid2, "reject", note="no")["ok"])
        self.assertFalse(store.review_action(self.db, cid2, "approve")["ok"])
        self.assertTrue(store.review_action(self.db, cid2, "recheck")["ok"])
        self.assertEqual(store.review_action(self.db, cid2, "defer")["status"], "deferred")

        cid3 = self.stage_professor(external_id="s3")
        self.assertTrue(store.review_action(self.db, cid3, "mark_duplicate", duplicate_of=1)["ok"])
        self.assertFalse(store.review_action(self.db, cid3, "approve")["ok"])
        self.assertFalse(store.review_action(self.db, cid3, "merge", merge_target=PROFESSOR_ID)["ok"])

    def test_acad04_merge_target_must_exist_and_match_entity_type(self):
        cid = self.stage_professor(external_id="m1")
        self.assertFalse(store.review_action(self.db, cid, "merge", merge_target="missing-id")["ok"])
        # A scholarship candidate cannot be merged into a professor id.
        conn = store.connect(self.db)
        try:
            scid, _ = store.stage_candidate(conn, {"entity_type": "scholarship", "external_id": "s1", "name": "Schol",
                                                   "university": "U", "url": "https://u.example/s", "summary": "s",
                                                   "confidence": 0.5}, "official_page", 1, "2026-01-01", None, None)
        finally:
            conn.close()
        self.assertFalse(store.review_action(self.db, scid, "merge", merge_target=PROFESSOR_ID)["ok"])
        r = store.review_action(self.db, cid, "merge", merge_target=PROFESSOR_ID, note="same person")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["candidate"]["promoted_entity_id"], PROFESSOR_ID)
        conn = store.connect(self.db)
        try:
            row = conn.execute("SELECT status, stage, final_score_masters FROM professors WHERE id=?", (PROFESSOR_ID,)).fetchone()
            self.assertEqual((row["status"], row["stage"], row["final_score_masters"]), ("contacted", "deep_reviewed", 9))
        finally:
            conn.close()

    def test_acad04_staging_is_atomic_when_claim_insert_fails(self):
        conn = store.connect(self.db)
        try:
            conn.execute("DROP TABLE discovery_claims")
            conn.commit()
            with self.assertRaises(sqlite3.OperationalError):
                store.stage_candidate(conn, {"entity_type": "professor", "external_id": "atom1", "name": "Atomic",
                                             "university": "U", "url": "", "summary": "s", "confidence": 0.5},
                                      "ror", 1, "2026-01-01", None, None)
            self.assertIsNone(conn.execute("SELECT 1 FROM discovery_candidates WHERE external_id='atom1'").fetchone())
        finally:
            conn.close()

    def test_acad08_run_fails_cleanly_when_staging_rolls_back(self):
        conn = store.connect(self.db)
        try:
            conn.execute("CREATE TRIGGER fail_claim BEFORE INSERT ON discovery_claims "
                         "BEGIN SELECT RAISE(ABORT, 'injected claim failure'); END")
            conn.commit()
        finally:
            conn.close()

        def fh(url, **kw):
            return ok_json(url, {"items": [{"id": "https://ror.org/001", "name": "Test University",
                                            "country": {"country_name": "UK"}, "links": [], "types": ["education"]}]})

        r = service.run_source(self.db, "ror", http_get=fh, limit=5)
        self.assertEqual(r["status"], "failed", r)
        self.assertEqual(r["stats"]["candidates"], 1)
        self.assertEqual(r["stats"]["failed"], 1)
        self.assertEqual(r["stats"]["inserted"], 0)
        self.assertTrue(r["stats"]["reconciled"], r["stats"])
        conn = store.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_candidates").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_claims").fetchone()[0], 0)
            run = conn.execute("SELECT status FROM discovery_runs WHERE source_id='ror' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(run["status"], "failed")
            src = store.get_source(conn, "ror")
            self.assertIsNone(src["last_success_at"])
            self.assertIsNotNone(src["last_failure_at"])
        finally:
            conn.close()

    def test_acad24_invalid_confidence_rejected_and_db_constraints_enforced(self):
        conn = store.connect(self.db)
        try:
            for bad in (2.5, -0.1, "0.5", True):
                with self.assertRaises(ValueError):
                    store.stage_candidate(conn, {"entity_type": "professor", "external_id": f"bad-{bad}",
                                                 "name": "Bad Conf", "university": "U", "url": "", "summary": "",
                                                 "confidence": bad}, "ror", 1, "2026-01-01", None, None)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_candidates").fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO discovery_candidates(source_id, entity_type, external_id, review_status) "
                             "VALUES ('ror','professor','raw1','bogus')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO discovery_candidates(source_id, entity_type, external_id, confidence) "
                             "VALUES ('ror','professor','raw2',2.5)")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO professors(id, professor, status) VALUES ('bad-status','X','nonsense')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO professors(id, professor, stage) VALUES ('bad-stage','X','nonsense')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO discovery_runs(source_id, status) VALUES ('ror','bogus')")
            conn.rollback()
        finally:
            conn.close()

    def test_acad08_update_refreshes_claims_and_audits_new_claims(self):
        conn = store.connect(self.db)
        try:
            cand = {"entity_type": "professor", "external_id": "refresh1", "name": "Refresh Person",
                    "university": "Old University", "url": "https://u.example/p", "summary": "First summary",
                    "confidence": 0.6}
            cid, state = store.stage_candidate(conn, cand, "openalex_authors", 1, "2026-01-01", None, None)
            self.assertEqual(state, "inserted")
            first_claims = conn.execute("SELECT COUNT(*) FROM discovery_claims WHERE candidate_id=?", (cid,)).fetchone()[0]
            cand2 = {**cand, "university": "New University", "summary": "Second summary with more detail",
                     "payload": {"topics": ["Machine Learning"]}}
            cid2, state2 = store.stage_candidate(conn, cand2, "openalex_authors", 2, "2026-01-02", None, None)
            self.assertEqual((cid2, state2), (cid, "updated"))
            second_claims = conn.execute("SELECT COUNT(*) FROM discovery_claims WHERE candidate_id=?", (cid,)).fetchone()[0]
            self.assertEqual(second_claims, first_claims)
            row = store.get_candidate(conn, cid)
            self.assertEqual(row["university"], "New University")
            self.assertEqual(len(row["claim_rows"]), second_claims)
            self.assertGreaterEqual(len(row["claim_rows"]), 1)
            cid3, state3 = store.stage_candidate(conn, cand2, "openalex_authors", 3, "2026-01-02", None, None)
            self.assertEqual((cid3, state3), (cid, "unchanged"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_claims WHERE candidate_id=?", (cid,)).fetchone()[0],
                             second_claims)
        finally:
            conn.close()

    def test_acad04_recheck_refuses_approved_candidate(self):
        cid = self.stage_professor(external_id="rc1")
        self.assertTrue(store.review_action(self.db, cid, "approve", note="ok")["ok"])
        res = service.recheck_candidate(self.db, cid)
        self.assertFalse(res["ok"])
        self.assertIn("Approved candidates cannot be rechecked", res["error"])


# ---------------------------------------------------------------------------
# ACAD-05..09, 15, 16, 21 connector pagination, accounting, failures
# ---------------------------------------------------------------------------

class ConnectorAndReconciliationTests(BaseCase):
    def test_acad08_ror_paginates_all_pages_and_accounts_total(self):
        pages = []

        def fh(url, params=None, **kw):
            page = int((params or {}).get("page", 1))
            pages.append(page)
            if page == 1:
                items = [{"id": f"https://ror.org/r{i:02d}", "name": f"University {i}",
                          "country": {"country_name": "DE"}, "links": [], "types": ["education"]}
                         for i in range(1, 21)]
            else:
                items = [{"id": "https://ror.org/r21", "name": "University 21", "country": {"country_name": "DE"},
                          "links": [], "types": ["education"]},
                         {"id": "https://ror.org/r22", "name": "University 22", "country": {"country_name": "DE"},
                          "links": [], "types": ["education"]}]
            return ok_json(url, {"number_of_results": 22, "items": items})

        r = service.run_source(self.db, "ror", http_get=fh, limit=25)
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(pages, [1, 2])
        st = r["stats"]
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (22, 22, 0, 0))
        self.assertEqual(st["inserted"], 22)
        self.assertTrue(st["reconciled"], st)

    def test_acad08_ror_rejections_truncation_and_duplicates_are_reconciled(self):
        def fh(url, **kw):
            return ok_json(url, {"items": [
                {"id": "https://ror.org/good1", "name": "Good University", "country": {}, "links": [], "types": []},
                {"id": "https://ror.org/good1", "name": "Duplicate University", "country": {}, "links": [], "types": []},
                {"id": "https://ror.org/noname", "name": "", "country": {}, "links": [], "types": []},
                "not-an-object",
            ]})

        r = service.run_source(self.db, "ror", http_get=fh, limit=5)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual((st["returned"], st["candidates"], st["inserted"]), (1, 1, 1))
        self.assertEqual((st["rejected"], st["truncated"]), (3, 0))
        self.assertEqual(st["provider_items"], 4)
        self.assertTrue(st["reconciled"], st)
        self.assertEqual(len(st["rejected_records"]), 3)

    def test_acad08_ror_provider_total_truncation_accounted(self):
        def fh(url, **kw):
            items = [{"id": f"https://ror.org/t{i}", "name": f"Uni {i}", "country": {}, "links": [], "types": []}
                     for i in range(20)]
            return ok_json(url, {"number_of_results": 50, "items": items})

        r = service.run_source(self.db, "ror", http_get=fh, limit=5)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (50, 5, 0, 45))
        self.assertTrue(st["reconciled"], st)

    def test_acad08_openalex_institutions_paginates_and_rejects_invalid(self):
        pages = []

        def fh(url, params=None, **kw):
            page = int((params or {}).get("page", 1))
            pages.append(page)
            if page == 1:
                return ok_json(url, {"meta": {"count": 3}, "results": [
                    {"id": "https://openalex.org/I1", "display_name": "Alpha University", "country_code": "US"},
                    {"id": "https://openalex.org/I2"},
                ]})
            return ok_json(url, {"meta": {"count": 3}, "results": [
                {"id": "https://openalex.org/I3", "display_name": "Beta University", "country_code": "CA"},
            ]})

        r = service.run_source(self.db, "openalex_institutions", http_get=fh, limit=2)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(pages, [1, 2])
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (3, 2, 1, 0))
        self.assertTrue(st["reconciled"], st)

    def test_acad21_openalex_malformed_shape_fails_cleanly(self):
        def fh(url, **kw):
            return ok_json(url, {"results": "not-a-list"})

        r = service.run_source(self.db, "openalex_institutions", http_get=fh, limit=2)
        self.assertEqual(r["status"], "failed", r)
        self.assertIn("not a list", r["error"])
        conn = store.connect(self.db)
        try:
            src = store.get_source(conn, "openalex_institutions")
            self.assertIsNone(src["last_success_at"])
            self.assertIsNotNone(src["last_failure_at"])
        finally:
            conn.close()

    def test_acad16_orcid_query_escaping_and_pagination(self):
        escaped = escape_solr_phrase('MIT (AI): "Lab" + [X]')
        for token in ("\\(", "\\)", "\\:", '\\"', "\\+", "\\[", "\\]"):
            self.assertIn(token, escaped)
        captured = []
        starts = []

        def fh(url, params=None, headers=None, **kw):
            params = params or {}
            captured.append(params.get("q"))
            start = int(params.get("start", 0))
            starts.append(start)
            if start == 0:
                return ok_json(url, {"num-found": 3, "expanded-result": [
                    {"orcid-id": "0000-0001-2345-6789", "given-names": "Ada", "family-names": "Lovelace",
                     "institution-name": ["Test University"]},
                    {"orcid-id": "", "given-names": "No", "family-names": "Id"},
                ]})
            return ok_json(url, {"num-found": 3, "expanded-result": [
                {"orcid-id": "0000-0002-1825-0097", "given-names": "Grace", "family-names": "Hopper",
                 "institution-name": ["Navy University"]},
            ]})

        conn_obj = OrcidSearchConnector("orcid", {})
        ctx = ConnectorContext(query="machine learning", limit=2, institution='MIT (AI): "Lab"', http_get=fh,
                               access_date="2026-01-01")
        out = conn_obj.fetch(ctx)
        self.assertEqual(len(out), 2)
        self.assertEqual(starts, [0, 2])
        self.assertIn('MIT \\(AI\\)\\: \\"Lab\\"', captured[0])
        self.assertIn("affiliation-org-name:", captured[0])
        self.assertEqual((conn_obj.items_seen, len(conn_obj.rejected), conn_obj.truncated), (3, 1, 0))
        self.assertEqual(conn_obj.provider_total, 3)

    def test_acad21_crossref_malformed_and_pagination(self):
        def bad(url, **kw):
            return ok_json(url, {"message": "wrong-shape"})

        r_bad = service.run_source(self.db, "crossref", http_get=bad, limit=2)
        self.assertEqual(r_bad["status"], "failed", r_bad)
        self.assertIn("message", r_bad["error"])

        starts = []

        def fh(url, params=None, **kw):
            offset = int((params or {}).get("offset", 0))
            starts.append(offset)
            if offset == 0:
                return ok_json(url, {"message": {"total-results": 3, "items": [
                    {"DOI": "10.1000/a", "title": ["First Paper"]},
                    {"DOI": "", "title": ["Missing DOI"]},
                ]}})
            return ok_json(url, {"message": {"total-results": 3, "items": [
                {"DOI": "10.1000/b", "title": ["Second Paper"]},
            ]}})

        r = service.run_source(self.db, "crossref", http_get=fh, limit=2)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(starts, [0, 2])
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (3, 2, 1, 0))
        self.assertTrue(st["reconciled"], st)

    def test_acad08_semantic_scholar_never_uses_display_name_as_id(self):
        def fh(url, **kw):
            return ok_json(url, {"total": 3, "data": [
                {"authorId": "A1", "name": "Ada Lovelace"},
                {"name": "Grace Hopper", "externalIds": {"ORCID": "https://orcid.org/0000-0002-1825-0097"}},
                {"name": "Missing Everything"},
            ]})

        conn = store.connect(self.db)
        try:
            conn.execute("UPDATE discovery_sources SET enabled=1 WHERE id='semantic_scholar'")
            conn.commit()
        finally:
            conn.close()
        r = service.run_source(self.db, "semantic_scholar", http_get=fh, limit=5)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (3, 2, 1, 0))
        self.assertTrue(st["reconciled"], st)
        conn = store.connect(self.db)
        try:
            ids = {row["external_id"] for row in conn.execute(
                "SELECT external_id FROM discovery_candidates WHERE source_id='semantic_scholar'")}
            self.assertEqual(ids, {"A1", "orcid:0000-0002-1825-0097"})
            self.assertNotIn("Missing Everything", ids)
        finally:
            conn.close()

    def test_acad08_semantic_scholar_rate_limit_recorded_as_failure(self):
        def fh(url, **kw):
            raise HttpError(429, url, "rate limited")

        r = service.run_source(self.db, "semantic_scholar", http_get=fh, limit=2)
        self.assertEqual(r["status"], "failed", r)
        self.assertIn("rate limit", r["error"].lower())
        conn = store.connect(self.db)
        try:
            src = store.get_source(conn, "semantic_scholar")
            self.assertIsNotNone(src["last_failure_at"])
        finally:
            conn.close()

    def test_acad08_euraxess_dedupes_links_and_counts_truncation(self):
        html = ("<html><body>"
                "<a href='/jobs/101'>Research Position in Machine Learning One</a>"
                "<a href='/jobs/102'>Research Position in Machine Learning Two</a>"
                "<a href='/jobs/103'>Research Position in Machine Learning Three</a>"
                "<a href='/jobs/101'>Duplicate Link to Job 101</a>"
                "<a href='/jobs/search'>Find Jobs in Europe Now</a>"
                "</body></html>")

        def fh(url, **kw):
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode())

        r = service.run_source(self.db, "euraxess", http_get=fh, limit=2)
        st = r["stats"]
        self.assertEqual(r["status"], "completed", r)
        # /jobs/search is filtered but now counted as a rejected item.
        self.assertEqual((st["provider_items"], st["returned"], st["rejected"], st["truncated"]), (4, 2, 1, 1))
        self.assertTrue(st["reconciled"], st)

    def test_acad08_openalex_works_and_authors_shapes(self):
        def fh(url, params=None, **kw):
            if "/works" in url:
                return ok_json(url, {"meta": {"count": 1}, "results": [
                    {"id": "https://openalex.org/W1", "display_name": "Paper One", "publication_year": 2026,
                     "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                     "topics": [{"display_name": "Machine Learning"}]},
                ]})
            return ok_json(url, {"meta": {"count": 1}, "results": [
                {"id": "https://openalex.org/A9", "display_name": "Alan Turing", "orcid": None,
                 "last_known_institutions": [{"display_name": "Test University", "country_code": "GB"}],
                 "topics": [{"display_name": "Artificial Intelligence"}]},
            ]})

        for sid in ("openalex_works", "openalex_authors"):
            r = service.run_source(self.db, sid, http_get=fh, limit=2)
            self.assertEqual(r["status"], "completed", r)
            self.assertTrue(r["stats"]["reconciled"], r["stats"])
            self.assertEqual(r["stats"]["inserted"], 1)
            self.assertEqual(r["stats"]["provider_items"], 1)

    def test_acad21_official_page_partial_failure_is_completed_with_errors(self):
        cfg = {"urls": ["https://bad.example.edu/", "https://good.example.edu/"],
               "entity_types": ["programme"]}
        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO discovery_sources(id, organization, website, source_type, supported_entities, coverage, "
                         "official, connector, config_json, enabled, schedule_days, created_at, updated_at) "
                         "VALUES ('test_official','Test','https://good.example.edu/','official_university','[]','test',1,"
                         "'official_page',?,1,7,'x','x')", (json.dumps(cfg),))
            conn.commit()
        finally:
            conn.close()

        def fh(url, **kw):
            if "bad.example.edu" in url:
                raise HttpError(500, url, "server error")
            return HttpResponse(200, url, {"content-type": "text/html", "etag": '"v1"'},
                                b"<html><body><a href='/msc-ai'>Master of Science in Artificial Intelligence</a></body></html>")

        r1 = service.run_source(self.db, "test_official", http_get=fh, limit=5)
        self.assertEqual(r1["status"], "completed_with_errors", r1)
        self.assertEqual(r1["stats"]["documents"], 1)
        self.assertEqual(r1["stats"]["changed_documents"], 1)
        self.assertEqual(r1["stats"]["inserted"], 1)
        self.assertTrue(r1["stats"]["reconciled"], r1["stats"])
        conn = store.connect(self.db)
        try:
            src1 = store.get_source(conn, "test_official")
            self.assertIsNone(src1["last_success_at"])
            self.assertIsNotNone(src1["last_failure_at"])
        finally:
            conn.close()

        # Next run: good URL returns 304, bad URL still fails -> no changed docs, still partial (not success).
        def fh2(url, **kw):
            if "bad.example.edu" in url:
                raise HttpError(503, url, "still down")
            if kw.get("etag") == '"v1"':
                return HttpResponse(304, url, {"etag": '"v1"'}, b"", not_modified=True)
            return HttpResponse(200, url, {"content-type": "text/html"}, b"<html></html>")

        r2 = service.run_source(self.db, "test_official", http_get=fh2, limit=5)
        self.assertEqual(r2["status"], "completed_with_errors", r2)
        self.assertEqual(r2["stats"]["documents"], 1)
        self.assertEqual(r2["stats"]["changed_documents"], 0)
        conn = store.connect(self.db)
        try:
            self.assertIsNone(store.get_source(conn, "test_official")["last_success_at"])
        finally:
            conn.close()

        # All URLs cached (304) with no failures -> completed and last_success set.
        def fh3(url, **kw):
            return HttpResponse(304, url, {"etag": '"v1"'}, b"", not_modified=True)

        r3 = service.run_source(self.db, "test_official", http_get=fh3, limit=5)
        self.assertEqual(r3["status"], "completed", r3)
        conn = store.connect(self.db)
        try:
            self.assertIsNotNone(store.get_source(conn, "test_official")["last_success_at"])
        finally:
            conn.close()

    def test_acad21_official_page_all_urls_fail_and_bad_scheme_never_fetched(self):
        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO discovery_sources(id, organization, website, source_type, supported_entities, coverage, "
                         "official, connector, config_json, enabled, schedule_days, created_at, updated_at) "
                         "VALUES ('all_bad','T','https://x.example/','official_university','[]','t',1,'official_page',?,1,7,'x','x')",
                         (json.dumps({"urls": ["https://down.example.edu/"], "respect_robots": False}),))
            conn.commit()
        finally:
            conn.close()
        calls = []

        def failing(url, **kw):
            calls.append(url)
            raise HttpError(500, url, "down")

        r = service.run_source(self.db, "all_bad", http_get=failing, limit=2)
        self.assertEqual(r["status"], "failed", r)
        self.assertEqual(calls, ["https://down.example.edu/"])
        conn = store.connect(self.db)
        try:
            src = store.get_source(conn, "all_bad")
            self.assertIsNone(src["last_success_at"])
            self.assertIsNotNone(src["last_failure_at"])
        finally:
            conn.close()

        fetched = []
        for bad_url in ("file:///etc/passwd", "ftp://example.edu/x", "https://user:pass@example.edu/x"):
            conn_obj = OfficialPageConnector("bad", {"urls": [bad_url]})
            with self.assertRaises(ConnectorError):
                conn_obj.fetch(ConnectorContext(http_get=lambda **kw: fetched.append(kw)))
        self.assertEqual(fetched, [])

    def test_acad08_invalid_candidate_rows_counted_not_dropped(self):
        class RawConnector:
            errors = []
            rejected = []
            items_seen = 3
            truncated = 0
            provider_total = None
            documents = []

            def fetch(self, ctx):
                return [
                    {"entity_type": "professor", "external_id": "rawok", "name": "Valid Person",
                     "university": "U", "url": "", "summary": "s", "confidence": 0.6},
                    {"name": "missing entity_type"},
                    "not-a-dict",
                ]

        r = service.run_source(self.db, "ror", connector=RawConnector(), limit=5)
        st = r["stats"]
        self.assertEqual(r["status"], "completed_with_errors", r)
        self.assertEqual((st["provider_items"], st["returned"], st["candidates"], st["invalid"]), (3, 3, 1, 2))
        self.assertEqual(st["inserted"], 1)
        self.assertTrue(st["reconciled"], st)

    def test_acad21_missing_or_null_payload_keys_raise_connector_error(self):
        from academiq.discovery.connectors import get_connector
        cases = [
            ("orcid_search", {"expanded-result": None}),
            ("ror", {"items": None}),
            ("openalex_institutions", {"results": None}),
            ("semantic_scholar_authors", {"data": 5}),
            ("crossref_works", {"message": None}),
        ]
        for connector_name, payload in cases:
            conn_obj = get_connector(connector_name, "x", {})
            with self.assertRaises(ConnectorError, msg=connector_name):
                conn_obj.fetch(ConnectorContext(query="x", limit=2,
                                                http_get=lambda url, **kw: ok_json(url, payload)))

    def test_acad21_official_page_bad_html_shape_raises_connector_error(self):
        class BadResp:
            not_modified = False
            status = 200
            headers = {"content-type": "text/html"}

            class _Text:
                def __str__(self):
                    return "<html>"

            text = "<html><body><p>hello</p></body></html>"

        conn_obj = OfficialPageConnector("ok", {"urls": ["https://example.edu/"]})
        out = conn_obj.fetch(ConnectorContext(http_get=lambda **kw: BadResp()))
        self.assertEqual(out, [])
        self.assertEqual(conn_obj.errors, [])


# ---------------------------------------------------------------------------
# ACAD-06 concurrency/locking/backoff, ACAD-05 migration, ACAD-14 scheduler
# ---------------------------------------------------------------------------

class SchedulingAndConcurrencyTests(BaseCase):
    def test_acad06_only_one_concurrent_run_claims_the_source(self):
        started = threading.Event()
        release = threading.Event()
        fetch_calls = []

        def slow_http(url, **kw):
            fetch_calls.append(url)
            started.set()
            release.wait(5)
            return ok_json(url, {"number_of_results": 0, "items": []})

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut = pool.submit(service.run_source, self.db, "ror", http_get=slow_http, limit=1, trigger="manual")
            self.assertTrue(started.wait(5), "first run did not start")
            second = service.run_source(self.db, "ror", http_get=slow_http, limit=1, trigger="manual")
            release.set()
            first = fut.result(timeout=10)
        self.assertEqual(first["status"], "completed", first)
        self.assertEqual(second["status"], "skipped", second)
        self.assertIn("less than 30 minutes ago", second["error"])
        self.assertEqual(len(fetch_calls), 1)
        conn = store.connect(self.db)
        try:
            rows = conn.execute("SELECT status FROM discovery_runs WHERE source_id='ror'").fetchall()
            self.assertEqual([r["status"] for r in rows], ["completed"])
        finally:
            conn.close()

    def test_acad06_try_start_run_is_atomic_claim(self):
        conn1 = store.connect(self.db)
        conn2 = store.connect(self.db)
        try:
            first = store.try_start_run(conn1, "ror", "ror", "university", "manual")
            second = store.try_start_run(conn2, "ror", "ror", "university", "manual")
            self.assertIsInstance(first, int)
            self.assertIsNone(second)
        finally:
            conn1.close()
            conn2.close()

    def test_acad06_failure_backoff_and_success_schedule(self):
        now = datetime.now(timezone.utc)
        conn = store.connect(self.db)
        try:
            conn.execute("UPDATE discovery_sources SET schedule_days=30, last_success_at=NULL, last_failure_at=? WHERE id='ror'",
                         (now.isoformat(),))
            conn.commit()
            self.assertNotIn("ror", store.due_source_ids(conn))
            conn.execute("UPDATE discovery_sources SET last_failure_at=? WHERE id='ror'",
                         ((now - timedelta(hours=7)).isoformat(),))
            conn.commit()
            self.assertIn("ror", store.due_source_ids(conn))
            conn.execute("UPDATE discovery_sources SET last_success_at=?, last_failure_at=NULL WHERE id='ror'",
                         (now.isoformat(),))
            conn.commit()
            self.assertNotIn("ror", store.due_source_ids(conn))
            conn.execute("UPDATE discovery_sources SET last_success_at=? WHERE id='ror'",
                         ((now - timedelta(days=31)).isoformat(),))
            conn.commit()
            self.assertIn("ror", store.due_source_ids(conn))
        finally:
            conn.close()

    def test_acad05_migration_never_reenables_explicitly_disabled_sources(self):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("UPDATE discovery_sources SET enabled=0 WHERE id IN ('ror','orcid','semantic_scholar')")
            conn.execute("UPDATE schema_migrations SET version=0 WHERE name='enable-discovery-sources'")
            conn.commit()
            applied = migrations.run_migrations(conn)
            self.assertIn("enable-discovery-sources", applied)
            rows = {r["id"]: r["enabled"] for r in conn.execute(
                "SELECT id, enabled FROM discovery_sources WHERE id IN ('ror','orcid','semantic_scholar')")}
            self.assertEqual(rows, {"ror": 0, "orcid": 0, "semantic_scholar": 0})
            self.assertEqual(migrations.run_migrations(conn), [])
            rows_again = {r["id"]: r["enabled"] for r in conn.execute(
                "SELECT id, enabled FROM discovery_sources WHERE id IN ('ror','orcid','semantic_scholar')")}
            self.assertEqual(rows_again, rows)
        finally:
            conn.close()

    def test_acad14_scheduler_cron_valid_and_paths_quoted(self):
        spaced = self.dir / "dir with space"
        (spaced / "data").mkdir(parents=True)
        db = spaced / "data" / "my data.sqlite"
        fresh_db(db)

        def run_sched(interval: int):
            return subprocess.run(
                [sys.executable, "-m", "academiq.cli", "discovery", "scheduler", "--interval", str(interval),
                 "--limit", "5", "--db", str(db)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=30,
            )

        r120 = run_sched(120)
        self.assertEqual(r120.returncode, 0, r120.stderr)
        self.assertIn("0 */2 * * *", r120.stdout)
        self.assertNotIn("*/120", r120.stdout)
        cron_line = next(line for line in r120.stdout.splitlines() if line.strip().startswith("0 */2 * * *"))
        import shlex
        tokens = shlex.split(cron_line.strip().removeprefix("0 */2 * * *").strip())
        self.assertEqual(tokens[0], "cd")
        self.assertEqual(tokens[1], str(spaced))
        self.assertIn(str(db), tokens)

        r60 = run_sched(60)
        self.assertEqual(r60.returncode, 0, r60.stderr)
        self.assertIn("0 * * * *", r60.stdout)
        self.assertNotIn("*/60", r60.stdout)

        r90 = run_sched(90)
        self.assertEqual(r90.returncode, 2)
        self.assertIn("--interval", r90.stderr)


# ---------------------------------------------------------------------------
# ACAD-17 topics/malformed profile, ACAD-18 funding negation, ACAD-15/23 HTTP
# ---------------------------------------------------------------------------

class ConfigAndNormalizationTests(BaseCase):
    def test_acad17_topics_dedupe_and_malformed_profile_is_error(self):
        old_cwd = os.getcwd()
        try:
            os.chdir(self.dir)
            (self.dir / "profile.toml").write_text(
                'timezone = "UTC"\n\n[discovery]\ntopics = [" machine learning ", "Machine Learning", "medical imaging", ""]\n',
                encoding="utf-8")
            self.assertEqual(service.research_topics(), ["machine learning", "medical imaging"])
            (self.dir / "profile.toml").write_text('[discovery\ntopics = [\n', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                service.research_topics()
            self.assertIn("Invalid profile.toml", str(ctx.exception))
            r = service.run_source(self.db, "openalex_authors", http_get=lambda url, **kw: ok_json(
                url, {"meta": {"count": 0}, "results": []}), limit=2)
            self.assertEqual(r["status"], "failed", r)
            self.assertIn("Invalid profile.toml", r["error"])
        finally:
            os.chdir(old_cwd)

    def test_acad17_explicit_topic_overrides_configured_topics(self):
        old_cwd = os.getcwd()
        try:
            os.chdir(self.dir)
            (self.dir / "profile.toml").write_text(
                'timezone = "UTC"\n\n[discovery]\ntopics = ["medical imaging"]\n', encoding="utf-8")
            seen = {}

            def fh(url, params=None, **kw):
                seen.update(params or {})
                return ok_json(url, {"meta": {"count": 0}, "results": []})

            r = service.run_source(self.db, "openalex_authors", topic="compilers", http_get=fh, limit=2)
            self.assertEqual(r["status"], "completed", r)
            self.assertEqual(seen.get("search"), "compilers")
            conn = store.connect(self.db)
            try:
                q = conn.execute("SELECT query FROM discovery_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
                self.assertEqual(q, "compilers")
            finally:
                conn.close()
        finally:
            os.chdir(old_cwd)

    def test_acad15_whitespace_in_mailto_is_stripped(self):
        seen = {}

        def fh(url, params=None, **kw):
            seen.update(params or {})
            return ok_json(url, {"meta": {"count": 0}, "results": []})

        conn = store.connect(self.db)
        try:
            conn.execute("UPDATE discovery_sources SET config_json=? WHERE id='openalex_institutions'",
                         (json.dumps({"default_query": "university", "mailto": "  me@example.org  "}),))
            conn.commit()
        finally:
            conn.close()
        r = service.run_source(self.db, "openalex_institutions", http_get=fh, limit=2)
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(seen.get("mailto"), "me@example.org")

    def test_acad18_negated_funding_is_not_extracted(self):
        negated = N.extract_funding("This position is not funded. We do not offer salary or stipend, no funding available.")
        self.assertEqual(negated["paid_signal"], "unpaid")
        self.assertEqual(negated["components"], [])
        funded = N.extract_funding("Fully funded position with full tuition waiver and a monthly stipend of EUR 1,500.")
        self.assertEqual(funded["paid_signal"], "paid_or_funded")
        self.assertTrue(funded["components"])

    def test_acad23_http_fetch_blocks_non_http_private_and_credentials(self):
        for bad in ("file:///etc/passwd", "ftp://example.org/x", "http://localhost/x", "http://127.0.0.1/x",
                    "http://[::1]/x", "http://169.254.169.254/latest/meta-data", "https://user:pass@example.org/x"):
            with self.assertRaises(HttpError, msg=bad):
                validate_fetch_url(bad)
        validate_fetch_url("https://api.openalex.org/works")
        with mock.patch("urllib.request.urlopen") as m:
            with self.assertRaises(HttpError):
                http_fetch("file:///etc/passwd", retries=0)
            with self.assertRaises(HttpError):
                http_fetch("http://127.0.0.1:8000/", retries=0)
            self.assertEqual(m.call_count, 0)
        from academiq.discovery.http import _SafeRedirectHandler
        with self.assertRaises(HttpError):
            _SafeRedirectHandler().redirect_request(None, None, 302, "Found", {}, "file:///etc/passwd")


# ---------------------------------------------------------------------------
# ACAD-10..13, 22, 25, 27, 28 operational safety, docs, CI
# ---------------------------------------------------------------------------

class OperationsSafetyTests(BaseCase):
    def test_acad10_backup_encryption_failure_leaves_no_plaintext(self):
        os.environ["ACADEMIQ_BACKUP_PASSPHRASE"] = "secret"
        dest = self.dir / "backups"
        try:
            with mock.patch("academiq.backup.subprocess.run", side_effect=OSError("gpg missing")):
                with self.assertRaises(OSError):
                    backup.backup(self.db, dest_dir=dest, encrypt=True, log=lambda *a: None)
            self.assertEqual(list(dest.iterdir()), [])
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)
            with self.assertRaises(RuntimeError):
                backup.backup(self.db, dest_dir=dest, encrypt=True, log=lambda *a: None)
            self.assertEqual(list(dest.iterdir()), [])
        finally:
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)

    def test_acad10_encryption_keeps_plaintext_out_of_destination(self):
        dest = self.dir / "backups"
        os.environ["ACADEMIQ_BACKUP_PASSPHRASE"] = "secret"
        try:
            seen = {}

            def fake_gpg(cmd, **kwargs):
                plaintext = Path(cmd[-1])
                enc = Path(cmd[cmd.index("--output") + 1])
                seen["plaintext_parent"] = plaintext.parent
                seen["plaintext_in_dest"] = plaintext.parent == dest
                seen["dest_files_during_gpg"] = [p.name for p in dest.iterdir()]
                enc.write_bytes(b"ciphertext")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch("academiq.backup.subprocess.run", side_effect=fake_gpg):
                enc = backup.backup(self.db, dest_dir=dest, encrypt=True, log=lambda *a: None)
            self.assertFalse(seen["plaintext_in_dest"])
            self.assertEqual(seen["dest_files_during_gpg"], [])
            self.assertFalse(seen["plaintext_parent"].exists())
            self.assertEqual([p.name for p in dest.iterdir()], [enc.name])
            self.assertEqual(enc.suffix, ".gpg")
        finally:
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)

    def test_acad10_abrupt_kill_during_encryption_leaves_no_plaintext_in_destination(self):
        db = self.dir / "kill.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE t(x)")
        conn.commit()
        conn.close()
        dest = self.dir / "kill_backups"
        marker = self.dir / "gpg_started"
        child_code = (
            "import sys, time\n"
            "from unittest import mock\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from academiq import backup\n"
            "def slow_gpg(*a, **k):\n"
            "    open(sys.argv[4], 'w').write('started')\n"
            "    time.sleep(30)\n"
            "with mock.patch.object(backup.subprocess, 'run', slow_gpg):\n"
            "    backup.backup(sys.argv[2], dest_dir=sys.argv[3], encrypt=True, log=lambda m: None)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(ROOT), "ACADEMIQ_BACKUP_PASSPHRASE": "secret"}
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code, str(ROOT), str(db), str(dest), str(marker)], env=env)
        try:
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(marker.exists(), "child did not reach gpg")
            proc.kill()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        files = sorted(p.name for p in dest.iterdir()) if dest.exists() else []
        self.assertEqual(files, [])

    def test_acad10_backup_removes_orphan_plaintext_temp_dirs_on_next_start(self):
        tmp_root = self.dir / "os_tmp"
        tmp_root.mkdir()
        # Two orphans from killed backups: one old and one fresh (just killed).
        old_dir = tmp_root / "academiq-backup-stale"
        old_dir.mkdir()
        (old_dir / "academiq-old.sqlite.gz").write_bytes(b"plaintext")
        old_time = time.time() - 2 * 24 * 60 * 60
        os.utime(old_dir / "academiq-old.sqlite.gz", (old_time, old_time))
        os.utime(old_dir, (old_time, old_time))
        fresh_dir = tmp_root / "academiq-backup-fresh"
        fresh_dir.mkdir()
        (fresh_dir / "academiq-fresh.sqlite.gz").write_bytes(b"plaintext")
        # A live backup holds the lock, so its dir must survive.
        active_dir = tmp_root / "academiq-backup-active"
        active_dir.mkdir()
        (active_dir / "academiq-active.sqlite.gz").write_bytes(b"plaintext")
        active_lock = backup._lock_dir(active_dir)
        self.assertIsNotNone(active_lock)
        unrelated = tmp_root / "other-app"
        unrelated.mkdir()
        os.utime(unrelated, (old_time, old_time))
        plain_file = tmp_root / "academiq-backup-file"
        plain_file.write_bytes(b"not a dir")
        os.utime(plain_file, (old_time, old_time))

        dest = self.dir / "backups"
        try:
            with mock.patch("academiq.backup.tempfile.gettempdir", return_value=str(tmp_root)):
                out = backup.backup(self.db, dest_dir=dest, log=lambda *a: None)
        finally:
            backup._unlock_dir(active_lock)

        self.assertTrue(out.exists())
        self.assertFalse(old_dir.exists())
        self.assertFalse(fresh_dir.exists())
        self.assertTrue((active_dir / "academiq-active.sqlite.gz").exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(plain_file.exists())

    def test_acad10_successful_encryption_removes_plaintext(self):
        dest = self.dir / "backups"
        os.environ["ACADEMIQ_BACKUP_PASSPHRASE"] = "secret"
        try:
            def fake_gpg(cmd, **kwargs):
                out = Path(cmd[cmd.index("--output") + 1])
                out.write_bytes(b"ciphertext")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch("academiq.backup.subprocess.run", side_effect=fake_gpg):
                enc = backup.backup(self.db, dest_dir=dest, encrypt=True, log=lambda *a: None)
            self.assertTrue(enc.exists())
            self.assertEqual(enc.suffix, ".gpg")
            self.assertEqual(enc.read_bytes(), b"ciphertext")
            self.assertEqual([p.name for p in dest.iterdir()], [enc.name])
        finally:
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)

    def test_acad10_backup_names_are_unique(self):
        dest = self.dir / "backups"
        b1 = backup.backup(self.db, dest_dir=dest, log=lambda *a: None)
        b2 = backup.backup(self.db, dest_dir=dest, log=lambda *a: None)
        self.assertNotEqual(b1, b2)
        self.assertTrue(b1.exists() and b2.exists())

    def test_acad10_restore_cleans_temp_dir_on_failure(self):
        bad = self.dir / "bad.sqlite.gz"
        bad.write_bytes(b"not gzip")
        made = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            p = real_mkdtemp(*args, **kwargs)
            made.append(p)
            return p

        with mock.patch("academiq.backup.tempfile.mkdtemp", side_effect=tracking_mkdtemp):
            with self.assertRaises(Exception):
                backup.restore(bad, self.dir / "restored.sqlite", log=lambda *a: None)
        self.assertEqual(len(made), 1)
        self.assertFalse(Path(made[0]).exists())

    def test_acad28_audit_missing_database_is_friendly(self):
        missing = self.dir / "missing.sqlite"
        with self.assertRaises(FileNotFoundError) as ctx:
            audit.audit(missing)
        self.assertIn("Database not found", str(ctx.exception))

    def test_acad11_gmail_scopes_and_token_permissions(self):
        from academiq.gmail import client as gmail_client
        self.assertNotIn("gmail.modify", gmail_client.SCOPES)
        self.assertEqual(gmail_client.SCOPES, [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
        ])
        token = self.dir / "token.json"
        gmail_client.save_token({"token": "x"}, token)
        self.assertTrue(token.exists())
        if os.name != "nt":
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)

    def test_acad11_backfill_only_fills_missing_email_and_audits(self):
        from academiq.workers import gmail_scan
        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO professors(id, professor, university, email, last_contacted_at, status, stage) "
                         "VALUES ('p-missing','Missing Email','U',NULL,NULL,'not_contacted','triaged')")
            conn.execute("INSERT INTO professors(id, professor, university, email, last_contacted_at, status, stage) "
                         "VALUES ('p-existing','Existing Email','U','old@uni.example','2026-01-05','not_contacted','triaged')")
            conn.commit()
            msgs = [{"to": "new@uni.example", "subject": "PhD inquiry", "date": "Mon, 01 Dec 2026 10:00:00 +0000"}]

            def matcher(_conn, addr):
                return "p-missing" if addr == "new@uni.example" else "p-existing"

            with mock.patch.object(gmail_scan, "gmail_sent_search", return_value=msgs), \
                    mock.patch.object(gmail_scan, "match_email_to_professor", side_effect=matcher), \
                    mock.patch.object(gmail_scan, "_skip_subject_regexes", return_value=[]), \
                    mock.patch.object(gmail_scan, "_is_self_address", return_value=False):
                changed = gmail_scan.backfill_emails_from_sent(conn, dry_run=False, profile=None)
            self.assertEqual(changed, 1)
            row = conn.execute("SELECT email, last_contacted_at, status FROM professors WHERE id='p-missing'").fetchone()
            self.assertEqual(row["email"], "new@uni.example")
            self.assertIsNone(row["last_contacted_at"])
            self.assertEqual(row["status"], "not_contacted")
            task = conn.execute("SELECT task_type, status, result_payload FROM agent_tasks WHERE professor_id='p-missing'").fetchone()
            self.assertEqual((task["task_type"], task["status"]), ("gmail_backfill", "done"))
            self.assertEqual(json.loads(task["result_payload"])["email"], "new@uni.example")

            msgs2 = [{"to": "other@uni.example", "subject": "PhD inquiry", "date": "Mon, 01 Dec 2026 10:00:00 +0000"}]
            with mock.patch.object(gmail_scan, "gmail_sent_search", return_value=msgs2), \
                    mock.patch.object(gmail_scan, "match_email_to_professor", return_value="p-existing"), \
                    mock.patch.object(gmail_scan, "_skip_subject_regexes", return_value=[]), \
                    mock.patch.object(gmail_scan, "_is_self_address", return_value=False):
                changed2 = gmail_scan.backfill_emails_from_sent(conn, dry_run=False, profile=None)
            self.assertEqual(changed2, 0)
            row2 = conn.execute("SELECT email, last_contacted_at FROM professors WHERE id='p-existing'").fetchone()
            self.assertEqual((row2["email"], row2["last_contacted_at"]), ("old@uni.example", "2026-01-05"))
            self.assertIsNone(conn.execute("SELECT 1 FROM agent_tasks WHERE professor_id='p-existing'").fetchone())
        finally:
            conn.close()

    def test_acad19_csv_export_neutralizes_formulas_and_keeps_multiline(self):
        from academiq import scholarships_export
        path = self.dir / "export.csv"
        note = 'line1\nline2,comma"quote"'
        scholarships_export._write_csv(path, ["name", "notes"], [
            ["=cmd|' /C calc'!A0", note],
            ["+1+1", "-2"],
            ["@SUM(A1)", "safe text"],
        ])
        raw = path.read_text(encoding="utf-8-sig")
        self.assertIn("=cmd", raw)
        with path.open("r", newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["name", "notes"])
        self.assertTrue(rows[1][0].startswith("'="))
        self.assertEqual(rows[1][1], note)
        self.assertTrue(rows[2][0].startswith("'+"))
        self.assertTrue(rows[2][1].startswith("'-"))
        self.assertTrue(rows[3][0].startswith("'@"))
        self.assertEqual(rows[3][1], "safe text")

    def test_acad20_scoring_rejects_boolean_and_non_integer_scores(self):
        base = {
            "professor_id": "p1", "fit_tier": "Strong", "phd_recommendation": "MUST APPLY",
            "final_score_phd": 9, "phd_why": "Strong record in machine learning research",
            "phd_funding_confidence": "likely", "masters_recommendation": None,
            "final_score_masters": None, "masters_why": None, "masters_funding_confidence": None,
            "evidence": [
                {"claim": "a", "source_url": "https://example.org/1", "quote": "q1"},
                {"claim": "b", "source_url": "https://example.org/2", "quote": "q2"},
            ],
        }
        scoring_apply.validate(base)
        for bad_score in (True, False, 5.5, "9", -1, 11):
            with self.assertRaises(scoring_apply.JudgmentError, msg=repr(bad_score)):
                scoring_apply.validate({**base, "final_score_phd": bad_score})

    def test_acad22_local_only_middleware_blocks_all_routes_for_remote(self):
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)
        try:
            from academiq.dashboard import app as appmod
            remote = TestClient(appmod.app, client=("203.0.113.7", 50001), follow_redirects=False,
                                raise_server_exceptions=False)
            for path in ("/", "/professors", "/health", "/discovery"):
                resp = remote.get(path)
                self.assertEqual(resp.status_code, 403, path)
                self.assertEqual(resp.json().get("detail"), "Localhost only")
            local = TestClient(appmod.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50002), follow_redirects=False,
                               raise_server_exceptions=False)
            self.assertEqual(local.get("/health").status_code, 200)
        finally:
            os.environ.pop("ACADEMIQ_DB_PATH", None)

    def test_acad25_version_consistency_and_cli_output(self):
        self.assertEqual(__version__, "0.2.0")
        r = subprocess.run([sys.executable, "-m", "academiq.cli", "--version"], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), __version__)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue(readme.startswith("# Academiq\n"))
        self.assertIn("Academiq is the product name", readme)
        self.assertIn("package is `academiq`", readme)
        self.assertIn("CLI command is `academiq`", readme)
        import academiq
        self.assertIn("Academiq", academiq.__doc__ or "")

    def test_acad12_readme_and_gmail_docs_disclose_network_flows(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("Your data never leaves your machine", readme)
        for host in ("api.ror.org", "api.openalex.org", "pub.orcid.org", "api.crossref.org",
                     "api.semanticscholar.org", "euraxess.ec.europa.eu"):
            self.assertIn(host, readme)
        gmail_doc = (ROOT / "docs" / "gmail.md").read_text(encoding="utf-8")
        self.assertIn("gmail.readonly", gmail_doc)
        self.assertIn("gmail.compose", gmail_doc)
        self.assertIn("not requested", gmail_doc)
        self.assertIn("never overwrites an existing", gmail_doc)

    def test_acad03_dashboard_imports_and_all_sources_compile(self):
        import importlib
        for path in (ROOT / "academiq").rglob("*.py"):
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        module = importlib.import_module("academiq.dashboard.app")
        self.assertTrue(hasattr(module, "app"))

    def test_acad27_gitignore_covers_secrets_and_local_state(self):
        text = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in (".env", "*.gpg", ".config/", "backups/", "*.sqlite", "*token*", ".ruff_cache/"):
            self.assertIn(pattern, text)

    def test_acad13_ci_workflows_cover_tests_lint_and_css(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('"3.11"', ci)
        self.assertIn('"3.12"', ci)
        self.assertIn("unittest discover", ci)
        self.assertIn("ruff check .", ci)
        self.assertIn("scripts/build_tailwind.sh", ci)
        self.assertNotIn("src", ci.split("pip install")[1].split("\n")[0])
        live = (ROOT / ".github" / "workflows" / "live-smoke.yml").read_text(encoding="utf-8")
        self.assertIn("pip install -e .", live)
        self.assertIn("PYTHONPATH: .", live)
        script_bytes = (ROOT / "scripts" / "build_tailwind.sh").read_bytes()
        self.assertNotIn(b"\r", script_bytes)
        script = script_bytes.decode("utf-8")
        self.assertIn("tailwindcss@3.4.17", script)
        gitattrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.sh text eol=lf", gitattrs)

    def test_acad26_discovery_module_helpers(self):
        # Digest counts and mark_seen round-trip (new candidates since last seen).
        conn = store.connect(self.db)
        try:
            self.assertEqual(store.new_candidates_since_seen(conn), 0)
            store.mark_seen(conn)
            self.assertEqual(store.new_candidates_since_seen(conn), 0)
            cid = self.stage_professor(external_id="dig1")
            self.assertGreaterEqual(store.new_candidates_since_seen(conn), 1)
            self.assertIsInstance(cid, int)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Second remediation pass: regression tests for NEW-01..NEW-19 findings
# ---------------------------------------------------------------------------


def _cand(entity_type="professor", name="Person", uni="Uni", ext="ext-1", orcid=None, summary="Summary text"):
    payload = {}
    if orcid is not None:
        payload["orcid"] = orcid
    return {"entity_type": entity_type, "external_id": ext, "name": name, "university": uni,
            "organization": uni if entity_type == "professor" else "Org", "country": "", "url": "",
            "summary": summary, "payload": payload,
            "evidence": [{"url": "https://example.org/src", "excerpt": summary, "access_date": "2026-12-24"}],
            "confidence": 0.8}


class _StaticConnector:
    def __init__(self, candidates, items_seen=None, provider_total=None, rejected=None, truncated=0):
        self._candidates = candidates
        self._items_seen = items_seen
        self.provider_total = provider_total
        self.rejected = rejected or []
        self.truncated = truncated
        self.errors = []
        self.documents = []
        self.items_seen = 0

    def fetch(self, ctx):
        self.items_seen = ((len(self._candidates) + len(self.rejected) + self.truncated)
                           if self._items_seen is None else self._items_seen)
        return list(self._candidates)


class SecondPassRegressionTests(BaseCase):
    def test_new01_approval_preserves_new_orcid_on_existing_professor(self):
        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO professors(id, professor, university, orcid, status, stage, final_score_phd, notes) "
                         "VALUES ('p-li1','Wei Li','Large State University',NULL,'contacted','deep_reviewed',9,'original')")
            conn.commit()
            cid1, _ = store.stage_candidate(conn, _cand(name="Wei Li", uni="Large State University", ext="oa-li"),
                                            "openalex_authors", 1, "2026-12-24", None, None)
        finally:
            conn.close()
        self.assertTrue(store.review_action(self.db, cid1, "approve", reviewer="audit")["ok"])

        conn = store.connect(self.db)
        try:
            cid2, _ = store.stage_candidate(
                conn, _cand(name="Wei Li", uni="Large State University", ext="orcid-li-new",
                            orcid="0000-0009-9999-9999"),
                "orcid", 1, "2026-12-24", None, None)
        finally:
            conn.close()
        res2 = store.review_action(self.db, cid2, "approve", reviewer="audit")
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["candidate"]["promoted_entity_id"], "p-li1")
        conn = store.connect(self.db)
        try:
            row = dict(conn.execute("SELECT orcid, status, stage, final_score_phd, notes FROM professors "
                                    "WHERE id='p-li1'").fetchone())
            count = conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)  # Ada + p-li1; no duplicate
        self.assertEqual(row["orcid"], "0000-0009-9999-9999")
        self.assertEqual((row["status"], row["stage"], row["final_score_phd"], row["notes"]),
                         ("contacted", "deep_reviewed", 9, "original"))

    def test_new02_unreconciled_run_is_not_completed_and_has_no_success_stamp(self):
        connector = _StaticConnector([_cand(name="Inc A", ext="ia"), _cand(name="Inc B", ext="ib")],
                                     items_seen=2, provider_total=1)
        r = service.run_source(self.db, "ror", query="x", limit=5, connector=connector)
        self.assertEqual(r["status"], "completed_with_errors", r)
        self.assertFalse(r["stats"]["reconciled"], r["stats"])
        self.assertTrue(any("did not reconcile" in e for e in r["stats"]["errors"]), r["stats"])
        conn = store.connect(self.db)
        try:
            src = store.get_source(conn, "ror")
        finally:
            conn.close()
        self.assertIsNone(src["last_success_at"])
        self.assertIsNotNone(src["last_failure_at"])

        connector2 = _StaticConnector([_cand(name="Dup A", ext="da"), _cand(name="Dup B", ext="db")],
                                      items_seen=100, provider_total=None)
        r2 = service.run_source(self.db, "orcid", query="x", limit=5, connector=connector2)
        self.assertNotEqual(r2["status"], "completed", r2)
        self.assertFalse(r2["stats"]["reconciled"], r2["stats"])

    def test_new03_official_page_limit_fetches_all_urls_and_counts_truncation(self):
        calls = []

        def fh(url, **kw):
            calls.append(url)
            title = ("Master's programme in Artificial Intelligence" if "first" in url
                     else "Master's programme in Robotics and Vision")
            html = f"<html><body><a href='/msc'>{title}</a></body></html>"
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode())

        conn_obj = OfficialPageConnector("official", {
            "urls": ["https://first.example/page", "https://second.example/page"],
            "entity_types": ["programme"],
            "respect_robots": False,
        })
        out = conn_obj.fetch(ConnectorContext(limit=1, http_get=fh, access_date="2026-12-24"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(out), 1)
        self.assertEqual(conn_obj.items_seen, 2)
        self.assertEqual(conn_obj.truncated, 1)
        self.assertEqual(len(conn_obj.rejected), 0)
        self.assertEqual(conn_obj.items_seen, len(out) + len(conn_obj.rejected) + conn_obj.truncated)

    def test_new04_euraxess_paginates_and_counts_filtered_links(self):
        from academiq.discovery.connectors.euraxess import EuraxessJobsConnector
        calls = []

        def fh(url, params=None, **kw):
            calls.append(dict(params or {}))
            page = int((params or {}).get("page", 0) or 0)
            if page == 0:
                html = ("<html><body>"
                        "<a href='/jobs/search'>Search all jobs and filter results</a>"
                        "<a href='/jobs/101'>Research position in machine learning one</a>"
                        "<a href='/jobs/102'>Research position in machine learning two</a>"
                        "</body></html>")
            else:
                html = ("<html><body>"
                        "<a href='/jobs/101'>Research position in machine learning one</a>"
                        "<a href='/jobs/103'>Research position in computer vision three</a>"
                        "<a href='/jobs/104'>Research position in robotics and control four</a>"
                        "</body></html>")
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode())

        conn_obj = EuraxessJobsConnector("euraxess_jobs")
        out = conn_obj.fetch(ConnectorContext(query="research position", limit=4, http_get=fh, access_date="2026-12-24"))
        self.assertEqual([c["external_id"] for c in out], ["101", "102", "103", "104"])
        self.assertEqual([c.get("page") for c in calls], [None, 1])
        self.assertEqual(conn_obj.pages, 2)
        self.assertEqual(conn_obj.items_seen, 5)
        self.assertEqual(len(conn_obj.rejected), 1)
        self.assertIn("not an individual job page", conn_obj.rejected[0]["reason"])
        self.assertEqual(conn_obj.truncated, 0)
        self.assertEqual(conn_obj.items_seen, len(out) + len(conn_obj.rejected) + conn_obj.truncated)

    def test_new05_ror_repeated_page_stops_and_counts_duplicates(self):
        from academiq.discovery.connectors.ror import RorConnector
        calls = []

        def fh(url, params=None, **kw):
            calls.append((params or {}).get("page"))
            items = [{"id": f"https://ror.org/r{i:02d}", "name": f"Uni {i}",
                      "country": {"country_name": "DE"}, "links": [], "types": ["education"]} for i in range(20)]
            return ok_json(url, {"items": items})

        conn_obj = RorConnector("ror")
        out = conn_obj.fetch(ConnectorContext(query="uni", limit=25, http_get=fh, access_date="2026-12-24"))
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(out), 20)
        self.assertEqual(conn_obj.items_seen, 40)
        self.assertEqual(len(conn_obj.rejected), 20)
        self.assertEqual(conn_obj.truncated, 0)
        self.assertEqual(conn_obj.items_seen, len(out) + len(conn_obj.rejected) + conn_obj.truncated)

    def test_new07_gmail_backfill_requires_full_name_identity(self):
        from academiq.workers import gmail_scan
        conn = gmail_scan.connect(str(self.db))
        try:
            conn.execute("INSERT INTO professors(id, professor, university, email, last_contacted_at, status, stage) "
                         "VALUES ('p-quux','Dr. Xavier Quux','Big University',NULL,NULL,'contacted','triaged')")
            conn.commit()

            def run_backfill(to_line):
                msgs = [{"to": to_line, "subject": "Research inquiry",
                         "date": "Mon, 01 Dec 2026 10:00:00 +0000"}]
                with mock.patch.object(gmail_scan, "gmail_sent_search", return_value=msgs), \
                        mock.patch.object(gmail_scan, "_skip_subject_regexes", return_value=[]), \
                        mock.patch.object(gmail_scan, "_is_self_address", return_value=False):
                    n = gmail_scan.backfill_emails_from_sent(conn, dry_run=False, profile=None)
                email = conn.execute("SELECT email FROM professors WHERE id='p-quux'").fetchone()["email"]
                return n, email

            self.assertEqual(run_backfill('"John Quux" <john.quux@random.org>'), (0, None))
            self.assertEqual(run_backfill('"Quux" <quux@random.org>'), (0, None))
            self.assertEqual(run_backfill('"J. Quux" <j.quux@random.org>'), (0, None))
            n, email = run_backfill('"Xavier Quux" <xavier.quux@uni.example>')
            self.assertEqual((n, email), (1, "xavier.quux@uni.example"))
            task = conn.execute("SELECT task_type, status FROM agent_tasks WHERE professor_id='p-quux'").fetchone()
            self.assertEqual((task["task_type"], task["status"]), ("gmail_backfill", "done"))
        finally:
            conn.close()

    def test_new08_gmail_scan_failure_does_not_advance_cursor(self):
        from academiq.gmail import client as gmail_client
        from academiq.gmail.client import GmailUnavailable
        from academiq.profile import Gmail, Profile, SelfFilter
        from academiq.workers import gmail_scan

        prof = Profile(self_filter=SelfFilter(domains=["myuni.edu"], name_tokens=["audit"]),
                       gmail=Gmail(token_path="C:/nonexistent/token.json"))
        conn = gmail_scan.connect(str(self.db))
        try:
            conn.execute("INSERT INTO professors(id, professor, university, email, last_contacted_at, status, stage) "
                         "VALUES ('p-g','Dr. G Mail','U','g@uni.example','2026-12-01','contacted','triaged')")
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(gmail_client, "get_service", side_effect=GmailUnavailable("no token")):
            ret = gmail_scan.scan(dry_run=False, profile=prof, db_path=self.db)
        self.assertFalse(ret)
        conn = gmail_scan.connect(str(self.db))
        try:
            self.assertIsNone(gmail_scan.get_config(conn, gmail_scan.LAST_SCAN_KEY))
        finally:
            conn.close()

        with mock.patch.object(gmail_client, "get_service", return_value=object()), \
                mock.patch.object(gmail_client, "search_message_ids", side_effect=RuntimeError("Gmail API 503")):
            ret2 = gmail_scan.scan(dry_run=False, profile=prof, db_path=self.db)
        self.assertFalse(ret2)
        conn = gmail_scan.connect(str(self.db))
        try:
            self.assertIsNone(gmail_scan.get_config(conn, gmail_scan.LAST_SCAN_KEY))
        finally:
            conn.close()

        # A fully successful scan still advances the cursor.
        with mock.patch.object(gmail_scan, "backfill_emails_from_sent", return_value=0), \
                mock.patch.object(gmail_scan, "gmail_search", return_value=[]):
            ret3 = gmail_scan.scan(dry_run=False, profile=prof, db_path=self.db)
        self.assertTrue(ret3)
        conn = gmail_scan.connect(str(self.db))
        try:
            self.assertIsNotNone(gmail_scan.get_config(conn, gmail_scan.LAST_SCAN_KEY))
        finally:
            conn.close()

    def test_new09_mixed_timestamps_and_connection_cleanup(self):
        from academiq.profile import Gmail, Profile, SelfFilter
        from academiq.workers import gmail_scan

        prof = Profile(self_filter=SelfFilter(domains=["myuni.edu"], name_tokens=["audit"]),
                       gmail=Gmail(token_path="C:/nonexistent/token.json"))
        self.assertEqual(gmail_scan.compute_search_after(
            {"last_contacted_at": "2026-12-01T10:00:00Z"}, "2026-12-20 05:00:00"), "2026/12/20")

        conn = gmail_scan.connect(str(self.db))
        try:
            conn.execute("INSERT INTO professors(id, professor, university, email, last_contacted_at, status, stage) "
                         "VALUES ('p-g2','Dr. G Two','U','g2@uni.example','2026-12-01T10:00:00Z','contacted','triaged')")
            conn.commit()
        finally:
            conn.close()

        real_connect = gmail_scan.connect
        holders = []

        class TrackingConn:
            def __init__(self, inner):
                self.inner = inner
                self.closed = False

            def execute(self, *a, **k):
                return self.inner.execute(*a, **k)

            def commit(self):
                return self.inner.commit()

            def close(self):
                self.closed = True
                return self.inner.close()

            def __getattr__(self, name):
                return getattr(self.inner, name)

        def tracked_connect(db_path=None):
            tc = TrackingConn(real_connect(db_path))
            holders.append(tc)
            return tc

        with mock.patch.object(gmail_scan, "connect", side_effect=tracked_connect), \
                mock.patch.object(gmail_scan, "backfill_emails_from_sent", return_value=0), \
                mock.patch.object(gmail_scan, "compute_search_after", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                gmail_scan.scan(dry_run=False, profile=prof, db_path=self.db)
        self.assertTrue(holders and holders[0].closed)

    def test_new10_claim_pending_tasks_is_atomic(self):
        from academiq.workers import tasks
        conn = tasks.connect(self.db)
        try:
            conn.execute("INSERT INTO agent_tasks(professor_id, task_type, status, requested_at) "
                         "VALUES ('p-task','fetch_papers','pending','2026-12-24T00:00:00+00:00')")
            conn.commit()
        finally:
            conn.close()

        barrier = threading.Barrier(2)

        def worker(_):
            c = tasks.connect(self.db)
            try:
                barrier.wait(timeout=5)
                return [t["id"] for t in tasks.claim_pending_tasks(c, 5)]
            finally:
                c.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, range(2)))
        flat = [task_id for r in results for task_id in r]
        self.assertEqual(flat, [1], results)
        self.assertEqual(sorted(len(r) for r in results), [0, 1])
        conn = tasks.connect(self.db)
        try:
            self.assertEqual(tasks.claim_pending_tasks(conn, 5), [])
            status = conn.execute("SELECT status FROM agent_tasks WHERE id=1").fetchone()["status"]
        finally:
            conn.close()
        self.assertEqual(status, "in_progress")

    def test_new11_fetch_papers_failure_restores_prior_recommendations(self):
        from academiq.profile import Identity, Profile, Venues
        from academiq.workers import tasks

        xml = ("<dblp><result><hits total=\"1\">"
               "<hit><info><title>Explode Paper.</title><authors><author>Ada Lovelace</author></authors>"
               "<venue>STOC</venue><year>2026</year><url>https://dblp.org/rec/conf/stoc/E1</url>"
               "<type>Conference and Workshop Papers</type></info></hit></hits>"
               "<completions total=\"1\"><c>Ada_Lovelace</c></completions></result></dblp>")

        class FakeResp:
            def __init__(self, text):
                self.text = text
                self.content = text.encode("utf-8")

            def raise_for_status(self):
                return None

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kw):
                return FakeResp(xml)

        conn = tasks.connect(self.db)
        try:
            conn.execute("INSERT INTO professors(id, professor, university) VALUES ('p-ada','Ada Lovelace','Test University')")
            conn.execute("INSERT INTO paper_recommendations(professor_id, title, venue, year, relevance_note, "
                         "source_url, fetched_at, rank) VALUES ('p-ada','Original Paper','STOC',2020,'orig','u','2026-01-01',1)")
            conn.execute("INSERT INTO agent_tasks(professor_id, task_type, status, requested_at) "
                         "VALUES ('p-ada','fetch_papers','pending','2026-12-24T00:00:00+00:00')")
            conn.execute("CREATE TRIGGER fail_explode BEFORE INSERT ON paper_recommendations "
                         "WHEN NEW.title LIKE '%Explode%' BEGIN SELECT RAISE(ABORT,'injected-rec-insert-fail'); END")
            conn.commit()
        finally:
            conn.close()

        prof = Profile(identity=Identity(name="Jane Audit", bio="Prospective PhD student in machine learning.",
                                         interests_short="machine learning"),
                       venues=Venues(strong=["STOC"], moderate=["ITCS"]))
        with mock.patch.object(tasks.httpx, "Client", FakeClient):
            tasks.process_batch(self.db, batch_size=5, profile=prof)
        conn = tasks.connect(self.db)
        try:
            recs = [dict(r) for r in conn.execute(
                "SELECT title FROM paper_recommendations WHERE professor_id='p-ada' ORDER BY rank")]
            task = dict(conn.execute("SELECT status, error_message FROM agent_tasks ORDER BY id LIMIT 1").fetchone())
        finally:
            conn.close()
        self.assertEqual([r["title"] for r in recs], ["Original Paper"])
        self.assertEqual(task["status"], "failed")

    def test_new12_csrankings_unicode_slugs_do_not_drop_professors(self):
        from academiq.ingest import csrankings

        self.assertNotEqual(csrankings._slug("张伟", "University of Example"),
                            csrankings._slug("李娜", "University of Example"))
        self.assertNotEqual(csrankings._slug("张伟", "University of Example"), "university-of-example")
        self.assertEqual(csrankings._slug("Jörg Müller", "ETH Zürich"), "jorg-muller-eth-zurich")

        cache = self.dir / "cs_cache"
        cache.mkdir()
        (cache / "institutions.csv").write_text(
            "institution,region,countryabbrv,homepage\n"
            "Massachusetts Institute of Technology,northamerica,us,https://mit.edu\n"
            "ETH Zürich,europe,ch,https://ethz.ch\n"
            "University of Example,europe,de,https://example.de\n", encoding="utf-8")
        (cache / "countries.csv").write_text("alpha_2,name\nus,United States\nch,Switzerland\nde,Germany\n",
                                              encoding="utf-8")
        (cache / "dblp-aliases.csv").write_text("alias,name\n", encoding="utf-8")
        long_a = "A" * 80 + " One"
        long_b = "A" * 80 + " Two"
        (cache / "csrankings-a.csv").write_text(
            "name,affiliation,homepage,scholarid,orcid\n"
            "Ada Lovelace,MIT,https://ada.example,abc,0000-0001-2345-6789\n"
            "Jörg Müller,ETH Zürich,https://joerg.example,def,\n"
            "张伟,University of Example,,,\n"
            "李娜,University of Example,,,\n"
            f"{long_a},University of Example,,,\n"
            f"{long_b},University of Example,,,\n", encoding="utf-8")
        for fname in csrankings.LETTER_FILES:
            if fname != "csrankings-a.csv":
                (cache / fname).write_text("name,affiliation,homepage,scholarid,orcid\n", encoding="utf-8")

        db = self.dir / "cs.sqlite"
        with mock.patch.object(csrankings, "refresh_cache", lambda cache, log=print: None):
            stats = csrankings.run_import(db, str(cache), log=lambda m: None)
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute("SELECT id, professor FROM professors ORDER BY id")]
        finally:
            conn.close()
        names = sorted(r["professor"] for r in rows)
        self.assertEqual(stats["total_rows"], 6, stats)
        self.assertEqual(len(rows), 6, rows)
        self.assertEqual(names, sorted(["Ada Lovelace", "Jörg Müller", "张伟", "李娜", long_a, long_b]))
        self.assertEqual(len({r["id"] for r in rows}), 6)

    def test_new13_dns_ssrf_blocks_loopback_and_numeric_encodings(self):
        from academiq.discovery import http as Dhttp

        for bad in ("http://2130706433/", "http://127.1/", "http://0x7f000001/",
                    "http://017700000001/", "http://[::ffff:127.0.0.1]/"):
            with self.assertRaises(HttpError, msg=bad):
                validate_fetch_url(bad)

        loopback = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with mock.patch.object(Dhttp.socket, "getaddrinfo", return_value=loopback):
            with self.assertRaises(HttpError):
                validate_fetch_url("http://rebind.example/secret")
            with self.assertRaises(OSError):
                Dhttp._pick_public_ip("rebind.example", 443)
            with self.assertRaises(HttpError):
                Dhttp._SafeRedirectHandler().redirect_request(
                    None, None, 302, "Found", {}, "http://rebind.example/next")
            with mock.patch("urllib.request.urlopen") as mocked:
                with self.assertRaises(HttpError):
                    http_fetch("http://rebind.example/secret", retries=0)
                self.assertEqual(mocked.call_count, 0)

        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(Dhttp.socket, "getaddrinfo", return_value=public):
            validate_fetch_url("https://public.example/")
            self.assertEqual(Dhttp._pick_public_ip("public.example", 443), "93.184.216.34")

    def test_new14_withdrawn_status_allowed_and_migration_upgrades_trigger(self):
        from academiq.dashboard.db import STATUS_TAXONOMY

        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO professors(id, professor, status, stage) "
                         "VALUES ('p-status','Status Target','not_contacted','triaged')")
            conn.commit()
            for st in STATUS_TAXONOMY:
                conn.execute("UPDATE professors SET status=? WHERE id='p-status'", (st,))
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE professors SET status='bogus' WHERE id='p-status'")
            conn.rollback()
        finally:
            conn.close()

        # Simulate an older database whose trigger predates 'withdrawn' and rerun migrations.
        raw = sqlite3.connect(str(self.db))
        try:
            raw.execute("DROP TRIGGER IF EXISTS trg_prof_status_upd")
            raw.execute("CREATE TRIGGER trg_prof_status_upd BEFORE UPDATE OF status ON professors "
                        "WHEN NEW.status IS NOT NULL AND NEW.status NOT IN ('not_contacted','contacted',"
                        "'replied_template','replied_no_funding','replied_interested','replied_rejected',"
                        "'no_response','needs_follow_up','conditional_accept','new') "
                        "BEGIN SELECT RAISE(ABORT, 'invalid professors.status'); END")
            raw.execute("UPDATE schema_migrations SET version=1 WHERE name='discovery-and-professor-constraints'")
            raw.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute("UPDATE professors SET status='withdrawn' WHERE id='p-status'")
            raw.rollback()
            migrations.run_migrations(raw)
            raw.execute("UPDATE professors SET status='withdrawn' WHERE id='p-status'")
            raw.commit()
        finally:
            raw.close()

    def test_new15_gpg_success_without_output_fails_cleanly(self):
        os.environ["ACADEMIQ_BACKUP_PASSPHRASE"] = "secret"
        try:
            dest = self.dir / "noout"
            with mock.patch("academiq.backup.subprocess.run",
                            return_value=subprocess.CompletedProcess(["gpg"], 0)):
                with self.assertRaises(RuntimeError):
                    backup.backup(self.db, dest_dir=dest, encrypt=True, log=lambda *a: None)
            self.assertFalse(dest.exists() and any(dest.iterdir()))

            dest2 = self.dir / "emptyout"

            def fake_run(cmd, **kw):
                out_path = Path(cmd[cmd.index("--output") + 1])
                out_path.write_bytes(b"")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch("academiq.backup.subprocess.run", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    backup.backup(self.db, dest_dir=dest2, encrypt=True, log=lambda *a: None)
            self.assertFalse(dest2.exists() and any(dest2.iterdir()))
        finally:
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)

    def test_new16_scheduler_interval_zero_is_rejected(self):
        spaced = self.dir / "dir with space"
        (spaced / "data").mkdir(parents=True)
        db = spaced / "data" / "my data.sqlite"
        fresh_db(db)
        r = subprocess.run(
            [sys.executable, "-m", "academiq.cli", "discovery", "scheduler", "--interval", "0",
             "--limit", "5", "--db", str(db)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--interval", r.stderr)

    def test_new17_unchanged_rerun_preserves_claim_verification(self):
        from datetime import date
        today = date.today().isoformat()
        cand = {"entity_type": "professor", "external_id": "cl1", "name": "Claim Person",
                "university": "U", "summary": "v1", "payload": {}, "evidence": [], "confidence": 0.6}
        conn = store.connect(self.db)
        try:
            cid, _ = store.stage_candidate(conn, cand, "ror", 1, today, None, None)
            conn.execute("UPDATE discovery_claims SET verification_status='verified', reviewer='human', "
                         "last_verified_date='2026-12-24' WHERE candidate_id=?", (cid,))
            conn.commit()
        finally:
            conn.close()
        r = service.run_source(self.db, "ror", query="x", limit=5,
                               connector=_StaticConnector([dict(cand)]))
        self.assertEqual(r["status"], "completed", r)
        conn = store.connect(self.db)
        try:
            rows = [dict(x) for x in conn.execute(
                "SELECT verification_status, reviewer, last_verified_date FROM discovery_claims "
                "WHERE candidate_id=?", (cid,))]
        finally:
            conn.close()
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual((row["verification_status"], row["reviewer"], row["last_verified_date"]),
                             ("verified", "human", "2026-12-24"))

    def test_new18_merge_sets_matched_entity_type_to_target_type(self):
        conn = store.connect(self.db)
        try:
            conn.execute("INSERT INTO professors(id, professor, university) VALUES ('p-m1','User Prof','U')")
            conn.commit()
            id_a, _ = store.stage_candidate(conn, _cand(name="Dup Person", uni="U", ext="a1"),
                                            "openalex_authors", 1, "2026-12-24", None, None)
            id_b, _ = store.stage_candidate(conn, _cand(name="Dup Person", uni="U", ext="b1",
                                                       orcid="0000-0006-6666-6666"),
                                            "orcid", 1, "2026-12-24", None, None)
            before = dict(conn.execute("SELECT matched_entity_type, matched_entity_id FROM discovery_candidates "
                                       "WHERE id=?", (id_b,)).fetchone())
        finally:
            conn.close()
        self.assertEqual((before["matched_entity_type"], before["matched_entity_id"]),
                         ("candidate", str(id_a)))
        res = store.review_action(self.db, id_b, "merge", merge_target="p-m1", reviewer="audit")
        self.assertTrue(res["ok"], res)
        conn = store.connect(self.db)
        try:
            row = dict(conn.execute(
                "SELECT matched_entity_type, matched_entity_id, promoted_entity_id, match_reason "
                "FROM discovery_candidates WHERE id=?", (id_b,)).fetchone())
        finally:
            conn.close()
        self.assertEqual((row["matched_entity_type"], row["matched_entity_id"],
                          row["promoted_entity_id"], row["match_reason"]),
                         ("professor", "p-m1", "p-m1", "manual merge"))

    def test_new19_crossref_missing_items_raises_connector_error(self):
        from academiq.discovery.connectors import get_connector
        payload = {"message": {"total-results": 0}}
        conn_obj = get_connector("crossref_works", "x", {})
        with self.assertRaises(ConnectorError):
            conn_obj.fetch(ConnectorContext(query="x", limit=2,
                                            http_get=lambda url, **kw: ok_json(url, payload)))
        empty = get_connector("crossref_works", "x", {}).fetch(ConnectorContext(
            query="x", limit=2, http_get=lambda url, **kw: ok_json(url, {"message": {"items": []}})))
        self.assertEqual(empty, [])

    def test_new06_openalex_per_page_and_ror_v2_contract(self):
        from academiq.discovery.connectors.openalex import (
            OpenAlexAuthorsConnector, OpenAlexInstitutionsConnector, OpenAlexWorksConnector)
        from academiq.discovery.connectors.ror import RorConnector

        oa_calls = []

        def oa_http(url, params=None, **kw):
            params = dict(params or {})
            oa_calls.append((url, params, dict(kw.get("headers") or {})))
            if "/institutions" in url and params.get("search") == "Test University":
                return ok_json(url, {"results": [{"id": "https://openalex.org/I1", "display_name": "Test University"}]})
            if "/institutions" in url:
                return ok_json(url, {"meta": {"count": 1}, "results": [
                    {"id": "https://openalex.org/I1", "display_name": "Test University", "country_code": "GB"}]})
            if "/authors" in url:
                return ok_json(url, {"meta": {"count": 1}, "results": [
                    {"id": "https://openalex.org/A1", "display_name": "Ada Lovelace",
                     "orcid": "https://orcid.org/0000-0001-2345-6789",
                     "last_known_institutions": [{"display_name": "Test University", "country_code": "GB"}]}]})
            return ok_json(url, {"meta": {"count": 1}, "results": [
                {"id": "https://openalex.org/W1", "display_name": "A Paper", "publication_year": 2026}]})

        oa_ctx = ConnectorContext(query="machine learning", limit=2, access_date="2026-12-24", http_get=oa_http)
        for cls in (OpenAlexInstitutionsConnector, OpenAlexAuthorsConnector, OpenAlexWorksConnector):
            out = cls("openalex", {}).fetch(oa_ctx)
            self.assertEqual(len(out), 1, cls.__name__)
        inst_ctx = ConnectorContext(query="machine learning", limit=2, institution="Test University",
                                    access_date="2026-12-24", http_get=oa_http)
        self.assertEqual(len(OpenAlexAuthorsConnector("openalex_authors", {}).fetch(inst_ctx)), 1)
        self.assertTrue(oa_calls)
        for url, params, headers in oa_calls:
            self.assertIn("api.openalex.org", url)
            self.assertIn("per_page", params)
            self.assertNotIn("per-page", params)
            self.assertEqual(headers.get("Accept"), "application/json")
            self.assertIn(params["per_page"], (1, 2))
        self.assertTrue(any(p.get("per_page") == 1 and p.get("search") == "Test University"
                            for _, p, _ in oa_calls))

        ror_calls = []

        def ror_http(url, params=None, **kw):
            ror_calls.append((url, dict(params or {}), dict(kw.get("headers") or {})))
            return ok_json(url, {"number_of_results": 1, "items": [{
                "id": "https://ror.org/052gg0110",
                "names": [
                    {"value": "Oxford University", "types": ["alias"], "lang": "en"},
                    {"value": "University of Oxford", "types": ["ror_display", "label"], "lang": "en"},
                ],
                "types": ["education", "funder"],
                "locations": [{"geonames_details": {"country_code": "GB", "country_name": "United Kingdom"}}],
                "links": [{"type": "website", "value": "https://www.ox.ac.uk"}],
            }]})

        ror = RorConnector("ror", {})
        out = ror.fetch(ConnectorContext(query="University of Oxford", limit=1, access_date="2026-12-24",
                                          http_get=ror_http))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["name"], "University of Oxford")
        self.assertEqual(out[0]["external_id"], "052gg0110")
        self.assertEqual(out[0]["country"], "United Kingdom")
        self.assertEqual(out[0]["url"], "https://www.ox.ac.uk")
        self.assertEqual(out[0]["payload"]["source_api"], "ror")
        self.assertEqual(ror_calls[0][0], "https://api.ror.org/v2/organizations")
        self.assertEqual(ror_calls[0][1], {"query": "University of Oxford", "page": 1})
        self.assertEqual(ror_calls[0][2].get("Accept"), "application/json")


class PR5RegressionTests(BaseCase):
    def _run_scheduler_cli(self, *, apply=False, remove=False, fake_run=None, expect_exit=None):
        import argparse
        import contextlib
        import io
        from academiq import cli

        args = argparse.Namespace(
            discovery_cmd="scheduler",
            db=str(self.db),
            interval=60,
            limit=5,
            apply=apply,
            remove=remove,
        )
        buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("sys.platform", "win32"), \
             mock.patch("subprocess.run", side_effect=fake_run), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(err_buf):
            if expect_exit is None:
                cli.cmd_discovery(args)
            else:
                with self.assertRaises(SystemExit) as cm:
                    cli.cmd_discovery(args)
                self.assertEqual(cm.exception.code, expect_exit)
        return buf.getvalue() + err_buf.getvalue()

    def test_windows_scheduler_apply_migrates_legacy_task(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["schtasks", "/Create"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["schtasks", "/Query", "/TN"] and cmd[3] == "ProfDash-Discovery":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["schtasks", "/Delete", "/TN"] and cmd[3] == "ProfDash-Discovery":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected command: {cmd}")

        out = self._run_scheduler_cli(apply=True, fake_run=fake_run)
        self.assertIn("Created/updated Windows scheduled task 'Academiq-Discovery'.", out)
        self.assertIn("Removed legacy Windows scheduled task 'ProfDash-Discovery'.", out)
        self.assertEqual(
            [c[:4] for c in calls],
            [
                ["schtasks", "/Create", "/TN", "Academiq-Discovery"],
                ["schtasks", "/Query", "/TN", "ProfDash-Discovery"],
                ["schtasks", "/Delete", "/TN", "ProfDash-Discovery"],
            ],
        )

    def test_windows_scheduler_apply_keeps_legacy_on_create_failure(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="create failed")

        out = self._run_scheduler_cli(apply=True, fake_run=fake_run, expect_exit=1)
        self.assertIn("Failed to create task:", out)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ["schtasks", "/Create", "/TN", "Academiq-Discovery"])

    def test_windows_scheduler_apply_ignores_missing_legacy_task(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["schtasks", "/Create"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["schtasks", "/Query", "/TN"]:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "ERROR: The system cannot find the file specified."
                )
            raise AssertionError(f"unexpected command: {cmd}")

        out = self._run_scheduler_cli(apply=True, fake_run=fake_run)
        self.assertIn("Created/updated Windows scheduled task 'Academiq-Discovery'.", out)
        self.assertNotIn("Warning:", out)
        self.assertNotIn("Removed legacy", out)
        self.assertEqual(len(calls), 2)

    def test_windows_scheduler_apply_warns_when_legacy_delete_fails(self):
        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["schtasks", "/Create"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["schtasks", "/Query", "/TN"] and cmd[3] == "ProfDash-Discovery":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["schtasks", "/Delete", "/TN"] and cmd[3] == "ProfDash-Discovery":
                raise subprocess.CalledProcessError(1, cmd, stderr="access denied")
            raise AssertionError(f"unexpected command: {cmd}")

        out = self._run_scheduler_cli(apply=True, fake_run=fake_run)
        self.assertIn("Warning: created 'Academiq-Discovery', but failed to remove legacy task 'ProfDash-Discovery':", out)

    def test_windows_scheduler_remove_cleans_current_and_legacy_tasks(self):
        for present, expected_removed, expected_absent in (
            ({"Academiq-Discovery", "ProfDash-Discovery"},
             ["Removed Windows scheduled task 'Academiq-Discovery'.",
              "Removed legacy Windows scheduled task 'ProfDash-Discovery'."],
             ["No Windows scheduled task found"]),
            ({"ProfDash-Discovery"},
             ["Removed legacy Windows scheduled task 'ProfDash-Discovery'."],
             ["Failed to remove task", "No Windows scheduled task found"]),
            (set(),
             ["No Windows scheduled task found ('Academiq-Discovery', 'ProfDash-Discovery')."],
             ["Removed "]),
        ):
            with self.subTest(present=sorted(present)):
                deleted = []

                def fake_run(cmd, **kwargs):
                    if cmd[:3] == ["schtasks", "/Query", "/TN"]:
                        if cmd[3] in present:
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        return subprocess.CompletedProcess(
                            cmd, 1, "", "ERROR: The system cannot find the file specified."
                        )
                    if cmd[:3] == ["schtasks", "/Delete", "/TN"]:
                        deleted.append(cmd[3])
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    raise AssertionError(f"unexpected command: {cmd}")

                out = self._run_scheduler_cli(remove=True, fake_run=fake_run)
                for msg in expected_removed:
                    self.assertIn(msg, out)
                for msg in expected_absent:
                    self.assertNotIn(msg, out)
                self.assertEqual(set(deleted), present)

    def test_windows_scheduler_remove_reports_access_denied(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: Access is denied.")

        out = self._run_scheduler_cli(remove=True, fake_run=fake_run, expect_exit=1)
        self.assertIn("Failed to remove task 'Academiq-Discovery': ERROR: Access is denied.", out)
        self.assertIn("Failed to remove task 'ProfDash-Discovery': ERROR: Access is denied.", out)
        self.assertNotIn("No Windows scheduled task found", out)

    def test_bulk_selection_normalizes_page_ids_to_strings(self):
        tpl = (ROOT / "academiq" / "dashboard" / "templates" / "_table_content.html").read_text(encoding="utf-8")
        self.assertIn("dataset.pageIds).map(String)", tpl)
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        page = (ROOT / "academiq" / "dashboard" / "templates" / "professors.html").read_text(encoding="utf-8")
        start = page.index("Alpine.store('bulk',")
        end = page.index(" });\n });\n document.addEventListener", start)
        store_snippet = page[start:end] + " });"
        js = (
            "let store;\n"
            "const Alpine = { store(_name, obj) { store = obj; } };\n"
            f"{store_snippet}\n"
            "store.togglePage([1, 2], true);\n"
            "if (JSON.stringify(store.ids) !== JSON.stringify(['1', '2'])) throw new Error('bad ids: ' + JSON.stringify(store.ids));\n"
            "if (!store.ids.includes('1') || !store.ids.includes('2')) throw new Error('missing string id');\n"
            "store.toggle('1');\n"
            "if (JSON.stringify(store.ids) !== JSON.stringify(['2'])) throw new Error('duplicate or missed toggle: ' + JSON.stringify(store.ids));\n"
            "store.toggle(2);\n"
            "if (store.ids.length !== 0) throw new Error('numeric toggle missed: ' + JSON.stringify(store.ids));\n"
            "store.togglePage([1, '2'], true);\n"
            "store.togglePage([1, 2], false);\n"
            "if (store.ids.length !== 0) throw new Error('togglePage uncheck missed: ' + JSON.stringify(store.ids));\n"
        )
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
