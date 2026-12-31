"""Regression tests for MSc vs. PhD degree tracks, API contract fixes, routes, and aggregation."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from academiq import migrations, schema
from academiq.discovery import normalize as N
from academiq.discovery import service, store
from academiq.discovery.connectors.base import ConnectorContext
from academiq.discovery.connectors.crossref import CrossrefWorksConnector
from academiq.discovery.connectors.euraxess import EuraxessJobsConnector
from academiq.discovery.connectors.official_pages import OfficialPageConnector
from academiq.discovery.connectors.openalex import OpenAlexAuthorsConnector
from academiq.discovery.connectors.orcid import OrcidSearchConnector
from academiq.discovery.connectors.semantic_scholar import SemanticScholarAuthorsConnector
from academiq.discovery.countries import canonical_country
from academiq.discovery.http import HttpError, HttpResponse, _decompress_gzip_bounded


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


def _json_resp(url: str, obj: dict) -> HttpResponse:
    import json
    return HttpResponse(200, url, {"content-type": "application/json"}, json.dumps(obj).encode("utf-8"))


class DegreeTrackNormalizationTests(unittest.TestCase):
    def test_phd_with_masters_prerequisite_is_phd_not_masters(self):
        text = "Fully funded PhD position in Machine Learning. Applicants must hold a Bachelor's or Master's degree in CS."
        deg = N.extract_degree_levels(text)
        self.assertEqual(deg["track"], "phd")
        self.assertTrue(deg["phd"])
        self.assertFalse(deg["masters"])

    def test_generic_graduate_does_not_force_masters(self):
        deg = N.extract_degree_levels("Open call for graduate students interested in computer vision.")
        self.assertEqual(deg["track"], "unknown")

    def test_both_msc_and_phd_detected(self):
        deg = N.extract_degree_levels("Scholarships available for both MSc and PhD students in AI.")
        self.assertEqual(deg["track"], "both")
        self.assertTrue(deg["masters"] and deg["phd"])

    def test_prereq_list_before_graduates_does_not_mark_phd_as_both(self):
        deg = N.extract_degree_levels("PhD fellowship; MSc or BSc graduates may apply.")
        self.assertEqual(deg["track"], "phd")
        self.assertFalse(deg["masters"])

    def test_degree_fit_respects_target_tracks(self):
        phd_text = "Fully funded PhD fellowship in Machine Learning."
        msc_text = "MSc scholarship in Machine Learning."
        r_phd_for_phd = N.score_relevance("scholarship", phd_text, target_tracks=("phd",))
        r_phd_for_msc = N.score_relevance("scholarship", phd_text, target_tracks=("masters",))
        r_msc_for_phd = N.score_relevance("scholarship", msc_text, target_tracks=("phd",))
        r_msc_for_both = N.score_relevance("scholarship", msc_text, target_tracks=("masters", "phd"))
        self.assertEqual(r_phd_for_phd["dimensions"]["degree_fit"]["score"], 1.0)
        self.assertEqual(r_phd_for_msc["dimensions"]["degree_fit"]["score"], 0.2)
        self.assertEqual(r_msc_for_phd["dimensions"]["degree_fit"]["score"], 0.2)
        self.assertEqual(r_msc_for_both["dimensions"]["degree_fit"]["score"], 1.0)

    def test_country_canonicalization(self):
        self.assertEqual(canonical_country("CH"), "Switzerland")
        self.assertEqual(canonical_country("US"), "United States")
        self.assertEqual(canonical_country("GB"), "United Kingdom")
        self.assertEqual(canonical_country("USA"), "United States")
        self.assertEqual(canonical_country("Switzerland"), "Switzerland")


class ConnectorContractFixTests(unittest.TestCase):
    def test_openalex_uses_filter_param_and_topics_endpoint(self):
        calls = []

        def fh(url, params=None, **kw):
            p = dict(params or {})
            calls.append((url, p))
            if "/institutions" in url:
                return _json_resp(url, {"results": [{"id": "https://openalex.org/I35440088", "display_name": "ETH Zurich"}]})
            if "/topics" in url:
                return _json_resp(url, {"results": [{"id": "https://openalex.org/T12072", "display_name": "Machine Learning and Algorithms"}]})
            if "/authors" in url:
                return _json_resp(url, {"meta": {"count": 1}, "results": [{
                    "id": "https://openalex.org/A1",
                    "display_name": "Bernhard Schölkopf",
                    "orcid": "https://orcid.org/0000-0002-0000-0001",
                    "last_known_institutions": [{"display_name": "ETH Zurich", "country_code": "CH"}],
                    "topics": [{"display_name": "Machine Learning"}],
                }]})
            return _json_resp(url, {"meta": {"count": 0}, "results": []})

        ctx = ConnectorContext(query="machine learning", topics=("machine learning",),
                               institution="ETH Zurich", limit=2, access_date="2026-12-26", http_get=fh)
        out = OpenAlexAuthorsConnector("openalex_authors", {}).fetch(ctx)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["country"], "Switzerland")
        self.assertEqual(out[0]["payload"]["orcid"], "0000-0002-0000-0001")
        author_calls = [p for u, p in calls if "/authors" in u]
        self.assertTrue(author_calls)
        self.assertNotIn("affiliations.institution.id", author_calls[0])
        self.assertIn("last_known_institutions.id:I35440088", author_calls[0]["filter"])
        self.assertIn("topics.id:T12072", author_calls[0]["filter"])
        self.assertNotIn("search", author_calls[0])

    def test_orcid_scopes_keywords_with_or_and_credit_name_fallback(self):
        calls = []

        def fh(url, params=None, **kw):
            calls.append(dict(params or {}))
            return _json_resp(url, {"num-found": 1, "expanded-result": [{
                "orcid-id": "0000-0002-1111-2222",
                "given-names": "",
                "family-names": "",
                "credit-name": "Ada Credit",
                "institution-name": ["ETH Zurich"],
            }]})

        ctx = ConnectorContext(query="machine learning", topics=("machine learning", "computer vision"),
                               institution="ETH Zurich", limit=2, access_date="2026-12-26", http_get=fh)
        out = OrcidSearchConnector("orcid", {}).fetch(ctx)
        self.assertEqual(out[0]["name"], "Ada Credit")
        self.assertIn('keyword:"machine learning" OR keyword:"computer vision"', calls[0]["q"])
        self.assertIn('affiliation-org-name:"ETH Zurich"', calls[0]["q"])

    def test_crossref_unescapes_html_and_omits_fake_mailto(self):
        seen_headers = {}

        def fh(url, params=None, headers=None, **kw):
            seen_headers.update(headers or {})
            return _json_resp(url, {"message": {"total-results": 1, "items": [{
                "DOI": "10.1234/example",
                "title": ["Machine Learning &amp; Vision"],
                "author": [{"given": "Ada", "family": "Lovelace &amp; Co"}],
                "funder": [{"name": "NSF &amp; Friends"}],
                "container-title": ["JMLR &amp; AI"],
                "issued": {"date-parts": [[2026]]},
            }]}})

        out = CrossrefWorksConnector("crossref", {}).fetch(
            ConnectorContext(query="ml", limit=1, access_date="2026-12-26", http_get=fh)
        )
        self.assertEqual(out[0]["name"], "Machine Learning & Vision")
        self.assertEqual(out[0]["payload"]["container"], "JMLR & AI")
        self.assertNotIn("local@localhost", seen_headers.get("User-Agent", ""))

    def test_semantic_scholar_paper_search_mode(self):
        calls = []

        def fh(url, params=None, **kw):
            calls.append((url, dict(params or {})))
            return _json_resp(url, {"total": 1, "data": [{
                "title": "Deep Vision Paper",
                "year": 2026,
                "authors": [{"authorId": "S2-1", "name": "Grace Hopper", "affiliations": ["MIT"]}],
            }]})

        ctx = ConnectorContext(query="computer vision", topics=("computer vision",), mode="topic",
                               limit=2, access_date="2026-12-26", http_get=fh)
        out = SemanticScholarAuthorsConnector("semantic_scholar", {}).fetch(ctx)
        self.assertIn("/paper/search", calls[0][0])
        self.assertEqual(out[0]["external_id"], "S2-1")
        self.assertEqual(out[0]["payload"]["discovery_mode"], "paper_search")

    def test_euraxess_track_facet_and_client_side_topic_filtering(self):
        calls = []
        html = (
            "<html><body>"
            "<article><a href='/jobs/101'>PhD Position in Machine Learning</a><p>ETH Zurich, Switzerland</p></article>"
            "<article><a href='/jobs/102'>PhD in Physics of Soft Glassy Materials</a><p>Other Uni</p></article>"
            "<article><a href='/jobs/103'>MSc Thesis in Machine Learning</a><p>TU Delft</p></article>"
            "</body></html>"
        )

        def fh(url, params=None, **kw):
            calls.append(dict(params or {}))
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode("utf-8"))

        c_phd = EuraxessJobsConnector("euraxess", {})
        out_phd = c_phd.fetch(ConnectorContext(query="machine learning", tracks=("phd",), limit=5,
                                               access_date="2026-12-26", http_get=fh))
        self.assertEqual(calls[0].get("f[0]"), "positions:php_positions")
        self.assertEqual([x["external_id"] for x in out_phd], ["101"])
        self.assertEqual(out_phd[0]["degree_track"], "phd")
        self.assertEqual(len(c_phd.rejected), 2)

        c_msc = EuraxessJobsConnector("euraxess", {})
        msc_calls = []

        def fh_msc(url, params=None, **kw):
            msc_calls.append(dict(params or {}))
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode("utf-8"))

        out_msc = c_msc.fetch(ConnectorContext(query="machine learning", tracks=("masters",), limit=5,
                                               access_date="2026-12-26", http_get=fh_msc))
        self.assertEqual(msc_calls[0].get("f[0]"), "positions:master_positions")
        self.assertNotIn("keywords", msc_calls[0])
        self.assertEqual([x["external_id"] for x in out_msc], ["103"])
        self.assertEqual(out_msc[0]["degree_track"], "masters")

    def test_official_pages_separates_phd_and_masters_programmes(self):
        html = (
            "<html><body>"
            "<a href='https://uni.example/msc-ai'>MSc in Artificial Intelligence</a>"
            "<a href='https://uni.example/phd-ai'>PhD Programme in Artificial Intelligence</a>"
            "</body></html>"
        )

        def fh(url, **kw):
            return HttpResponse(200, url, {"content-type": "text/html"}, html.encode("utf-8"))

        c_both = OfficialPageConnector("off", {"urls": ["https://uni.example/"]})
        out_both = c_both.fetch(ConnectorContext(tracks=("masters", "phd"), limit=5,
                                                 access_date="2026-12-26", http_get=fh))
        tracks = {x["url"]: x["degree_track"] for x in out_both}
        self.assertEqual(tracks["https://uni.example/msc-ai"], "masters")
        self.assertEqual(tracks["https://uni.example/phd-ai"], "phd")

        c_phd = OfficialPageConnector("off", {"urls": ["https://uni.example/"]})
        out_phd = c_phd.fetch(ConnectorContext(tracks=("phd",), limit=5, access_date="2026-12-26", http_get=fh))
        self.assertEqual([x["url"] for x in out_phd], ["https://uni.example/phd-ai"])
        self.assertEqual(len(c_phd.rejected), 1)

    def test_gzip_decompression_size_cap(self):
        import gzip
        payload = gzip.compress(b"A" * 5000)
        with self.assertRaises(HttpError) as ctx:
            _decompress_gzip_bounded(payload, 100, "https://example.org/")
        self.assertEqual(ctx.exception.status, 413)


class AggregationAndRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Path(self.tmp.name) / "tracks.sqlite"
        _make_db(self.db)
        service.ensure_ready(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_promotion_routes_tracks_and_positions_accurately(self):
        conn = store.connect(self.db)
        run_id = store.start_run(conn, "official", "official_page", "ai", "manual", track_filter="both")
        c_phd_prog, _ = store.stage_candidate(conn, {
            "entity_type": "programme", "external_id": "p-phd", "name": "PhD in AI",
            "university": "ETH Zurich", "country": "CH", "url": "https://ethz.ch/phd-ai",
            "summary": "Fully funded PhD programme. Deadline: 2027-01-15.", "degree_track": "phd",
        }, "official", run_id, "2026-12-26")
        c_msc_sch, _ = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "s-msc", "name": "Excellence MSc Scholarship",
            "university": "ETH Zurich", "country": "CH", "url": "https://ethz.ch/msc-sch",
            "summary": "Full tuition waiver and monthly stipend for MSc students.", "degree_track": "masters",
        }, "official", run_id, "2026-12-26")
        c_phd_sch, _ = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "s-phd", "name": "Doctoral Fellowship",
            "university": "ETH Zurich", "country": "CH", "url": "https://ethz.ch/phd-sch",
            "summary": "PhD fellowship covering stipend.", "degree_track": "phd",
        }, "official", run_id, "2026-12-26")
        c_pos, _ = store.stage_candidate(conn, {
            "entity_type": "research_position", "external_id": "pos-1", "name": "PhD Position in Vision",
            "organization": "ETH Zurich", "country": "CH", "url": "https://euraxess.ec.europa.eu/jobs/999",
            "summary": "Fully funded PhD position. Apply by 2027-02-01.", "degree_track": "phd",
        }, "euraxess", run_id, "2026-12-26")
        conn.close()

        r1 = store.review_action(self.db, c_phd_prog, "approve", reviewer="test")
        r2 = store.review_action(self.db, c_msc_sch, "approve", reviewer="test")
        r3 = store.review_action(self.db, c_phd_sch, "approve", reviewer="test")
        r4 = store.review_action(self.db, c_pos, "approve", reviewer="test")
        self.assertTrue(all(r["ok"] for r in (r1, r2, r3, r4)))

        conn = store.connect(self.db)
        prog = conn.execute("SELECT track, location_country FROM university_programs WHERE id=?",
                            (r1["candidate"]["promoted_entity_id"],)).fetchone()
        self.assertEqual((prog["track"], prog["location_country"]), ("phd_discovery", "Switzerland"))
        dl = conn.execute("SELECT deadline_date, deadline_date_confidence FROM program_deadlines WHERE university_program_id=?",
                          (r1["candidate"]["promoted_entity_id"],)).fetchone()
        self.assertEqual((dl["deadline_date"], dl["deadline_date_confidence"]), ("2027-01-15", "unconfirmed"))
        s_msc = conn.execute("SELECT degree_level FROM scholarships WHERE id=?",
                             (r2["candidate"]["promoted_entity_id"],)).fetchone()
        s_phd = conn.execute("SELECT degree_level FROM scholarships WHERE id=?",
                             (r3["candidate"]["promoted_entity_id"],)).fetchone()
        self.assertEqual(s_msc["degree_level"], "master")
        self.assertEqual(s_phd["degree_level"], "phd")
        pos = conn.execute("SELECT track, location_country, deadline FROM positions WHERE id=?",
                           (r4["candidate"]["promoted_entity_id"],)).fetchone()
        self.assertEqual((pos["track"], pos["location_country"], pos["deadline"]), ("phd", "Switzerland", "2027-02-01"))
        # Must NOT have gone into internships or created verified/structured funding rows!
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM internships").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarship_funding").fetchone()[0], 0)
        conn.close()

    def test_reviewer_edited_track_preserved_and_non_track_entities_stay_unknown(self):
        conn = store.connect(self.db)
        run_id = store.start_run(conn, "official", "official_page", "ai", "manual")
        cid, _ = store.stage_candidate(conn, {
            "entity_type": "programme", "external_id": "edit-track-1", "name": "MSc in Vision",
            "url": "https://uni.example/edit-1", "summary": "MSc programme in computer vision.",
            "degree_track": "masters",
        }, "official", run_id, "2026-12-26")
        prof_cid, _ = store.stage_candidate(conn, {
            "entity_type": "professor", "external_id": "orcid-phd-name",
            "name": "Dr. Example, Ph.D. (Machine Learning)",
            "url": "https://orcid.org/0000-0002-9999-0001",
            "summary": "Ph.D. researcher in machine learning.",
        }, "orcid", run_id, "2026-12-26")
        prof_row = conn.execute("SELECT degree_track FROM discovery_candidates WHERE id=?", (prof_cid,)).fetchone()
        self.assertEqual(prof_row["degree_track"], "unknown")
        conn.close()

        res = store.review_action(self.db, cid, "edit", edits={"degree_track": "phd"}, reviewer="test")
        self.assertTrue(res["ok"])
        conn = store.connect(self.db)
        store.stage_candidate(conn, {
            "entity_type": "programme", "external_id": "edit-track-1", "name": "MSc in Vision",
            "url": "https://uni.example/edit-1", "summary": "MSc programme in computer vision.",
            "degree_track": "masters",
        }, "official", run_id, "2026-12-26")
        kept = conn.execute("SELECT degree_track FROM discovery_candidates WHERE id=?", (cid,)).fetchone()
        self.assertEqual(kept["degree_track"], "phd")
        conn.close()

    def test_conflicting_orcids_never_match_on_other_ids_or_url(self):
        conn = store.connect(self.db)
        run_id = store.start_run(conn, "openalex_authors", "openalex_authors", "ai", "manual")
        store.stage_candidate(conn, {
            "entity_type": "professor", "external_id": "A99", "name": "Alex Smith",
            "university": "ETH Zurich", "url": "https://example.edu/smith",
            "payload": {"openalex_id": "A99", "semantic_scholar_id": "S99", "orcid": "0000-0001-1111-1111"},
        }, "openalex_authors", run_id, "2026-12-26")
        dup = store.resolve_duplicate(conn, {
            "entity_type": "professor", "external_id": "S99", "name": "Alex Smith",
            "university": "ETH Zurich", "url": "https://example.edu/smith",
            "payload": {"openalex_id": "A99", "semantic_scholar_id": "S99", "orcid": "0000-0002-2222-2222"},
        }, "semantic_scholar")
        self.assertEqual(dup["match_confidence"], "new")
        conn.close()

    def test_migration_v3_to_v4_backfills_tracks_and_is_idempotent(self):
        import json
        v3_db = Path(self.tmp.name) / "v3_legacy.sqlite"
        conn = sqlite3.connect(str(v3_db))
        # Simulate pre-v4 schema without degree_track or track_filter columns.
        for stmt in schema.DDL:
            if "discovery_candidates" in stmt or "discovery_runs" in stmt:
                continue
            conn.execute(stmt)
        conn.execute("""
            CREATE TABLE discovery_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL, connector TEXT, query TEXT, trigger TEXT,
                started_at TEXT, finished_at TEXT, status TEXT DEFAULT 'running',
                stats_json TEXT, error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE discovery_candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL, run_id INTEGER, entity_type TEXT NOT NULL,
                external_id TEXT, name TEXT, organization TEXT, university TEXT, country TEXT,
                url TEXT, summary TEXT, payload_json TEXT, claims_json TEXT, evidence_json TEXT,
                confidence REAL, relevance_json TEXT, dedup_key TEXT, matched_entity_type TEXT,
                matched_entity_id TEXT, match_confidence TEXT DEFAULT 'new', match_reason TEXT,
                review_status TEXT DEFAULT 'pending', duplicate_of INTEGER, discovered_at TEXT,
                updated_at TEXT, reviewed_at TEXT, reviewer TEXT, notes TEXT, promoted_entity_id TEXT,
                UNIQUE(source_id, entity_type, external_id)
            )
        """)
        if "schema_migrations" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(schema_migrations)")}
            if "version" not in cols:
                conn.execute("ALTER TABLE schema_migrations ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
        else:
            conn.execute(
                "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT, version INTEGER NOT NULL DEFAULT 0)"
            )
        conn.execute("INSERT INTO schema_migrations VALUES ('academic-intelligence-discovery', '2026-12-01', 3)")
        conn.execute("INSERT INTO discovery_runs(source_id, connector, query, trigger, status) VALUES ('euraxess', 'euraxess_jobs', 'ml', 'manual', 'completed')")
        conn.execute(
            "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, summary, relevance_json, payload_json) "
            "VALUES ('official', 'scholarship', 'old-m', 'Old MSc Award', 'Master award', ?, '{}')",
            (json.dumps({"eligibility_signals": {"degree_level": {"status": "mentions_masters"}}}),),
        )
        conn.execute(
            "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, summary, relevance_json, payload_json) "
            "VALUES ('official', 'programme', 'old-p', 'Old PhD Track', 'Doctoral programme', ?, '{}')",
            (json.dumps({"eligibility_signals": {"degree_level": {"status": "may_require_phd_or_doctoral"}}}),),
        )
        conn.execute(
            "INSERT INTO discovery_candidates(source_id, entity_type, external_id, name, summary, relevance_json, payload_json) "
            "VALUES ('euraxess', 'research_position', 'old-txt', 'Fully funded PhD in ML', 'Requires MSc degree', '{}', '{}')"
        )
        conn.commit()

        applied1 = migrations.run_migrations(conn)
        self.assertIn("academic-intelligence-discovery", applied1)
        self.assertIn("discovery-and-professor-constraints", applied1)
        rows = {r[0]: r[1] for r in conn.execute("SELECT external_id, degree_track FROM discovery_candidates").fetchall()}
        self.assertEqual(rows, {"old-m": "masters", "old-p": "phd", "old-txt": "phd"})
        rf = conn.execute("SELECT track_filter FROM discovery_runs").fetchone()[0]
        self.assertEqual(rf, "both")
        # Constraint trigger rejects invalid degree_track
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE discovery_candidates SET degree_track='bogus' WHERE external_id='old-m'")
        conn.rollback()
        # Second run is strictly idempotent
        applied2 = migrations.run_migrations(conn)
        self.assertEqual(applied2, [])
        conn.close()

    def test_cross_source_dedup_by_ror_id_and_doi(self):
        conn = store.connect(self.db)
        run_id = store.start_run(conn, "ror", "ror", "eth", "manual")
        store.stage_candidate(conn, {
            "entity_type": "university", "external_id": "05a28rw58", "name": "ETH Zurich",
            "country": "Switzerland", "url": "https://ethz.ch",
            "payload": {"ror_id": "05a28rw58", "aliases": ["Swiss Federal Institute of Technology Zurich"]},
        }, "ror", run_id, "2026-12-26")
        dup_uni = store.resolve_duplicate(conn, {
            "entity_type": "university", "external_id": "I35440088",
            "name": "Swiss Federal Institute of Technology Zurich",
            "payload": {"ror_id": "05a28rw58", "openalex_id": "I35440088"},
        }, "openalex_institutions")
        self.assertEqual(dup_uni["match_confidence"], "possible")
        self.assertEqual(dup_uni["matched_entity_type"], "candidate")

        store.stage_candidate(conn, {
            "entity_type": "research_output", "external_id": "W1", "name": "Vision Paper",
            "url": "https://doi.org/10.1000/XYZ", "payload": {"doi": "https://doi.org/10.1000/XYZ"},
        }, "openalex_works", run_id, "2026-12-26")
        dup_doi = store.resolve_duplicate(conn, {
            "entity_type": "research_output", "external_id": "10.1000/xyz", "name": "Vision Paper (Preprint)",
            "payload": {"doi": "10.1000/xyz"},
        }, "crossref")
        self.assertEqual(dup_doi["match_confidence"], "possible")
        self.assertEqual(dup_doi["matched_entity_type"], "candidate")
        conn.close()

    def test_discovery_routes_per_source_run_and_filters(self):
        conn = store.connect(self.db)
        run_id = store.start_run(conn, "official", "official_page", "ai", "manual")
        c1, _ = store.stage_candidate(conn, {
            "entity_type": "programme", "external_id": "e1", "name": "PhD in Vision",
            "degree_track": "phd", "url": "https://uni.example/1",
        }, "official", run_id, "2026-12-26")
        c2, _ = store.stage_candidate(conn, {
            "entity_type": "programme", "external_id": "e2", "name": "MSc in Vision",
            "degree_track": "masters", "url": "https://uni.example/2",
        }, "official", run_id, "2026-12-26")
        conn.close()
        store.review_action(self.db, c1, "request_evidence", reviewer="test")

        old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)
        try:
            from academiq.dashboard import app as appmod
            client = TestClient(appmod.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"},
                                client=("127.0.0.1", 51050), follow_redirects=False)

            # verification=needs_evidence filter must now actually filter!
            r_ver = client.get("/discovery/queue?verification=needs_evidence")
            self.assertEqual(r_ver.status_code, 200)
            self.assertIn("PhD in Vision", r_ver.text)
            self.assertNotIn("MSc in Vision", r_ver.text)

            # degree_track=phd filter must only show PhD candidate!
            r_phd = client.get("/discovery/queue?degree_track=phd")
            self.assertEqual(r_phd.status_code, 200)
            self.assertIn("PhD in Vision", r_phd.text)
            self.assertNotIn("MSc in Vision", r_phd.text)

            # Clearing default_query must actually clear it!
            r_clr = client.post("/discovery/sources/ror/update",
                                data={"enabled": "1", "schedule_days": "30", "default_query": ""})
            self.assertEqual(r_clr.status_code, 303)
            conn = store.connect(self.db)
            src = next(s for s in store.list_sources(conn) if s["id"] == "ror")
            conn.close()
            self.assertEqual(src["default_query"], "")

            # POST /discovery/sources/{id}/run must exist (not 404)!
            orig_run = service.run_source
            service.run_source = lambda *a, **kw: {
                "source_id": "ror", "status": "completed",
                "stats": {"candidates": 1, "inserted": 1, "flagged": 0, "track_filter": kw.get("tracks") or "both"},
            }
            try:
                r_run = client.post("/discovery/sources/ror/run", data={"track": "phd"})
                self.assertEqual(r_run.status_code, 303)
                self.assertIn("track%3Dphd", r_run.headers["location"])
                r_404 = client.post("/discovery/sources/nonexistent/run", data={})
                self.assertEqual(r_404.status_code, 404)
            finally:
                service.run_source = orig_run
        finally:
            if old_db is None:
                os.environ.pop("ACADEMIQ_DB_PATH", None)
            else:
                os.environ["ACADEMIQ_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
