"""Edge-case tests for the Academic Intelligence discovery system."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from academiq import migrations, schema
from academiq.discovery import service, store
from academiq.discovery.http import HttpError, HttpResponse
from starlette.testclient import TestClient

PROFESSOR_ID = "edge-professor"


def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


def fake_http_ok(url, **kw):
    return HttpResponse(200, url, {"content-type": "application/json"}, b'{"items":[],"results":[],"expanded-result":[],"message":{"items":[]}}')


class DiscoveryEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Path(self.tmp.name) / "edge.sqlite"
        make_db(self.db)
        service.ensure_ready(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_source_skipped(self):
        r = service.run_source(self.db, "no-such-source", http_get=fake_http_ok, limit=1)
        self.assertEqual(r["status"], "skipped")
        self.assertIn("not registered", r["error"].lower())

    def test_disabled_source_skipped_when_scheduled(self):
        conn = store.connect(self.db)
        conn.execute("UPDATE discovery_sources SET enabled=0 WHERE id='ror'")
        conn.commit()
        conn.close()
        out = service.run_sources(self.db, due=True, http_get=fake_http_ok, limit=1, trigger="scheduled")
        self.assertNotIn("ror", [r["source_id"] for r in out["runs"]])

    def test_disabled_source_still_runs_manually(self):
        conn = store.connect(self.db)
        conn.execute("UPDATE discovery_sources SET enabled=0 WHERE id='ror'")
        conn.commit()
        conn.close()
        r = service.run_source(self.db, "ror", http_get=fake_http_ok, limit=1, trigger="manual")
        self.assertEqual(r["status"], "completed")

    def test_recent_running_prevents_duplicate(self):
        conn = store.connect(self.db)
        store.start_run(conn, "ror", "ror", "university", "manual")
        conn.close()
        r = service.run_source(self.db, "ror", http_get=fake_http_ok, limit=1, trigger="manual")
        self.assertEqual(r["status"], "skipped")
        self.assertIn("started less", r["error"])

    def test_network_failure_recorded(self):
        def boom(url, **kw):
            raise HttpError(500, url, "server error")

        r = service.run_source(self.db, "ror", http_get=boom, limit=1)
        self.assertEqual(r["status"], "failed")
        self.assertIn("500", r["error"])
        conn = store.connect(self.db)
        src = store.get_source(conn, "ror")
        self.assertTrue(src["last_error"])
        conn.close()

    def test_invalid_schedule_rejected_at_app_layer(self):
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)
        try:
            from academiq.dashboard import app as appmod
            client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"},
                                client=("127.0.0.1", 51098), follow_redirects=False,
                                raise_server_exceptions=False)
            resp = client.post("/discovery/sources/ror/update", data={"enabled": "1", "schedule_days": "abc"})
            self.assertEqual(resp.status_code, 303)
            self.assertIn("Schedule%20days%20must%20be%20a%20number", resp.headers["location"])
            conn = store.connect(self.db)
            before = conn.execute("SELECT schedule_days FROM discovery_sources WHERE id='ror'").fetchone()[0]
            conn.close()
            good = client.post("/discovery/sources/ror/update", data={"enabled": "1", "schedule_days": str(before)})
            self.assertEqual(good.status_code, 303)
            self.assertIn("ran=saved", good.headers["location"])
        finally:
            os.environ.pop("ACADEMIQ_DB_PATH", None)

    def test_long_name_truncated(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "university", "external_id": "long", "name": "A" * 1000,
                "url": "http://x", "summary": "s", "confidence": 0.5}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        got = store.get_candidate(conn, cid)
        self.assertEqual(len(got["name"]), 500)
        conn.close()

    def test_unicode_roundtrip(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "professor", "external_id": "u1", "name": "José García",
                "university": "Universität München", "country": "DE", "url": "http://x",
                "summary": "résumé", "confidence": 0.7}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        got = store.get_candidate(conn, cid)
        self.assertEqual(got["name"], "José García")
        self.assertEqual(got["university"], "Universität München")
        conn.close()

    def test_unknown_candidate_review_fails(self):
        self.assertFalse(store.review_action(self.db, 999999, "approve")["ok"])
        self.assertFalse(store.review_action(self.db, 999999, "reject")["ok"])
        self.assertFalse(store.review_action(self.db, 999999, "edit", edits={"name": "x"})["ok"])

    def test_bogus_action_rejected(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "professor", "external_id": "p1", "name": "Dr X",
                "university": "U", "country": "", "url": "", "summary": "", "confidence": 0.5}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        self.assertFalse(store.review_action(self.db, cid, "not_an_action")["ok"])

    def test_edit_requires_fields(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "professor", "external_id": "p2", "name": "Dr Y",
                "university": "U", "country": "", "url": "", "summary": "", "confidence": 0.5}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        self.assertFalse(store.review_action(self.db, cid, "edit", edits={})["ok"])
        self.assertFalse(store.review_action(self.db, cid, "edit", edits={"foo": "bar"})["ok"])
        self.assertTrue(store.review_action(self.db, cid, "edit", edits={"name": "Dr Z", "notes": "n"})["ok"])

    def test_reapprove_fails(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "professor", "external_id": "p3", "name": "Dr A",
                "university": "U", "country": "", "url": "http://x", "summary": "", "confidence": 0.5}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        store.review_action(self.db, cid, "approve", note="first")
        self.assertFalse(store.review_action(self.db, cid, "approve", note="second")["ok"])

    def test_merge_requires_target(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "professor", "external_id": "p4", "name": "Dr B",
                "university": "U", "country": "", "url": "http://x", "summary": "", "confidence": 0.5}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        self.assertFalse(store.review_action(self.db, cid, "merge")["ok"])
        # A nonexistent merge target must be rejected; a real existing professor must be accepted.
        self.assertFalse(store.review_action(self.db, cid, "merge", merge_target="some-target")["ok"])
        conn = store.connect(self.db)
        conn.execute("INSERT INTO professors(id, professor, university, status, stage) VALUES ('existing-prof', 'Dr Existing', 'U', 'not_contacted', 'triaged')")
        conn.commit()
        conn.close()
        r = store.review_action(self.db, cid, "merge", merge_target="existing-prof")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["candidate"]["promoted_entity_id"], "existing-prof")
        self.assertEqual(r["candidate"]["matched_entity_id"], "existing-prof")

    def test_scholarship_promotion_unverified(self):
        conn = store.connect(self.db)
        cand = {"entity_type": "scholarship", "external_id": "s1", "name": "Schol",
                "university": "U", "country": "IR", "url": "http://example.com/s",
                "summary": "desc", "confidence": 0.6}
        cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        r = store.review_action(self.db, cid, "approve", note="ok")
        self.assertTrue(r["ok"])
        pid = r["candidate"]["promoted_entity_id"]
        conn = store.connect(self.db)
        row = conn.execute("SELECT verification_status, eligibility_status FROM scholarships WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["verification_status"], "unverified")
        self.assertEqual(row["eligibility_status"], "unknown")
        conn.close()

    def test_dashboard_routes(self):
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)
        try:
            from academiq.dashboard import app as appmod
            client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"},
                                client=("127.0.0.1", 51099), follow_redirects=False, raise_server_exceptions=False)
            self.assertEqual(client.get("/discovery").status_code, 200)
            self.assertEqual(client.get("/discovery/queue").status_code, 200)
            self.assertEqual(client.get("/discovery/sources").status_code, 200)
            self.assertEqual(client.get("/discovery/candidate/999999").status_code, 404)
            bad = TestClient(appmod.app, client=("203.0.113.7", 51100), follow_redirects=False, raise_server_exceptions=False)
            self.assertEqual(bad.get("/discovery").status_code, 403)
        finally:
            os.environ.pop("ACADEMIQ_DB_PATH", None)

    def test_candidate_filters(self):
        conn = store.connect(self.db)
        for et in ("professor", "university"):
            cand = {"entity_type": et, "external_id": et, "name": f"Name {et}",
                    "university": "U", "country": "DE", "url": "http://x", "summary": "", "confidence": 0.5}
            store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
        conn.close()
        conn = store.connect(self.db)
        profs = store.list_candidates(conn, {"entity_type": "professor"})
        self.assertEqual(len(profs), 1)
        self.assertEqual(profs[0]["entity_type"], "professor")
        conn.close()

    def test_configured_topics_used_as_query(self):
        import os
        old_cwd = os.getcwd()
        tmp = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmp, "profile.toml"), "w") as f:
                f.write('timezone = "UTC"\n\n[discovery]\ntopics = ["medical imaging", "radiology"]\n')
            os.chdir(tmp)
            db = Path(tmp) / "topics.sqlite"
            make_db(db)
            service.ensure_ready(db)

            def fh(url, **kw):
                return HttpResponse(200, url, {"content-type": "application/json"},
                                    b'{"results":[]}')

            r = service.run_source(db, "openalex_authors", http_get=fh, limit=2)
            self.assertEqual(r["status"], "completed")
            conn = store.connect(db)
            runs = store.recent_runs(conn, 1, "openalex_authors")
            conn.close()
            self.assertEqual(runs[0]["query"], "medical imaging OR radiology")
        finally:
            os.chdir(old_cwd)

    def test_bulk_review_action(self):
        conn = store.connect(self.db)
        ids = []
        for i in range(3):
            cand = {"entity_type": "professor", "external_id": f"b{i}", "name": f"Bulk {i}",
                    "university": "U", "country": "", "url": "http://x", "summary": "", "confidence": 0.5}
            cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
            ids.append(cid)
        conn.close()
        res = store.bulk_review_action(self.db, ids, "approve", note="bulk")
        self.assertTrue(res["ok"])
        self.assertEqual(res["succeeded"], 3)
        self.assertEqual(res["failed"], 0)
        conn = store.connect(self.db)
        for cid in ids:
            self.assertEqual(store.get_candidate(conn, cid)["review_status"], "approved")
        conn.close()
        # bulk reject on new set
        conn = store.connect(self.db)
        ids2 = []
        for i in range(2):
            cand = {"entity_type": "professor", "external_id": f"r{i}", "name": f"Rej {i}",
                    "university": "U", "country": "", "url": "http://x", "summary": "", "confidence": 0.5}
            cid, _ = store.stage_candidate(conn, cand, "ror", 1, "2026-01-01", None, None)
            ids2.append(cid)
        conn.close()
        res2 = store.bulk_review_action(self.db, ids2, "reject", note="nope")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["succeeded"], 2)
        # empty selection
        res3 = store.bulk_review_action(self.db, [], "approve")
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["processed"], 0)

    def test_digest_new_since_seen(self):
        conn = store.connect(self.db)
        self.assertEqual(store.new_candidates_since_seen(conn), 0)
        cid, _ = store.stage_candidate(conn, {"entity_type": "professor", "external_id": "d1", "name": "Digest",
                                            "university": "U", "country": "", "url": "http://x", "summary": "",
                                            "confidence": 0.5}, "ror", 1, "2026-01-01", None, None)
        conn.close()
        conn = store.connect(self.db)
        self.assertEqual(store.new_candidates_since_seen(conn), 1)
        store.mark_seen(conn)
        self.assertEqual(store.new_candidates_since_seen(conn), 0)
        conn.close()

    def test_idempotent_rerun(self):
        def fh(url, **kw):
            return HttpResponse(200, url, {"content-type": "application/json"},
                                b'{"items":[{"id":"r1","name":"Uni X","country":{"country_name":"DE"},'
                                b'"links":[{"type":"website","value":"https://x.example"}],"types":["education"],'
                                b'"names":[{"value":"Uni X"}]}]}')

        r1 = service.run_source(self.db, "ror", http_get=fh, limit=3)
        self.assertEqual(r1["status"], "completed")
        self.assertEqual(r1["stats"]["inserted"], 1)
        r2 = service.run_source(self.db, "ror", http_get=fh, limit=3)
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["stats"]["unchanged"], 1)
        self.assertEqual(r2["stats"]["inserted"], 0)


if __name__ == "__main__":
    unittest.main()
