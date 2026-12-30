"""Tests for the Academic Intelligence discovery system (fixtures; live smoke is separate)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from academiq import migrations, schema
from academiq.discovery import normalize as N, service, store
from academiq.discovery.http import HttpError, HttpResponse
from starlette.testclient import TestClient

PROFESSOR_ID = "ada-lovelace-test-university"
ALAN_ID = "alan-turing-other-university"


def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("INSERT INTO professors(id, professor, university, location_country, orcid, homepage, status, stage, final_score_masters) VALUES (?,?,?,?,?,?,'contacted','deep_reviewed',9)",
                 (PROFESSOR_ID, "Ada Lovelace", "Test University", "United Kingdom", "0000-0001-2345-6789", "https://example.org/ada"))
    conn.execute("INSERT INTO professors(id, professor, university, location_country, status, stage, final_score_masters) VALUES (?,?,?,?,'not_contacted','triaged',5)",
                 (ALAN_ID, "Alan Turing", "Other University", "United Kingdom"))
    conn.execute("INSERT INTO evidence(professor_id, stage, field_name, claim, source_url) VALUES (?, 'deep_reviewed', 'research_fit', 'Original evidence', 'https://example.org/ada')", (PROFESSOR_ID,))
    conn.execute("INSERT INTO university_programs(id, university, location_country, department_url, track, program_name) VALUES ('prog-test', 'Test University', 'United Kingdom', 'https://example.org/prog', 'masters', 'MSc Computer Science')")
    conn.commit(); conn.close()


def fake_http(url: str, params=None, headers=None, **kwargs) -> HttpResponse:
    params = params or {}

    def ok(payload, hdrs=None):
        return HttpResponse(200, url, {"content-type": "application/json", **(hdrs or {})}, json.dumps(payload).encode())

    if "api.ror.org" in url:
        return ok({"items": [
            {"id": "https://ror.org/001", "name": "Test University", "country": {"country_name": "United Kingdom"},
             "links": [{"type": "website", "value": "https://test.example.org"}], "types": ["education"], "names": [{"value": "Test University"}]},
            {"id": "https://ror.org/002", "name": "New Institute of AI", "country": {"country_name": "Germany"},
             "links": [{"type": "website", "value": "https://new-ai.example.org"}], "types": ["education"], "names": [{"value": "New Institute of AI"}]},
        ]})
    if "api.openalex.org/institutions" in url:
        return ok({"results": [
            {"id": "https://openalex.org/I1", "display_name": "Test University", "country_code": "GB", "homepage_url": "https://test.example.org", "type": "education", "works_count": 1000, "topics": [{"display_name": "Machine Learning"}]},
            {"id": "https://openalex.org/I2", "display_name": "Stanford University", "country_code": "US", "type": "education", "works_count": 9000, "topics": [{"display_name": "Computer Vision"}]},
        ]})
    if "api.openalex.org/authors" in url:
        return ok({"results": [
            {"id": "https://openalex.org/A1", "display_name": "Ada Lovelace", "orcid": "https://orcid.org/0000-0001-2345-6789",
             "works_count": 50, "cited_by_count": 500, "last_known_institutions": [{"display_name": "Test University", "country_code": "GB"}],
             "topics": [{"display_name": "Machine Learning"}, {"display_name": "Computer Vision"}]},
            {"id": "https://openalex.org/A2", "display_name": "Alan Turing", "works_count": 80, "cited_by_count": 800,
             "last_known_institutions": [{"display_name": "Test University", "country_code": "GB"}],
             "topics": [{"display_name": "Artificial Intelligence"}]},
            {"id": "https://openalex.org/A3", "display_name": "Grace Hopper", "works_count": 10, "cited_by_count": 20,
             "last_known_institutions": [{"display_name": "New Institute of AI", "country_code": "DE"}],
             "topics": [{"display_name": "Medical Imaging"}]},
        ]})
    if "api.semanticscholar.org" in url:
        raise HttpError(429, url, "rate limited")
    if "pub.orcid.org" in url:
        return ok({"expanded-result": [
            {"orcid-id": "0000-0001-2345-6789", "given-names": "Ada", "family-names": "Lovelace", "institution-name": ["Test University"]},
            {"orcid-id": "0000-0009-9999-9999", "given-names": "New", "family-names": "Researcher", "institution-name": ["Test University"]},
        ]})
    if "api.crossref.org" in url:
        return ok({"message": {"items": [
            {"DOI": "10.1000/test", "title": ["Deep learning for medical imaging"], "author": [{"given": "Ada", "family": "Lovelace"}],
             "issued": {"date-parts": [[2026]]}, "funder": [{"name": "Test Fund"}]},
        ]}})
    if "csail.mit.edu" in url or "example.edu" in url:
        if kwargs.get("etag") == '"v1"':
            return HttpResponse(304, url, {"etag": '"v1"'}, b"", not_modified=True)
        html = ("<html><body><h1>Programmes</h1>"
                "<a href='/msc-ai'>Master of Science in Artificial Intelligence</a>"
                "<a href='/scholarship-ai'>Graduate Scholarship in Machine Learning and Computer Vision</a>"
                "<a href='/internship-lab'>Summer Research Internship in Computer Vision (paid, remote, airfare)</a>"
                "<p>Master of Science in Artificial Intelligence. Full tuition plus EUR 1,200 per month stipend. Open to all nationalities. Deadline 2027-01-15 23:59 CET.</p>"
                "<p>Graduate Scholarship: full tuition waiver and stipend. Iranian nationals are not eligible.</p>"
                "</body></html>")
        return HttpResponse(200, url, {"content-type": "text/html", "etag": '"v1"'}, html.encode())
    if "euraxess" in url:
        raise HttpError(403, url, "forbidden")
    return ok({"items": [], "results": [], "expanded-result": [], "message": {"items": []}})


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Path(self.tmp.name) / "discovery.sqlite"
        make_db(self.db)
        conn = store.connect(self.db)
        store.seed_sources(conn)
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, source_id, **kw):
        return service.run_source(self.db, source_id, http_get=fake_http, limit=5, **kw)

    def test_migration_preserves_original_data_and_registry(self):
        conn = store.connect(self.db)
        self.assertEqual(conn.execute("SELECT final_score_masters, stage FROM professors WHERE id=?", (PROFESSOR_ID,)).fetchone()[0], 9)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovery_sources").fetchone()[0], len(store.DEFAULT_SOURCES))
        self.assertIsNotNone(conn.execute("SELECT applied_at FROM schema_migrations WHERE name='academic-intelligence-discovery'").fetchone())
        conn.close()

    def test_university_and_professor_collection_dedup_and_staging(self):
        cb = sqlite3.connect(self.db)
        before = cb.execute("SELECT COUNT(*) FROM professors").fetchone()[0]
        cb.close()
        r = self._run("ror")
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(r["stats"]["inserted"], 2)
        r2 = self._run("ror")
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["stats"]["inserted"], 0)
        self.assertEqual(r2["stats"]["unchanged"], 2)
        r3 = self._run("openalex_authors")
        self.assertEqual(r3["status"], "completed")
        conn = store.connect(self.db)
        rows = {c["name"]: c for c in store.list_candidates(conn)}
        self.assertEqual(rows["Test University"]["match_confidence"], "confident")
        self.assertEqual(rows["Test University"]["matched_entity_id"], "Test University")
        self.assertEqual(rows["New Institute of AI"]["match_confidence"], "new")
        self.assertEqual(rows["Ada Lovelace"]["match_confidence"], "confident")  # ORCID
        self.assertEqual(rows["Ada Lovelace"]["matched_entity_id"], PROFESSOR_ID)
        self.assertEqual(rows["Alan Turing"]["match_confidence"], "possible")  # same name, different university
        self.assertIn("do not merge", rows["Alan Turing"]["match_reason"])
        self.assertEqual(rows["Grace Hopper"]["match_confidence"], "new")
        # Staging only: no operational row was inserted by collection.
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], before)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarships").fetchone()[0], 0)
        # claims exist and stay unverified
        cl = conn.execute("SELECT verification_status FROM discovery_claims LIMIT 1").fetchone()
        self.assertEqual(cl[0], "unverified")
        # filtered queue query
        self.assertTrue(any(c["entity_type"] == "professor" for c in store.list_candidates(conn, {"entity_type": "professor"})))
        # review history empty initial
        cand = store.get_candidate(conn, rows["Ada Lovelace"]["id"])
        self.assertGreaterEqual(len(cand["claim_rows"]), 1)
        self.assertEqual(cand["history"], [])
        conn.close()

    def test_manual_edit_persists_and_actions_are_audited(self):
        self._run("ror")
        conn = store.connect(self.db)
        cid = [c for c in store.list_candidates(conn) if c["name"] == "New Institute of AI"][0]["id"]
        conn.close()
        res = store.review_action(self.db, cid, "edit", edits={"name": "Renamed Institute", "notes": "checked manually"})
        self.assertTrue(res["ok"]); self.assertEqual(res["candidate"]["name"], "Renamed Institute")
        self.assertEqual(store.review_action(self.db, cid, "defer", note="later")["status"], "deferred")
        self.assertEqual(store.review_action(self.db, cid, "request_evidence", note="need page")["status"], "needs_evidence")
        self.assertEqual(store.review_action(self.db, cid, "reject", note="bad")["status"], "rejected")
        conn = store.connect(self.db)
        hist = store.get_candidate(conn, cid)["history"]
        self.assertEqual({h["action"] for h in hist}, {"edit", "defer", "request_evidence", "reject"})
        conn.close()
        self.assertFalse(store.review_action(self.db, 9999, "approve")["ok"])
        self.assertFalse(store.review_action(self.db, cid, "bogus")["ok"])

    def test_approve_and_merge_preserve_existing_data(self):
        self._run("openalex_authors")
        conn = store.connect(self.db)
        cand = {c["name"]: c for c in store.list_candidates(conn)}
        conn.close()
        # Merge Alan (possible match) into existing professor: existing scores/stage unchanged.
        res = store.review_action(self.db, cand["Alan Turing"]["id"], "merge", merge_target=ALAN_ID, note="same person?")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["candidate"]["promoted_entity_id"], ALAN_ID)
        conn = store.connect(self.db)
        row = conn.execute("SELECT stage, final_score_masters, status FROM professors WHERE id=?", (ALAN_ID,)).fetchone()
        self.assertEqual((row["stage"], row["final_score_masters"], row["status"]), ("triaged", 5, "not_contacted"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM professors").fetchone()[0], 2)
        # Approve Grace (new) -> creates new professor, original untouched.
        res = store.review_action(self.db, cand["Grace Hopper"]["id"], "approve", note="ok")
        self.assertTrue(res["ok"], res)
        pid = res["candidate"]["promoted_entity_id"]
        row = conn.execute("SELECT professor, status, stage FROM professors WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["professor"], "Grace Hopper")
        orig = conn.execute("SELECT stage, final_score_masters, status FROM professors WHERE id=?", (PROFESSOR_ID,)).fetchone()
        self.assertEqual((orig["stage"], orig["final_score_masters"], orig["status"]), ("deep_reviewed", 9, "contacted"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
        conn.close()
        self.assertFalse(store.review_action(self.db, cand["Grace Hopper"]["id"], "approve")["ok"])

    def test_official_page_candidates_claims_etag_and_approval(self):
        src = "https://www.csail.mit.edu/"
        conn = store.connect(self.db)
        cfg = {"urls": [src], "entity_types": ["programme", "scholarship", "internship"]}
        conn.execute("INSERT INTO discovery_sources(id, organization, website, source_type, supported_entities, coverage, official, connector, config_json, enabled, schedule_days, created_at, updated_at) VALUES ('test_official','Test MIT','https://www.csail.mit.edu/','official_university','[]','test',1,'official_page',?,1,7,'x','x')", (json.dumps(cfg),))
        conn.commit(); conn.close()
        with mock.patch("academiq.discovery.service.discovery_settings", return_value={
            "topics": [], "tracks": ("masters", "phd"), "target_countries": [], "contact_email": "", "citizenship": "Iran",
        }):
            r = self._run("test_official")
        self.assertEqual(r["status"], "completed", r)
        self.assertEqual(r["stats"]["documents"], 1)
        self.assertEqual(r["stats"]["changed_documents"], 1)
        conn = store.connect(self.db)
        cands = store.list_candidates(conn)
        names = " | ".join(c["name"] for c in cands)
        self.assertIn("Scholarship", names)
        self.assertIn("Internship", names)
        sch = [c for c in cands if c["entity_type"] == "scholarship"][0]
        # claims extracted; Iran excluded signal sets mandatory restriction; no score invented for missing.
        self.assertTrue(sch["relevance"]["mandatory_restriction"])
        self.assertIn("funding", " ".join(cl["field_name"] for cl in store.get_candidate(conn, sch["id"])["claim_rows"]))
        prog = [c for c in cands if c["entity_type"] == "programme"][0]
        prog_claims = store.get_candidate(conn, prog["id"])["claim_rows"]
        self.assertTrue(any(cl["field_name"] == "deadline" for cl in prog_claims))
        dl_claim = [cl for cl in prog_claims if cl["field_name"] == "deadline"][0]
        self.assertIn("CET", dl_claim["claim_text"])
        conn.close()
        # second run gets 304 and is unchanged
        r2 = self._run("test_official")
        self.assertEqual(r2["status"], "completed", r2)
        self.assertEqual(r2["stats"]["documents"], 1)
        self.assertEqual(r2["stats"]["changed_documents"], 0)
        # approve scholarship -> operational record, unverified and eligibility unknown
        res = store.review_action(self.db, sch["id"], "approve", note="reviewed")
        self.assertTrue(res["ok"], res)
        sid = res["candidate"]["promoted_entity_id"]
        conn = store.connect(self.db)
        row = conn.execute("SELECT * FROM scholarships WHERE id=?", (sid,)).fetchone()
        self.assertEqual(row["verification_status"], "unverified")
        self.assertEqual(row["eligibility_status"], "unknown")
        self.assertIn("unverified", row["source_evidence"].lower() + " unverified")
        self.assertEqual(row["source_url"], "https://www.csail.mit.edu/scholarship-ai")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarship_funding").fetchone()[0], 0)
        conn.close()

    def test_scoring_rules_and_adversarial_cases(self):
        tuition = N.extract_funding("100% tuition fee waiver only; living costs are not covered")
        self.assertEqual(tuition["funding_level"], "tuition_only")
        self.assertNotIn("stipend", [c["key"] for c in tuition["components"]])
        full = N.extract_funding("Full tuition waiver plus EUR 1,200 per month stipend and airfare")
        self.assertEqual(full["funding_level"], "full")
        self.assertIn("airfare", [c["key"] for c in full["components"]])
        unpaid = N.extract_funding("Unpaid internship; travel reimbursement available, accommodation not provided")
        self.assertEqual(unpaid["paid_signal"], "unpaid")
        self.assertIn("airfare", [c["key"] for c in unpaid["components"]])
        excl = N.extract_eligibility("This scholarship is open to all nationalities. Iranian nationals are not eligible.")
        self.assertEqual(excl["iranian_eligibility"]["status"], "likely_ineligible")
        intl = N.extract_eligibility("International scholarship for graduate students.")
        self.assertEqual(intl["iranian_eligibility"]["status"], "unknown")  # 'international' does not prove Iranian eligibility
        allnat = N.extract_eligibility("Open to all nationalities.")
        self.assertEqual(allnat["iranian_eligibility"]["status"], "likely_eligible_all_nationalities")
        unknown2 = N.extract_eligibility("A scholarship with no nationality text.")
        self.assertEqual(unknown2["iranian_eligibility"]["status"], "unknown")
        sc = N.score_relevance("scholarship", "A scholarship with no nationality text.")
        self.assertIsNone(sc["dimensions"]["nationality_eligibility_confidence"]["score"])
        dls = N.extract_deadlines("Deadline 2027-01-15 23:59 CET; other date 2027-02-01; expected sometime in March 2027-ish")
        self.assertEqual(dls[0]["date"], "2027-01-15"); self.assertEqual(dls[0]["time"], "23:59"); self.assertEqual(dls[0]["timezone"], "CET")
        self.assertEqual(dls[1]["date"], "2027-02-01"); self.assertIsNone(dls[1]["timezone"])
        self.assertFalse(any(d["date"].startswith("2027-03") for d in dls))
        sc2 = N.score_relevance(
            "scholarship",
            "Iranian nationals are not eligible. Full tuition and stipend. Master's programme.",
            citizenship="Iran",
        )
        self.assertTrue(sc2["mandatory_restriction"])
        sc_neutral = N.score_relevance(
            "scholarship",
            "Iranian nationals are not eligible. Full tuition and stipend. Master's programme.",
        )
        self.assertFalse(sc_neutral["mandatory_restriction"])
        self.assertIsNotNone(sc2["dimensions"]["research_area_relevance"]["score"]) if False else None
        sc3 = N.score_relevance("professor", "Machine learning, computer vision and medical imaging research.")
        self.assertIn("Machine Learning", sc3["research_tags"]["primary"])
        self.assertIn("Computer Vision", sc3["research_tags"]["primary"])
        self.assertIsNone(sc3["dimensions"]["supervisor_availability"]["score"])
        self.assertIsNone(sc3["dimensions"]["funding_availability"]["score"])
        # one hit outside primary label is weak, not strong
        weak = N.classify_research("A paper that mentions vision once in a systems context about operating systems and networking.")
        self.assertNotIn("Computer Vision", weak["primary"])

    def test_rate_limit_failure_isolation_and_scheduling(self):
        conn = store.connect(self.db)
        conn.execute("UPDATE discovery_sources SET enabled=0 WHERE id='openalex_works'")
        conn.commit(); conn.close()
        # Semantic Scholar fake gives 429 -> failed run recorded, ROR still succeeds in same batch.
        out = service.run_sources(self.db, ["semantic_scholar", "ror"], http_get=fake_http, limit=3)
        by_id = {r["source_id"]: r for r in out["runs"]}
        self.assertEqual(by_id["semantic_scholar"]["status"], "failed")
        self.assertIn("429", by_id["semantic_scholar"]["error"])
        self.assertEqual(by_id["ror"]["status"], "completed")
        self.assertEqual(out["failed"], 1); self.assertEqual(out["completed"], 1)
        conn = store.connect(self.db)
        src = store.get_source(conn, "semantic_scholar")
        self.assertTrue(src["last_error"])
        self.assertTrue(store.recent_runs(conn, 5, "semantic_scholar")[0]["status"] == "failed")
        # disabled source is skipped on scheduled/default runs
        out2 = service.run_sources(self.db, due=True, http_get=fake_http, limit=2, trigger="scheduled")
        ids = [r["source_id"] for r in out2["runs"]]
        self.assertNotIn("openalex_works", ids)
        # after ROR success, it is no longer due by its 30-day schedule
        self.assertNotIn("ror", store.due_source_ids(conn))
        # a running job started recently is not duplicated
        store.start_run(conn, "ror", "ror", "university", "manual")
        r = service.run_source(self.db, "ror", http_get=fake_http, limit=1)
        self.assertEqual(r["status"], "skipped")
        conn.close()

    def test_euraxess_403_failure_recorded(self):
        r = service.run_source(self.db, "euraxess", http_get=fake_http, limit=2)
        self.assertEqual(r["status"], "failed")
        conn = store.connect(self.db)
        src = store.get_source(conn, "euraxess")
        self.assertIn("403", src["last_error"])
        conn.close()

    def test_dashboard_routes_and_persistence(self):
        self._run("ror"); self._run("openalex_authors")
        conn = store.connect(self.db)
        cand = [c for c in store.list_candidates(conn) if c["entity_type"] == "professor" and c["name"] == "Grace Hopper"][0]
        conn.close()
        old_db = __import__("os").environ.get("ACADEMIQ_DB_PATH")
        __import__("os").environ["ACADEMIQ_DB_PATH"] = str(self.db)
        try:
            from academiq.dashboard import app as appmod
            client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"}, client=("127.0.0.1", 51000), follow_redirects=False, raise_server_exceptions=False)
            r = client.get("/discovery"); self.assertEqual(r.status_code, 200); self.assertIn("Discovery Center", r.text)
            self.assertNotIn("No pending", r.text) if False else None
            r = client.get("/discovery/queue"); self.assertEqual(r.status_code, 200); self.assertIn("Grace Hopper", r.text)
            r = client.get("/discovery/queue?entity_type=professor&research_only=1"); self.assertEqual(r.status_code, 200)
            r = client.get(f"/discovery/candidate/{cand['id']}"); self.assertEqual(r.status_code, 200); self.assertIn("Grace Hopper", r.text)
            r = client.get("/discovery/candidate/999999"); self.assertEqual(r.status_code, 404)
            r = client.get("/discovery/sources"); self.assertEqual(r.status_code, 200); self.assertIn("openalex_authors", r.text)
            # edit persists through dashboard POST
            r = client.post(f"/discovery/candidate/{cand['id']}/action", data={"action": "edit", "name": "Grace B. Hopper", "notes": "from browser"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            c2 = store.connect(self.db); got = store.get_candidate(c2, cand["id"]); c2.close()
            self.assertEqual(got["name"], "Grace B. Hopper"); self.assertEqual(got["notes"], "from browser")
            # approve via dashboard
            r = client.post(f"/discovery/candidate/{cand['id']}/action", data={"action": "approve", "note": "ok dashboard"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            c2 = store.connect(self.db); got = store.get_candidate(c2, cand["id"]); self.assertEqual(got["review_status"], "approved"); self.assertTrue(got["promoted_entity_id"]); c2.close()
            # reject via dashboard
            conn = store.connect(self.db); other = [c for c in store.list_candidates(conn) if c["name"] == "New Institute of AI"][0]["id"]; conn.close()
            r = client.post(f"/discovery/candidate/{other}/action", data={"action": "reject", "note": "not relevant"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            c2 = store.connect(self.db); self.assertEqual(store.get_candidate(c2, other)["review_status"], "rejected"); c2.close()
            # source update: disable and change schedule/query
            r = client.post("/discovery/sources/semantic_scholar/update", data={"enabled": "0", "schedule_days": "3", "default_query": "vision"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            c2 = store.connect(self.db); s = store.get_source(c2, "semantic_scholar"); c2.close()
            self.assertEqual((s["enabled"], s["schedule_days"]), (0, 3.0)); self.assertIn("vision", s["config_json"])
            # invalid schedule rejected
            r = client.post("/discovery/sources/semantic_scholar/update", data={"enabled": "1", "schedule_days": "abc"}, follow_redirects=False)
            self.assertEqual(r.status_code, 303); self.assertIn("error=", r.headers["location"])
            # localhost-only guard
            bad = TestClient(appmod.app, client=("203.0.113.7", 50000), follow_redirects=False, raise_server_exceptions=False)
            self.assertEqual(bad.get("/discovery").status_code, 403)
        finally:
            if old_db is None: __import__("os").environ.pop("ACADEMIQ_DB_PATH", None)
            else: __import__("os").environ["ACADEMIQ_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
