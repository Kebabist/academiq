"""Live smoke tests for discovery connectors and scholarship sources.

These tests hit real third-party endpoints. They are skipped unless
ACADEMIQ_LIVE_SMOKE=1 is set, so normal test runs stay fast and offline.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from academiq import migrations, schema
from academiq.discovery import service, store

LIVE = os.environ.get("ACADEMIQ_LIVE_SMOKE") == "1"


def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()


# Sources expected to work without credentials.
RELIABLE_SOURCES = [
    ("ror", "computer science"),
    ("openalex_institutions", "machine learning"),
    ("openalex_authors", "machine learning"),
    ("openalex_works", "machine learning"),
    ("orcid", "machine learning"),
    ("crossref", "machine learning"),
    ("euraxess", "machine learning"),
]
# EURAXESS ignores GET `keywords=` upstream (verified 2026-12-29), so zero matching
# candidates on the newest unfiltered pages is a valid absence, not a transport/parse failure.
_UNFILTERED_UPSTREAM_SOURCES = {"euraxess"}


@unittest.skipUnless(LIVE, "set ACADEMIQ_LIVE_SMOKE=1 to run live smoke tests")
class LiveDiscoverySmoke(unittest.TestCase):
    def _run(self, sid, query):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "smoke.sqlite"
            make_db(db)
            service.ensure_ready(db)
            return service.run_source(db, sid, query=query, limit=3, trigger="manual"), db

    def test_reliable_sources_complete(self):
        for sid, query in RELIABLE_SOURCES:
            res, db = self._run(sid, query)
            st = res.get("stats") or {}
            self.assertEqual(res["status"], "completed", f"{sid}: {res.get('error')}")
            self.assertTrue(st.get("reconciled", False), f"{sid} accounting not reconciled: {st}")
            self.assertEqual(st.get("error_count", 0), 0, f"{sid} errors: {st.get('errors')}")
            if sid in _UNFILTERED_UPSTREAM_SOURCES:
                self.assertGreaterEqual(st.get("items_seen", 0), 1, f"{sid} transport/parse returned zero raw items")
                if st.get("candidates", 0) == 0:
                    self.assertEqual(
                        st.get("rejected", 0),
                        st.get("items_seen", 0),
                        f"{sid} returned 0 candidates without accounting all seen items as rejected: {st}",
                    )
                    print(f"[note] {sid}: transport/parse OK (items_seen={st.get('items_seen')}, 0 matched '{query}' on unfiltered pages)")
            else:
                self.assertGreaterEqual(st.get("candidates", 0), 1, f"{sid} returned no candidates")

    def test_semantic_scholar_isolated(self):
        # Without an API key this may 429; either outcome is acceptable, but it must not raise.
        res, db = self._run("semantic_scholar", "machine learning")
        self.assertIn(res["status"], ("completed", "failed"))

    def test_enabled_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "smoke.sqlite"
            make_db(db)
            service.ensure_ready(db)
            conn = store.connect(db)
            try:
                enabled = [s["id"] for s in store.list_sources(conn) if s.get("enabled")]
                self.assertIn("ror", enabled)
                self.assertIn("openalex_authors", enabled)
                self.assertIn("crossref", enabled)
                # semantic scholar stays opt-in (needs API key)
                self.assertNotIn("semantic_scholar", enabled)
            finally:
                conn.close()

    def test_full_review_and_promotion_flow(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "smoke.sqlite"
            make_db(db)
            service.ensure_ready(db)
            res = service.run_source(db, "openalex_authors", query="machine learning", limit=2, trigger="manual")
            self.assertEqual(res["status"], "completed")
            conn = store.connect(db)
            prof_cands = [c for c in store.list_candidates(conn) if c["entity_type"] == "professor"]
            self.assertTrue(prof_cands, "no professor candidates staged")
            cid = prof_cands[0]["id"]
            conn.close()
            # edit persists
            r = store.review_action(db, cid, "edit", edits={"notes": "live smoke"}, reviewer="smoke")
            self.assertTrue(r["ok"])
            # approve promotes an operational record
            r = store.review_action(db, cid, "approve", note="smoke approve", reviewer="smoke")
            self.assertTrue(r["ok"], r.get("error"))
            pid = r["candidate"]["promoted_entity_id"]
            self.assertTrue(pid)
            conn = store.connect(db)
            row = conn.execute("SELECT id FROM professors WHERE id=?", (pid,)).fetchone()
            self.assertIsNotNone(row)
            conn.close()
            # re-running is idempotent (dedup)
            res2 = service.run_source(db, "openalex_authors", query="machine learning", limit=2, trigger="manual")
            self.assertEqual(res2["status"], "completed")
            self.assertEqual(res2["stats"].get("inserted", 0) + res2["stats"].get("updated", 0),
                             res2["stats"].get("candidates", 0) - res2["stats"].get("unchanged", 0) or 0)


@unittest.skipUnless(LIVE, "set ACADEMIQ_LIVE_SMOKE=1 to run live smoke tests")
class LiveScholarshipSourceSmoke(unittest.TestCase):
    def test_sample_source_urls_reachable(self):
        import urllib.request
        urls = [
            "https://www.ku.ac.ae/scholarships-postgraduate",
            "https://www.tudelft.nl/en/education/study-programme-orientation/practical-matters/scholarships",
        ]
        for url in urls:
            req = urllib.request.Request(url, headers={"User-Agent": "AcademiqSmoke/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                self.assertIn(resp.getcode(), (200, 202, 301, 302, 303, 307, 308))


@unittest.skipUnless(LIVE, "set ACADEMIQ_LIVE_SMOKE=1 to run live smoke tests")
class LiveConnectorContractSmoke(unittest.TestCase):
    """Live contracts for provider API parameters and payload shapes."""

    def _recording_http(self, calls):
        from academiq.discovery import http

        def live_http(url, **kwargs):
            calls.append((url, dict(kwargs.get("params") or {})))
            return http.http_fetch(url, **kwargs)

        return live_http

    def test_openalex_per_page_contract(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.openalex import (
            OpenAlexAuthorsConnector, OpenAlexInstitutionsConnector, OpenAlexWorksConnector)

        calls = []
        ctx = ConnectorContext(query="machine learning", limit=2, access_date="2026-12-25",
                               http_get=self._recording_http(calls))
        for cls in (OpenAlexInstitutionsConnector, OpenAlexAuthorsConnector, OpenAlexWorksConnector):
            out = cls("live", {}).fetch(ctx)
            self.assertTrue(out, cls.__name__)
        self.assertTrue(calls)
        for url, params in calls:
            self.assertIn("api.openalex.org", url)
            self.assertIn("per_page", params)
            self.assertNotIn("per-page", params)
            self.assertIn(params["per_page"], (1, 2))

    def test_ror_v2_contract(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.ror import RorConnector

        calls = []
        out = RorConnector("live", {}).fetch(ConnectorContext(
            query="University of Oxford", limit=2, access_date="2026-12-25",
            http_get=self._recording_http(calls)))
        self.assertTrue(calls)
        url, params = calls[0]
        self.assertEqual(url, "https://api.ror.org/v2/organizations")
        self.assertEqual(params.get("query"), "University of Oxford")
        self.assertEqual(params.get("page"), 1)
        self.assertTrue(out)
        self.assertTrue(out[0]["name"])
        self.assertTrue(out[0]["external_id"])
        self.assertTrue(out[0]["url"])

    def test_openalex_institution_topic_contract(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.openalex import OpenAlexAuthorsConnector

        calls = []

        def rec(url, **kwargs):
            calls.append((url, dict(kwargs.get("params") or {})))
            from academiq.discovery import http
            return http.http_fetch(url, **kwargs)

        out = OpenAlexAuthorsConnector("live", {}).fetch(ConnectorContext(
            query="machine learning", institution="ETH Zurich", limit=2,
            access_date="2026-12-26", http_get=rec))
        self.assertTrue(out, "expected real ETH Zurich ML authors via /topics -> /authors filter")
        self.assertEqual(out[0]["country"], "Switzerland")
        for _, params in calls:
            self.assertNotIn("affiliations.institution.id", params)
        self.assertTrue(any("filter" in params and "last_known_institutions.id:" in params["filter"]
                            for url, params in calls if "/authors" in url))

    def test_orcid_keyword_scope_contract(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.orcid import OrcidSearchConnector

        calls = []

        def rec(url, **kwargs):
            calls.append((url, dict(kwargs.get("params") or {})))
            from academiq.discovery import http
            return http.http_fetch(url, **kwargs)

        out = OrcidSearchConnector("live", {}).fetch(ConnectorContext(
            query="machine learning", limit=2, access_date="2026-12-26", http_get=rec))
        self.assertTrue(out)
        self.assertIn('keyword:"machine learning"', calls[0][1].get("q", ""))

    def test_crossref_unescapes_html_entities(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.crossref import CrossrefWorksConnector

        out = CrossrefWorksConnector("live", {}).fetch(ConnectorContext(
            query="machine learning computer vision", limit=3, access_date="2026-12-26"))
        self.assertTrue(out)
        for item in out:
            self.assertNotIn("&amp;", item["name"])

    def test_euraxess_phd_facet_contract(self):
        from academiq.discovery.connectors.base import ConnectorContext
        from academiq.discovery.connectors.euraxess import EuraxessJobsConnector

        calls = []

        def rec(url, **kwargs):
            calls.append((url, dict(kwargs.get("params") or {})))
            from academiq.discovery import http
            return http.http_fetch(url, **kwargs)

        out = EuraxessJobsConnector("live", {}).fetch(ConnectorContext(
            query="PhD", tracks=("phd",), limit=2, access_date="2026-12-26", http_get=rec))
        self.assertEqual(calls[0][1].get("f[0]"), "positions:php_positions")
        self.assertTrue(out)
        for item in out:
            self.assertEqual(item["degree_track"], "phd")


if __name__ == "__main__":
    unittest.main()
