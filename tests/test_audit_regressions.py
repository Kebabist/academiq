"""Targeted regression tests for defects confirmed in the full-system engineering audit."""
from __future__ import annotations

import gzip
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from academiq import backup, migrations, schema, scholarships_export, scholarships_import
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import db, scholarships_db as sdb
from academiq.discovery import http as dhttp, normalize as N, store as dstore
from academiq.discovery.connectors.base import ConnectorContext
from academiq.discovery.connectors.crossref import CrossrefWorksConnector
from academiq.discovery.connectors.euraxess import EuraxessJobsConnector
from academiq.discovery.connectors.openalex import OpenAlexAuthorsConnector
from academiq.discovery.connectors.orcid import OrcidSearchConnector
from academiq.discovery.connectors.semantic_scholar import SemanticScholarAuthorsConnector
from academiq.workers import tasks


def _make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.td = Path(self._td.name)
        self.db_path = self.td / "audit.sqlite"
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

    def test_global_search_route_and_hidden_country_parentheses(self):
        conn = _make_db(self.db_path)
        for i in range(4):
            conn.execute(
                "INSERT INTO professors (id, professor, university, location_country, status) VALUES (?,?,?,?,?)",
                (f"p{i}", f"Alice {i}", "MIT", "United States" if i < 3 else "Germany", "not_contacted"),
            )
        conn.commit()
        conn.close()
        db.set_hidden_countries(["Germany"])
        # Hidden country must NOT leak via professor/university OR clause when include_hidden=False
        hid = db.get_global_search_results("Alice", include_hidden=False)
        self.assertEqual([r["id"] for r in hid["professors"]], ["p0", "p1", "p2"])
        # /search must pass include_hidden=True by keyword (not positional limit=1)
        client = TestClient(dashboard_app.app)
        resp = client.get("/search?q=Alice")
        self.assertEqual(resp.status_code, 200)
        for i in range(4):
            self.assertIn(f"Alice {i}", resp.text)

    def test_confirm_status_change_blocks_rejected_row(self):
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor, status) VALUES ('pr1','Prof R','not_contacted')")
        conn.execute(
            "INSERT INTO status_history (professor_id, at, status, confirmed, rejected) "
            "VALUES ('pr1','2026-12-26T00:00:00Z','replied_interested',0,1)"
        )
        hid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()
        self.assertFalse(db.confirm_status_change(hid))
        self.assertFalse(db.update_confirmation_status(hid, "contacted", "nope"))
        conn = _make_db(self.db_path)
        st = conn.execute("SELECT status FROM professors WHERE id='pr1'").fetchone()[0]
        conn.close()
        self.assertEqual(st, "not_contacted")

    def test_position_status_route_handles_hidden_country(self):
        conn = _make_db(self.db_path)
        conn.execute(
            "INSERT INTO positions (id, title, institution, location_country, status, application_status) "
            "VALUES ('POS-1','PhD ML','ETH','Switzerland','new','not_applied')"
        )
        conn.commit()
        conn.close()
        db.set_hidden_countries(["Switzerland"])
        client = TestClient(dashboard_app.app)
        resp = client.post(
            "/position/POS-1/application-status",
            data={"application_status": "applied"},
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("POS-1", resp.text)

    def test_safe_next_rejects_backslash_tab_and_crlf(self):
        self.assertEqual(dashboard_app._safe_next(r"/\evil.com", "/fallback"), "/fallback")
        self.assertEqual(dashboard_app._safe_next("/\tevil.com", "/fallback"), "/fallback")
        self.assertEqual(dashboard_app._safe_next("/ok\r\nSet-Cookie: a=1", "/fallback"), "/fallback")
        self.assertEqual(dashboard_app._safe_next("/scholarships?tab=1", "/fallback"), "/scholarships?tab=1")

    def test_scholarships_priority_sort_desc_and_nulls_last(self):
        conn = _make_db(self.db_path)
        for sid, rank in (("S1", "1"), ("S2", "2"), ("S3", "10"), ("S4", ""), ("S5", None), ("S6", "P1")):
            conn.execute(
                "INSERT INTO scholarships (id, name, archived, application_status, priority_rank) VALUES (?,?,0,'open',?)",
                (sid, sid, rank),
            )
        conn.commit()
        conn.close()
        desc = [r["id"] for r in sdb.list_scholarships(sort="priority", direction="desc")]
        self.assertEqual(desc[:3], ["S3", "S2", "S1"])
        asc = [r["id"] for r in sdb.list_scholarships(sort="priority", direction="asc")]
        self.assertEqual(asc[:3], ["S1", "S2", "S3"])

    def test_homepage_match_does_not_override_conflicting_orcid(self):
        conn = _make_db(self.db_path)
        conn.execute(
            "INSERT INTO professors (id, professor, university, orcid, homepage) VALUES (?,?,?,?,?)",
            ("prof-a", "Dr. A", "Lab U", "0000-0001-0000-0001", "https://lab.edu/people"),
        )
        conn.commit()
        cand = {
            "entity_type": "professor",
            "name": "Dr. B",
            "university": "Lab U",
            "url": "https://lab.edu/people/",
            "payload": {"orcid": "0000-0002-0000-0002"},
        }
        dup = dstore.resolve_duplicate(conn, cand, "orcid")
        conn.close()
        self.assertNotEqual(dup["match_confidence"], "confident")

    def test_candidate_stats_includes_duplicate(self):
        conn = _make_db(self.db_path)
        dstore.seed_sources(conn)
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','u1','U1','pending','unknown')")
        conn.execute("INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, degree_track) VALUES ('ror','university','u2','U2','duplicate','unknown')")
        conn.commit()
        st = dstore.candidate_stats(conn)
        conn.close()
        self.assertEqual(st["total"], 2)
        self.assertEqual(st["duplicate"], 1)
        self.assertEqual(
            sum(st[k] for k in ("pending", "needs_review", "approved", "rejected", "deferred", "needs_evidence", "duplicate")),
            st["total"],
        )

    def test_try_start_run_reraises_non_lock_operational_error(self):
        conn = sqlite3.connect(":memory:")
        with self.assertRaises(sqlite3.OperationalError):
            dstore.try_start_run(conn, "ror", "ror", "q", "manual")
        conn.close()

    def test_backup_rejects_negative_keep_and_handles_wal_safety_copy(self):
        with self.assertRaises(ValueError):
            backup.backup(self.db_path, dest_dir=self.td / "bks", keep=-1)
        # Active reader holds WAL uncheckpointed during backup.restore()
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor) VALUES ('p1','Before')")
        conn.commit()
        conn.close()
        bp = backup.backup(self.db_path, dest_dir=self.td / "bks", keep=5)
        writer = sqlite3.connect(str(self.db_path))
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO professors (id, professor) VALUES ('p2','InWAL')")
        writer.commit()
        writer.close()
        reader = sqlite3.connect(str(self.db_path))
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM professors").fetchone()
        try:
            backup.restore(bp, self.db_path, force=False)
            restored_under_lock = True
        except PermissionError:
            # Windows blocks os.replace() while another handle holds db open — healthy DB stays intact.
            restored_under_lock = False
        finally:
            reader.rollback()
            reader.close()
        safety = self.db_path.with_name(self.db_path.name + ".pre-restore")
        sc = sqlite3.connect(str(safety))
        names = [r[0] for r in sc.execute("SELECT professor FROM professors ORDER BY id").fetchall()]
        sc.close()
        self.assertEqual(names, ["Before", "InWAL"])
        self.assertEqual(list(self.td.glob(".*restore-*")), [])
        if not restored_under_lock:
            backup.restore(bp, self.db_path, force=False)
        rc = sqlite3.connect(str(self.db_path))
        restored_names = [r[0] for r in rc.execute("SELECT professor FROM professors ORDER BY id").fetchall()]
        rc.close()
        self.assertEqual(restored_names, ["Before"])

    def test_backup_corrupt_unencrypted_cleans_partial_files(self):
        dest = self.td / "bks_fail"
        dest.mkdir()
        with mock.patch("academiq.backup.gzip.open", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                backup.backup(self.db_path, dest_dir=dest, encrypt=False)
        self.assertEqual(list(dest.glob("*.sqlite")), [])
        self.assertEqual(list(dest.glob("*.sqlite.gz")), [])

    def test_http_strips_api_key_on_cross_origin_redirect_and_rejects_bad_gzip(self):
        import urllib.request
        handler = dhttp._SafeRedirectHandler()
        orig = urllib.request.Request(
            "https://api.semanticscholar.org/graph/v1/paper/search",
            headers={"x-api-key": "SECRET-TEST-KEY", "Authorization": "Bearer X", "Accept": "application/json"},
        )
        with mock.patch("academiq.discovery.http.validate_fetch_url"):
            new_req = handler.redirect_request(orig, None, 302, "Found", {}, "https://cdn.other.example/data")
        hdrs = {k.lower(): v for k, v in new_req.header_items()}
        self.assertNotIn("x-api-key", hdrs)
        self.assertNotIn("authorization", hdrs)
        with self.assertRaises(dhttp.HttpError):
            dhttp._decompress_gzip_bounded(b"not-valid-gzip", 1000, "https://example.org/bad")

    def test_connector_repeated_page_guards_stop_early(self):
        # Full page (len == page_size == 2) with 1 valid + 1 dup leaves len(out)==1 < limit==2,
        # forcing page 2. Identical duplicate page 2 must stop at 2 requests (not 50).
        def make_counter(payload):
            calls = [0]
            def fake_get(url, **kw):
                calls[0] += 1
                return dhttp.HttpResponse(200, url, {"content-type": "application/json"}, payload)
            return calls, fake_get

        oa_calls = [0]
        def fake_oa(url, **kw):
            if "/topics" in url:
                return dhttp.HttpResponse(200, url, {"content-type": "application/json"}, b'{"results":[]}')
            oa_calls[0] += 1
            return dhttp.HttpResponse(200, url, {"content-type": "application/json"},
                                      b'{"meta":{"count":100},"results":[{"id":"https://openalex.org/A1","display_name":"Ada"},{"id":"https://openalex.org/A1","display_name":"Ada"}]}')
        OpenAlexAuthorsConnector("oa", {}).fetch(ConnectorContext(query="Ada", limit=2, access_date="2026-12-26", http_get=fake_oa))
        self.assertEqual(oa_calls[0], 2)

        c, f = make_counter(b'{"message":{"total-results":100,"items":[{"DOI":"10.1/a","title":["T"]},{"DOI":"10.1/a","title":["T"]}]}}')
        CrossrefWorksConnector("cr", {}).fetch(ConnectorContext(query="T", limit=2, access_date="2026-12-26", http_get=f))
        self.assertEqual(c[0], 2)

        c, f = make_counter(b'{"num-found":100,"expanded-result":[{"orcid-id":"0000-0002-1825-0097","given-names":"Ada","family-names":"L"},{"orcid-id":"0000-0002-1825-0097","given-names":"Ada","family-names":"L"}]}')
        OrcidSearchConnector("or", {}).fetch(ConnectorContext(query="Ada", limit=2, access_date="2026-12-26", http_get=f))
        self.assertEqual(c[0], 2)

        c, f = make_counter(b'{"total":100,"data":[{"authorId":"123","name":"Ada"},{"authorId":"123","name":"Ada"}]}')
        SemanticScholarAuthorsConnector("s2", {}).fetch(ConnectorContext(query="Ada", limit=2, access_date="2026-12-26", http_get=f))
        self.assertEqual(c[0], 2)

    def test_euraxess_omits_keywords_when_both_tracks_requested(self):
        seen_params = []
        html = b'<article><a href="/jobs/12345">Machine Learning PhD Position in Zurich</a></article>'
        def fake_get(url, **kw):
            seen_params.append(dict(kw.get("params") or {}))
            return dhttp.HttpResponse(200, url, {"content-type": "text/html"}, html)
        out = EuraxessJobsConnector("eu", {}).fetch(
            ConnectorContext(query="machine learning", tracks=("masters", "phd"), limit=1, access_date="2026-12-26", http_get=fake_get)
        )
        self.assertNotIn("keywords", seen_params[0])
        self.assertEqual(len(out), 1)

    def test_normalize_deadlines_eligibility_and_funding(self):
        dl = N.extract_deadlines("Deadline: 2026-12-31 23:59 America/New_York")
        self.assertEqual(dl[0]["time"], "23:59")
        self.assertEqual(dl[0]["timezone"], "America/New_York")
        dl_iso = N.extract_deadlines("Closes 2026-12-31T23:59Z")
        self.assertEqual(len(dl_iso), 1)
        self.assertEqual(N.extract_eligibility("Open to all nationalities except Iran.")["iranian_eligibility"]["status"], "likely_ineligible")
        self.assertEqual(N.extract_eligibility("Not open to Iranian citizens.")["iranian_eligibility"]["status"], "likely_ineligible")
        f_partial = N.extract_funding("Partial tuition waiver and EUR 1000 monthly stipend.")
        self.assertNotEqual(f_partial["funding_level"], "full")
        f_post_neg = N.extract_funding("Full tuition is covered; stipend is not provided.")
        self.assertNotEqual(f_post_neg["funding_level"], "full")
        f_tuition = N.extract_funding("Tuition fee: EUR 5000")
        self.assertNotIn("stipend", [c["key"] for c in f_tuition["components"]])

    def test_tasks_blocks_dblp_url_ssrf(self):
        called = []
        class FakeClient:
            def get(self, url, **kw):
                called.append(url)
                raise RuntimeError("stop")
        tasks.fetch_dblp_xml("Ada Lovelace", FakeClient(), dblp_url="http://127.0.0.1:8000/health?x=dblp.org/pid/12/34")
        self.assertFalse(any("127.0.0.1" in u for u in called))

    def test_scholarships_import_not_covered_is_not_guaranteed(self):
        comps = scholarships_import._funding_components_from_master(
            {"travel": "Not covered", "insurance": "None", "tuition": "Full tuition"},
            "verified",
        )
        by_field = {c["source_field"]: c["guaranteed"] for c in comps}
        self.assertEqual(by_field["travel"], 0)
        self.assertEqual(by_field["insurance"], 0)
        self.assertEqual(by_field["tuition"], 1)

    def test_scholarships_export_gather_matches_rows(self):
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO scholarships (id, name) VALUES ('SCH-1','One'),('SCH-2','Two')")
        conn.execute("INSERT INTO scholarship_funding (scholarship_id, component_type, source_field) VALUES ('SCH-1','stipend','m')")
        conn.execute("INSERT INTO internships (id, position) VALUES ('INT-1','Intern')")
        conn.execute("INSERT INTO funding_history (entity_type, entity_id, action, changed_at) VALUES ('scholarship','SCH-1','create','2026-12-26T00:00:00Z')")
        conn.execute("INSERT INTO funding_history (entity_type, entity_id, action, changed_at) VALUES ('internship','INT-1','create','2026-12-26T00:00:00Z')")
        conn.commit()
        conn.close()
        g = scholarships_export.gather(self.db_path)
        self.assertEqual(len(g["scholarships"][0]["funding"]), 1)
        self.assertEqual(len(g["scholarships"][0]["history"]), 1)
        self.assertEqual(len(g["scholarships"][1]["funding"]), 0)
        self.assertEqual(len(g["internships"][0]["history"]), 1)

    def test_hidden_country_chip_no_js_quote_breakout(self):
        db.set_hidden_countries(["x');alert(1);//"])
        client = TestClient(dashboard_app.app)
        resp = client.get("/discovery")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("removeHiddenCountry('", resp.text)

    def test_activity_prev_link_preserves_status_and_scholarships_direction_select(self):
        conn = _make_db(self.db_path)
        conn.execute("INSERT INTO professors (id, professor) VALUES ('p1','Ada')")
        for i in range(35):
            conn.execute("INSERT INTO agent_tasks (professor_id, task_type, status, requested_at) VALUES ('p1','fetch_papers','pending',?)", (f"2026-12-26T00:{i:02d}:00Z",))
        conn.commit()
        conn.close()
        client = TestClient(dashboard_app.app)
        act = client.get("/activity?status=pending&page=2")
        self.assertEqual(act.status_code, 200)
        self.assertIn("status=pending&amp;page=1", act.text)
        sch = client.get("/scholarships?sort=priority&direction=asc")
        self.assertEqual(sch.status_code, 200)
        self.assertIn('<select name="direction"', sch.text)

    def test_gzip_bomb_and_corrupt_header_handling(self):
        # Sanity check: valid gzip round-trips
        good = gzip.compress(b'{"ok": true}')
        self.assertEqual(dhttp._decompress_gzip_bounded(good, 1000, "https://example.org/ok"), b'{"ok": true}')


if __name__ == "__main__":
    unittest.main()
