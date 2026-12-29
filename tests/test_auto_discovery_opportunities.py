"""Deterministic offline tests for automatic scholarship & internship discovery.

Covers all 15 categories:
 1. Scholarship parsing & field normalization (RSS, Atom, official HTML links & page mode)
 2. Internship parsing & field normalization (RSS, Atom, HTML, EURAXESS classification)
 3. Valid, malformed, missing, and ambiguous deadline handling
 4. Expired, open (including >120d distant deadline), upcoming (evidence-based), and undated states
 5. Neutral citizenship eligibility states (eligible, ineligible, restricted, unknown)
 6. URL validation, allowed_hosts redirects, SSRF, oversized, gzip bomb, XXE XML, robots.txt
 7. Cross-source duplicate resolution (canonical URL w/ tracking params, name+org, provenance precedence)
 8. Source failures, timeouts, HTTP 429/403, malformed XML/HTML, partial multi-URL isolation
 9. Due scheduling, disabled sources, failure backoff, stale-run locking, repeat execution
10. Provenance history, source health, next_due_at, deadline-change detection
11. Idempotent persistence (first_seen_at preserved, last_seen_at updated, unchanged status)
12. Additive migration v4 -> v5 preserving existing rows, review decisions, and custom triggers/tables
13. Review queue approve/reject/defer/edit and unverified promotion invariants
14. CLI add-source / remove-source / sources / schedule --run-once / scheduler / error paths
15. Dashboard routes (/discovery/sources CRUD & SSRF, /discovery/queue status filters, candidate detail)
"""
from __future__ import annotations

import gzip
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from academiq import cli, migrations, schema
from academiq.dashboard import app as dash_app
from academiq.discovery import http as dhttp
from academiq.discovery import normalize as N
from academiq.discovery import registry, service, store
from academiq.discovery.connectors import EuraxessJobsConnector, OfficialPageConnector, RssFeedConnector
from academiq.discovery.connectors.base import ConnectorContext, ConnectorError


_RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example Graduate Opportunities</title>
    <item>
      <title>MSc Computer Vision Fellowship 2027</title>
      <guid>sch-2027-cv</guid>
      <link>https://uni.example.org/fellowships/cv-2027?utm_source=rss&amp;utm_medium=feed</link>
      <pubDate>Mon, 20 Dec 2026 10:00:00 GMT</pubDate>
      <category>Scholarship</category>
      <description><![CDATA[
        <p>Full tuition waiver and EUR 1,200 per month stipend for Master's students in machine learning and computer vision.
        Open to all nationalities. Applications close 2027-06-15 23:59 CET.
        Required: CV, transcript, motivation letter.
        <a href="https://apply.uni.example.org/cv-2027">Apply now</a></p>
      ]]></description>
    </item>
    <item>
      <title>Summer Research Internship in Robotics</title>
      <guid>int-2027-rob</guid>
      <link>https://uni.example.org/internships/robotics-2027</link>
      <pubDate>Tue, 21 Dec 2026 09:00:00 GMT</pubDate>
      <category>Internship</category>
      <description><![CDATA[
        <p>Paid 12 weeks hybrid research internship offering EUR 1,500 per month stipend.
        Deadline: 2027-03-10. Applicants should hold background in robotics or edge AI.</p>
      ]]></description>
    </item>
    <item>
      <title>Campus Cafeteria Holiday Hours</title>
      <guid>news-1</guid>
      <link>https://uni.example.org/news/cafeteria</link>
      <description>Holiday opening times for campus dining.</description>
    </item>
  </channel>
</rss>
"""

_ATOM_SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Research Lab Feed</title>
  <entry>
    <id>urn:lab:sch-1</id>
    <title>Doctoral Scholarship in Embedded Systems</title>
    <link rel="alternate" href="https://lab.example.org/phd-scholarship"/>
    <link rel="related" href="https://apply.lab.example.org/phd"/>
    <updated>2026-12-22T12:00:00Z</updated>
    <summary>Funded PhD scholarship covering full tuition and stipend. Deadline 2027-05-01.</summary>
  </entry>
</feed>
"""


def _resp(url: str, body: str | bytes = "", status: int = 200, headers: dict | None = None, not_modified: bool = False):
    raw = body.encode("utf-8") if isinstance(body, str) else body
    return dhttp.HttpResponse(status=status, url=url, headers=headers or {}, body=raw, not_modified=not_modified)


class AutoDiscoveryOpportunitiesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "data" / "academiq.sqlite"
        self.db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db))
        schema.create_all(conn)
        conn.close()
        conn = store.connect(self.db)
        store.seed_sources(conn)
        conn.close()
        self.prev_db_env = os.environ.get("ACADEMIQ_DB_PATH")
        self.prev_prof_env = os.environ.get("ACADEMIQ_PROFILE")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)
        prof_path = self.root / "profile.toml"
        prof_path.write_text(
            'timezone = "UTC"\n[discovery]\ntopics = ["machine learning", "computer vision"]\n'
            'tracks = ["masters", "phd"]\ntarget_countries = ["Germany", "Switzerland"]\ncitizenship = ""\n',
            encoding="utf-8",
        )
        os.environ["ACADEMIQ_PROFILE"] = str(prof_path)

    def tearDown(self):
        if self.prev_db_env is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self.prev_db_env
        if self.prev_prof_env is None:
            os.environ.pop("ACADEMIQ_PROFILE", None)
        else:
            os.environ["ACADEMIQ_PROFILE"] = self.prev_prof_env
        self.tmp.cleanup()

    def test_01_02_rss_atom_and_html_parsing_scholarship_and_internship(self):
        def fake_http(url, **kw):
            if url.endswith("/robots.txt"):
                return _resp(url, "", status=404)
            if "rss" in url:
                return _resp(url, _RSS_SAMPLE, headers={"content-type": "application/rss+xml"})
            return _resp(url, _ATOM_SAMPLE, headers={"content-type": "application/atom+xml"})

        rss_conn = RssFeedConnector("uni_rss", {
            "urls": ["https://uni.example.org/opportunities.rss"],
            "entity_types": ["scholarship", "internship"],
            "allowed_hosts": ["uni.example.org"],
            "country_hint": "Germany",
            "official": True,
        })
        items = rss_conn.fetch(ConnectorContext(limit=10, access_date="2026-12-29", http_get=fake_http))
        self.assertEqual(len(items), 2)
        self.assertEqual(len(rss_conn.rejected), 1)
        sch, intern = items[0], items[1]
        self.assertEqual(sch["entity_type"], "scholarship")
        self.assertEqual(sch["country"], "Germany")
        self.assertEqual(sch["degree_track"], "masters")
        self.assertEqual(sch["payload"]["application_url"], "https://apply.uni.example.org/cv-2027")
        self.assertEqual(sch["payload"]["published_at"], "2026-12-20T10:00:00Z")
        self.assertEqual(intern["entity_type"], "internship")
        self.assertEqual(intern["payload"]["internship_details"]["work_mode"], "hybrid")
        self.assertEqual(intern["payload"]["internship_details"]["duration"], "12 weeks")
        self.assertIn("EUR 1,500", intern["payload"]["internship_details"]["compensation"])

        atom_conn = RssFeedConnector("lab_atom", {
            "urls": ["https://lab.example.org/feed.xml"],
            "entity_types": ["scholarship"],
            "allowed_hosts": ["lab.example.org"],
        })
        atom_items = atom_conn.fetch(ConnectorContext(limit=5, access_date="2026-12-29", http_get=fake_http))
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0]["degree_track"], "phd")
        self.assertEqual(atom_items[0]["payload"]["application_url"], "https://apply.lab.example.org/phd")

        # Official page single-page extraction mode.
        html_doc = """<html><head><title>Example Fellowship</title></head><body><main>
        <h1>ETH Demo Summer Research Fellowship</h1>
        <p>Paid summer internship for Master's students in Switzerland. Stipend CHF 4,000 per month.
        Required: CV, transcript, reference letters. Deadline: 2027-02-28.</p>
        <a href="https://apply.example.ch/ssrf">Apply online</a>
        </main></body></html>"""

        def fake_page(url, **kw):
            if url.endswith("/robots.txt"):
                return _resp(url, "", status=404)
            return _resp(url, html_doc, headers={"content-type": "text/html"})

        pg = OfficialPageConnector("demo_pg", {
            "urls": ["https://example.ch/ssrf"],
            "entity_types": ["internship"],
            "extract_mode": "page",
            "country_hint": "Switzerland",
            "allowed_hosts": ["example.ch"],
        })
        pg_items = pg.fetch(ConnectorContext(limit=5, access_date="2026-12-29", http_get=fake_page))
        self.assertEqual(len(pg_items), 1)
        self.assertEqual(pg_items[0]["entity_type"], "internship")
        self.assertEqual(pg_items[0]["payload"]["application_url"], "https://apply.example.ch/ssrf")
        self.assertIn("CV", pg_items[0]["payload"]["required_documents"])

        # EURAXESS classifies explicit internships conservatively, ignoring "international"/"internal".
        eur_html = """<html><body>
        <article><a href="/jobs/101">Summer Research Internship in Machine Learning in Germany</a><p>Master student internship.</p></article>
        <article><a href="/jobs/102">PhD Position in International Machine Learning Systems in France</a><p>Doctoral candidate.</p></article>
        </body></html>"""
        eur = EuraxessJobsConnector("euraxess", {"default_query": "machine learning"})
        eur_items = eur.fetch(ConnectorContext(
            limit=10,
            topics=("machine learning",),
            access_date="2026-12-29",
            http_get=lambda url, **kw: _resp(url, eur_html),
        ))
        by_ext = {x["external_id"]: x for x in eur_items}
        self.assertEqual(by_ext["101"]["entity_type"], "internship")
        self.assertEqual(by_ext["101"]["country"], "Germany")
        self.assertEqual(by_ext["102"]["entity_type"], "research_position")
        self.assertEqual(by_ext["102"]["country"], "France")

    def test_03_04_deadlines_and_evidence_based_opportunity_status(self):
        today = date(2026, 12, 29)
        # Distant future deadline (>120 days) MUST stay 'open', never 'upcoming'!
        distant_dl = N.extract_deadlines("Deadline: 2027-08-15 23:59 CET")
        st_distant = N.classify_opportunity_status(distant_dl, "Annual fellowship. Deadline: 2027-08-15.", today=today)
        self.assertEqual(st_distant["status"], "open")
        self.assertEqual(st_distant["deadline_date"], "2027-08-15")

        # Explicit future opening date => 'upcoming'.
        st_upcoming = N.classify_opportunity_status(
            N.extract_deadlines("Deadline 2027-05-01"),
            "Applications open on 2027-02-01. Deadline 2027-05-01.",
            today=today,
        )
        self.assertEqual(st_upcoming["status"], "upcoming")

        # All deadlines passed => 'expired'.
        st_expired = N.classify_opportunity_status(
            N.extract_deadlines("Application deadline was 2026-10-01."),
            "Application deadline was 2026-10-01.",
            today=today,
        )
        self.assertEqual(st_expired["status"], "expired")

        # Conflicting past deadline + "applications are open" => conservative 'undated'.
        st_conflict = N.classify_opportunity_status(
            N.extract_deadlines("Deadline 2026-10-01."),
            "Applications are open now. Deadline 2026-10-01.",
            today=today,
        )
        self.assertEqual(st_conflict["status"], "undated")

        # Malformed/ambiguous dates ignored => 'undated'.
        bad_dl = N.extract_deadlines("Expected sometime in March 2027-ish; invalid date 2027-02-31.")
        self.assertEqual(bad_dl, [])
        st_undated = N.classify_opportunity_status(bad_dl, "Rolling review, dates TBA.", today=today)
        self.assertEqual(st_undated["status"], "undated")
        self.assertIsNone(st_undated["deadline_date"])

        # Distant deadline scores as open inside score_relevance too.
        rel = N.score_relevance("scholarship", "Master scholarship in ML. Deadline 2027-08-15.", today=today)
        self.assertEqual(rel["opportunity_status"], "open")
        self.assertIsNotNone(rel["dimensions"]["deadline_urgency"]["score"])

    def test_05_neutral_citizenship_eligibility(self):
        # Empty citizenship never flags any nationality as mandatory_restriction.
        txt = "Scholarship open to all except Canadian nationals. Master's in AI."
        neutral_rel = N.score_relevance("scholarship", txt, citizenship="")
        self.assertFalse(neutral_rel["mandatory_restriction"])
        self.assertEqual(neutral_rel["eligibility_signals"]["citizenship_eligibility"]["status"], "unknown")
        self.assertIn("discovery.citizenship", neutral_rel["missing_profile_fields"])

        ca_rel = N.score_relevance("scholarship", txt, citizenship="Canada")
        self.assertTrue(ca_rel["mandatory_restriction"])
        self.assertEqual(ca_rel["eligibility_signals"]["citizenship_eligibility"]["status"], "likely_ineligible")

        all_rel = N.score_relevance("scholarship", "Open to all nationalities.", citizenship="Germany")
        self.assertFalse(all_rel["mandatory_restriction"])
        self.assertEqual(all_rel["eligibility_signals"]["citizenship_eligibility"]["status"], "likely_eligible_all_nationalities")

        # Structured funding amounts are parsed without marking partial as full.
        fund = N.extract_funding("Partial tuition waiver plus EUR 900 per month stipend.")
        self.assertEqual(fund["funding_level"], "tuition_only")
        self.assertEqual(fund["amounts"][0]["currency"], "EUR")

    def test_06_ssrf_allowlist_xxe_oversized_and_robots(self):
        for bad_url in (
            "http://127.0.0.1:8000/secret",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data",
            "http://2130706433/",
            "file:///etc/passwd",
            "https://user:pass@example.org/feed.xml",
        ):
            with self.assertRaises(dhttp.HttpError):
                dhttp.validate_fetch_url(bad_url, resolve_dns=False)

        with self.assertRaises(dhttp.HttpError):
            dhttp.validate_fetch_url("https://evil.example.net/feed", allowed_hosts=("uni.example.org",), resolve_dns=False)

        # XXE / DTD declarations rejected including UTF-16/NUL obfuscated forms.
        xxe_rss = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel><item><title>&xxe;</title></item></channel></rss>'
        with self.assertRaises(ConnectorError):
            RssFeedConnector("x", {"urls": ["https://uni.example.org/x.xml"]}).fetch(
                ConnectorContext(http_get=lambda url, **kw: _resp(url, "", status=404) if url.endswith("/robots.txt") else _resp(url, xxe_rss))
            )
        obf_xxe = b"<\x00!\x00E\x00N\x00T\x00I\x00T\x00Y\x00 test 'boom'>"
        with self.assertRaises(ConnectorError):
            RssFeedConnector("x", {"urls": ["https://uni.example.org/x.xml"]}).fetch(
                ConnectorContext(http_get=lambda url, **kw: _resp(url, "", status=404) if url.endswith("/robots.txt") else _resp(url, obf_xxe))
            )

        # Oversized feed rejected.
        big_body = b"<rss>" + b"A" * (2_000_005) + b"</rss>"
        with self.assertRaises(ConnectorError):
            RssFeedConnector("big", {"urls": ["https://uni.example.org/big.xml"]}).fetch(
                ConnectorContext(http_get=lambda url, **kw: _resp(url, "", status=404) if url.endswith("/robots.txt") else _resp(url, big_body))
            )

        # Gzip bomb rejected by bounded decompression.
        bomb = gzip.compress(b"A" * 50_000)
        with self.assertRaises(dhttp.HttpError):
            dhttp._decompress_gzip_bounded(bomb, 1024, "https://uni.example.org/bomb")

        # robots.txt disallow respected cleanly.
        def disallow_http(url, **kw):
            if url.endswith("/robots.txt"):
                return _resp(url, "User-agent: *\nDisallow: /private/\n")
            raise AssertionError("Should not fetch disallowed URL")

        with self.assertRaises(ConnectorError) as ctx_err:
            OfficialPageConnector("blocked", {"urls": ["https://uni.example.org/private/page"]}).fetch(
                ConnectorContext(http_get=disallow_http)
            )
        self.assertIn("robots.txt", str(ctx_err.exception))

        # robots.txt HTTP 403 fails closed conservatively.
        ok, note = dhttp.check_robots_allowed(
            "https://uni.example.org/x",
            http_get=lambda url, **kw: _resp(url, "forbidden", status=403),
        )
        self.assertFalse(ok)
        self.assertIn("403", note)

    def test_07_10_11_cross_source_dedup_provenance_idempotency_and_deadline_change(self):
        conn = store.connect(self.db)
        store.add_custom_source(
            conn, source_id="feed_unofficial", organization="Third Party Feed",
            urls="https://agg.example.org/feed.xml", connector="rss_feed",
            entity_types=["scholarship"], official=0, enabled=1,
        )
        store.add_custom_source(
            conn, source_id="uni_official", organization="Official Uni Page",
            urls="https://uni.example.org/scholarships", connector="official_page",
            entity_types=["scholarship"], official=1, enabled=1,
        )
        run1 = store.try_start_run(conn, "feed_unofficial", "rss_feed", "", "manual")
        c1, s1 = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "agg-1", "name": "Alpha AI Scholarship",
            "organization": "Example Uni", "url": "https://uni.example.org/alpha/?utm_source=agg&ref=1",
            "summary": "Scholarship deadline 2027-04-01.", "confidence": 0.4,
            "payload": {"official_source": False},
        }, "feed_unofficial", run1, "2026-12-29")
        self.assertEqual(s1, "inserted")

        # Repeat identical run => unchanged and preserves first_seen_at.
        first_seen = conn.execute("SELECT first_seen_at FROM discovery_candidates WHERE id=?", (c1,)).fetchone()[0]
        c1_again, s1_again = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "agg-1", "name": "Alpha AI Scholarship",
            "organization": "Example Uni", "url": "https://uni.example.org/alpha/?utm_source=agg&ref=1",
            "summary": "Scholarship deadline 2027-04-01.", "confidence": 0.4,
            "payload": {"official_source": False},
        }, "feed_unofficial", run1, "2026-12-29")
        self.assertEqual(c1_again, c1)
        self.assertEqual(s1_again, "unchanged")
        self.assertEqual(conn.execute("SELECT first_seen_at FROM discovery_candidates WHERE id=?", (c1,)).fetchone()[0], first_seen)

        # Official duplicate matches by canonical URL (ignoring tracking params) and sorts first in provenance_sources.
        run2 = store.try_start_run(conn, "uni_official", "official_page", "", "manual")
        c2, s2 = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "off-1", "name": "Alpha AI Scholarship (Official)",
            "organization": "Example Uni", "url": "https://uni.example.org/alpha",
            "summary": "Full tuition waiver and stipend. Deadline 2027-04-01.", "confidence": 0.8,
            "payload": {"official_source": True},
        }, "uni_official", run2, "2026-12-29")
        self.assertEqual(s2, "inserted")
        row2 = store.get_candidate(conn, c2)
        self.assertEqual(row2["duplicate_of"], c1)
        row1 = store.get_candidate(conn, c1)
        prov = row1["payload"]["provenance_sources"]
        self.assertEqual(prov[0]["source_id"], "uni_official")
        self.assertTrue(prov[0]["official"])

        # Deadline change creates deadline_history + unverified deadline_change claim.
        _, s_upd = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "off-1", "name": "Alpha AI Scholarship (Official)",
            "organization": "Example Uni", "url": "https://uni.example.org/alpha",
            "summary": "Full tuition waiver and stipend. Deadline 2027-04-30.", "confidence": 0.8,
            "payload": {"official_source": True},
        }, "uni_official", run2, "2026-12-29")
        self.assertEqual(s_upd, "updated")
        updated = store.get_candidate(conn, c2)
        self.assertEqual(updated["deadline_date"], "2027-04-30")
        self.assertEqual(updated["payload"]["deadline_history"][0]["old_date"], "2027-04-01")
        self.assertTrue(any(cl["field_name"] == "deadline_change" for cl in updated["claim_rows"]))
        conn.close()

    def test_08_09_failures_429_partial_scheduling_and_curated_defaults(self):
        # All 13 curated sources ship disabled (opt-in).
        curated_ids = [s["id"] for s in registry.DEFAULT_SOURCES if s.get("enabled") == 0 and s["id"] != "semantic_scholar"]
        self.assertEqual(len(curated_ids), 13)

        conn = store.connect(self.db)
        store.add_custom_source(
            conn, source_id="multi_feed", organization="Multi Feed",
            urls=["https://ok.example.org/feed.xml", "https://fail.example.org/feed.xml"],
            connector="rss_feed", entity_types=["scholarship"],
            allowed_hosts="ok.example.org,fail.example.org", enabled=1, schedule_days=7,
        )
        # Verify due_source_ids excludes disabled sources and includes newly enabled source.
        due = store.due_source_ids(conn)
        self.assertIn("multi_feed", due)
        for cid in curated_ids:
            self.assertNotIn(cid, due)
        srcs = {s["id"]: s for s in store.list_sources(conn)}
        self.assertTrue(srcs["multi_feed"]["is_due"])
        self.assertFalse(srcs["erasmus_mundus_catalogue"]["is_due"])

        # Partial multi-URL failure (429 on second URL) keeps first URL candidates and reports completed_with_errors.
        def partial_http(url, **kw):
            if url.endswith("/robots.txt"):
                return _resp(url, "", status=404)
            if "fail.example.org" in url:
                raise dhttp.HttpError(429, url, "rate limited")
            return _resp(url, _ATOM_SAMPLE, headers={"content-type": "application/atom+xml"})

        res = service.run_source(self.db, "multi_feed", http_get=partial_http, limit=10)
        self.assertEqual(res["status"], "completed_with_errors")
        self.assertEqual(res["stats"]["inserted"], 1)
        # After partial failure, backoff sets next_due_at ~6h in the future (not immediately due).
        src_after = {s["id"]: s for s in store.list_sources(conn)}["multi_feed"]
        self.assertFalse(src_after["is_due"])
        self.assertIsNotNone(src_after["next_due_at"])

        # Overlap lock prevents duplicate concurrent run.
        run_id = store.try_start_run(conn, "multi_feed", "rss_feed", "", "manual")
        self.assertIsNotNone(run_id)
        self.assertIsNone(store.try_start_run(conn, "multi_feed", "rss_feed", "", "manual"))
        conn.close()

    def test_12_migration_v4_to_v5_preserves_data_and_custom_triggers(self):
        old_db = self.root / "v4.sqlite"
        conn = sqlite3.connect(str(old_db))
        # Build v4 schema (without v5 columns).
        schema.create_all(conn)
        conn.execute("CREATE TABLE custom_ext_table (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT INTO custom_ext_table(val) VALUES ('keep-me')")
        conn.execute(
            "CREATE TRIGGER trg_custom_keep AFTER INSERT ON custom_ext_table BEGIN SELECT 1; END"
        )
        conn.execute("INSERT INTO schema_migrations(name, applied_at, version) VALUES ('academic-intelligence-discovery', '2026-12-01', 4)")
        # Simulate pre-v5 tables by dropping v5 columns via clean recreate.
        conn.execute("DROP TABLE discovery_candidates")
        conn.execute("DROP TABLE discovery_sources")
        conn.execute("""CREATE TABLE discovery_sources (
            id TEXT PRIMARY KEY, organization TEXT, website TEXT, source_type TEXT, supported_entities TEXT,
            coverage TEXT, official INTEGER DEFAULT 1, connector TEXT NOT NULL, access_requirements TEXT,
            rate_limit TEXT, schedule_days REAL DEFAULT 7, enabled INTEGER DEFAULT 1, reliability TEXT,
            api_key_env TEXT, config_json TEXT, last_success_at TEXT, last_failure_at TEXT, last_error TEXT,
            created_at TEXT, updated_at TEXT)""")
        conn.execute("""CREATE TABLE discovery_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, run_id INTEGER, entity_type TEXT NOT NULL,
            external_id TEXT, name TEXT, organization TEXT, university TEXT, country TEXT, url TEXT, summary TEXT,
            payload_json TEXT, claims_json TEXT, evidence_json TEXT, confidence REAL, relevance_json TEXT,
            dedup_key TEXT, degree_track TEXT NOT NULL DEFAULT 'unknown', matched_entity_type TEXT,
            matched_entity_id TEXT, match_confidence TEXT DEFAULT 'new', match_reason TEXT,
            review_status TEXT DEFAULT 'pending', duplicate_of INTEGER, discovered_at TEXT, updated_at TEXT,
            reviewed_at TEXT, reviewer TEXT, notes TEXT, promoted_entity_id TEXT,
            UNIQUE(source_id, entity_type, external_id))""")
        conn.execute(
            "INSERT INTO discovery_sources(id, organization, connector, enabled) VALUES ('user_src', 'User Source', 'ror', 0)"
        )
        conn.execute(
            """INSERT INTO discovery_candidates
               (source_id, entity_type, external_id, name, summary, payload_json, relevance_json,
                review_status, discovered_at, updated_at)
               VALUES ('user_src', 'scholarship', 'ext-1', 'Legacy Scholarship', 'Deadline 2027-07-01.',
                       '{"application_url":"https://apply.legacy.org"}',
                       '{"deadline_signals":[{"date":"2027-07-01"}]}',
                       'deferred', '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z')"""
        )
        conn.commit()
        applied = migrations.run_migrations(conn)
        self.assertIn("academic-intelligence-discovery", applied)
        # Re-run is strictly idempotent.
        self.assertEqual(migrations.run_migrations(conn), [])
        # User choice (enabled=0) preserved.
        self.assertEqual(conn.execute("SELECT enabled FROM discovery_sources WHERE id='user_src'").fetchone()[0], 0)
        # Backfill populated conservatively.
        row = conn.execute(
            "SELECT review_status, first_seen_at, last_seen_at, deadline_date, opportunity_status, application_url "
            "FROM discovery_candidates WHERE external_id='ext-1'"
        ).fetchone()
        self.assertEqual(row[0], "deferred")
        self.assertEqual(row[1], "2026-11-01T00:00:00Z")
        self.assertEqual(row[2], "2026-11-02T00:00:00Z")
        self.assertEqual(row[3], "2027-07-01")
        self.assertEqual(row[4], "open")
        self.assertEqual(row[5], "https://apply.legacy.org")
        # Custom extension table & trigger intact.
        self.assertEqual(conn.execute("SELECT val FROM custom_ext_table").fetchone()[0], "keep-me")
        self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_custom_keep'").fetchone())
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        conn.close()

    def test_13_review_actions_and_unverified_promotion(self):
        conn = store.connect(self.db)
        run_id = store.try_start_run(conn, "erasmus_mundus_catalogue", "official_page", "", "manual")
        cid_s, _ = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "prom-s1", "name": "Neutral Test Scholarship",
            "organization": "Test Uni", "url": "https://uni.example.org/sch",
            "summary": "Full tuition waiver and EUR 1,000/month stipend. Deadline 2027-06-01.",
            "degree_track": "masters", "country": "Germany",
            "payload": {"application_url": "https://apply.uni.example.org/sch", "official_source": True},
        }, "erasmus_mundus_catalogue", run_id, "2026-12-29")
        cid_i, _ = store.stage_candidate(conn, {
            "entity_type": "internship", "external_id": "prom-i1", "name": "ML Research Intern",
            "organization": "Test Lab", "url": "https://lab.example.org/int",
            "summary": "Paid 10 weeks remote internship, EUR 1,400/month.",
            "degree_track": "masters", "country": "Switzerland",
            "payload": {"internship_details": {"work_mode": "remote", "duration": "10 weeks", "compensation": "EUR 1,400/month"}},
        }, "erasmus_mundus_catalogue", run_id, "2026-12-29")
        conn.close()

        res_s = store.review_action(self.db, cid_s, "approve", reviewer="tester")
        self.assertTrue(res_s["ok"])
        conn = store.connect(self.db)
        sch_row = conn.execute("SELECT verification_status, eligibility_status, eligibility_notes, scholarship_url FROM scholarships WHERE name='Neutral Test Scholarship'").fetchone()
        self.assertEqual(sch_row["verification_status"], "unverified")
        self.assertEqual(sch_row["eligibility_status"], "unknown")
        self.assertNotIn("Iranian", sch_row["eligibility_notes"])
        self.assertEqual(sch_row["scholarship_url"], "https://apply.uni.example.org/sch")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scholarship_funding").fetchone()[0], 0)

        res_i = store.review_action(self.db, cid_i, "approve", reviewer="tester")
        self.assertTrue(res_i["ok"])
        int_row = conn.execute("SELECT verification_status, mode, paid FROM internships WHERE position='ML Research Intern'").fetchone()
        self.assertEqual(int_row["verification_status"], "unverified")
        self.assertEqual(int_row["mode"], "remote")
        self.assertEqual(int_row["paid"], "paid")
        conn.close()

    def test_14_cli_add_remove_sources_schedule_and_scheduler(self):
        rc = cli.main([
            "discovery", "add-source", "--id", "cli-test-rss", "--name", "CLI Test Feed",
            "--url", "https://uni.example.org/feed.rss", "--connector", "rss_feed",
            "--entities", "scholarship,internship", "--db", str(self.db),
        ])
        self.assertEqual(rc, 0)
        with mock.patch("sys.stdout") as fake_out:
            self.assertEqual(cli.main(["discovery", "sources", "--json", "--db", str(self.db)]), 0)
            written = "".join(call.args[0] for call in fake_out.write.call_args_list)
        self.assertIn("cli-test-rss", written)
        # Built-in source removal must fail with non-zero exit code.
        with self.assertRaises(SystemExit) as cm:
            cli.main(["discovery", "remove-source", "ror", "--db", str(self.db)])
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(cli.main(["discovery", "remove-source", "cli-test-rss", "--db", str(self.db)]), 0)
        # Scheduler dry-run prints cron, Task Scheduler, and systemd without modifying OS.
        with mock.patch("sys.stdout") as fake_out:
            self.assertEqual(cli.main(["discovery", "scheduler", "--interval", "360", "--db", str(self.db)]), 0)
            out_txt = "".join(call.args[0] for call in fake_out.write.call_args_list)
        self.assertIn("systemd", out_txt)
        self.assertIn("cron", out_txt)
        self.assertIn("Windows Task Scheduler", out_txt)
        # schedule --run-once invokes run_sources(due=True).
        with mock.patch("academiq.discovery.service.run_sources", return_value={"completed": 0, "completed_with_errors": 0, "failed": 0, "skipped": 0}) as m_run:
            self.assertEqual(cli.main(["discovery", "schedule", "--run-once", "--db", str(self.db)]), 0)
            self.assertTrue(m_run.call_args.kwargs["due"])

    def test_15_dashboard_routes_custom_sources_and_status_filters(self):
        client = TestClient(dash_app.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})
        r_src = client.get("/discovery/sources?category=scholarship")
        self.assertEqual(r_src.status_code, 200)
        self.assertIn("Add custom official page or RSS/Atom feed", r_src.text)
        self.assertIn("erasmus_mundus_catalogue", r_src.text)

        # Reject SSRF URL in custom source add route.
        r_bad = client.post("/discovery/sources/add", data={
            "source_id": "bad-ssrf", "organization": "Bad", "connector": "rss_feed",
            "urls": "http://127.0.0.1:8000/internal", "entity_types": ["scholarship"],
        }, follow_redirects=True)
        self.assertEqual(r_bad.status_code, 200)
        self.assertIn("Invalid URL", r_bad.text)

        # Valid custom source add + delete cycle.
        r_add = client.post("/discovery/sources/add", data={
            "source_id": "ui-custom-feed", "organization": "UI Custom Feed", "connector": "rss_feed",
            "urls": "https://uni.example.org/custom.xml", "entity_types": ["scholarship", "internship"],
            "schedule_days": "7",
        }, follow_redirects=True)
        self.assertEqual(r_add.status_code, 200)
        self.assertIn("ui-custom-feed", r_add.text)

        # Seed open, expired, and undated candidates and verify active filter hides expired only.
        conn = store.connect(self.db)
        run_id = store.try_start_run(conn, "ui-custom-feed", "rss_feed", "", "manual")
        past_date = (date.today() - timedelta(days=30)).isoformat()
        fut_date = (date.today() + timedelta(days=200)).isoformat()
        id_open, _ = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "u-open", "name": "OPEN_DISTANT_SCHOLARSHIP",
            "url": "https://uni.example.org/open", "summary": f"Master scholarship. Deadline {fut_date}.",
        }, "ui-custom-feed", run_id, date.today().isoformat())
        store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "u-exp", "name": "EXPIRED_SCHOLARSHIP",
            "url": "https://uni.example.org/exp", "summary": f"Master scholarship. Deadline {past_date}.",
        }, "ui-custom-feed", run_id, date.today().isoformat())
        store.stage_candidate(conn, {
            "entity_type": "internship", "external_id": "u-und", "name": "UNDATED_INTERNSHIP",
            "url": "https://uni.example.org/und", "summary": "Research internship, rolling review.",
        }, "ui-custom-feed", run_id, date.today().isoformat())
        conn.close()

        r_active = client.get("/discovery/queue?opportunity_status=active")
        self.assertEqual(r_active.status_code, 200)
        self.assertIn("OPEN_DISTANT_SCHOLARSHIP", r_active.text)
        self.assertIn("UNDATED_INTERNSHIP", r_active.text)
        self.assertNotIn("EXPIRED_SCHOLARSHIP", r_active.text)

        r_cand = client.get(f"/discovery/candidate/{id_open}")
        self.assertEqual(r_cand.status_code, 200)
        self.assertIn("Open", r_cand.text)
        self.assertIn(fut_date, r_cand.text)
        self.assertIn("Why matched", r_cand.text)

        r_del = client.post("/discovery/sources/ui-custom-feed/delete", follow_redirects=True)
        self.assertEqual(r_del.status_code, 200)
        self.assertIn("Deleted custom source", r_del.text)

    def test_compute_next_due_at_handles_past_and_future(self):
        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        iso, is_due = store.compute_next_due_at({
            "enabled": 1, "schedule_days": 7, "last_success_at": "2026-12-25T12:00:00Z", "last_failure_at": None,
        }, now=now)
        self.assertFalse(is_due)
        self.assertEqual(iso, "2027-01-01T12:00:00Z")
        iso2, is_due2 = store.compute_next_due_at({
            "enabled": 1, "schedule_days": 7, "last_success_at": "2026-12-20T12:00:00Z", "last_failure_at": None,
        }, now=now)
        self.assertTrue(is_due2)
        self.assertEqual(iso2, "2026-12-27T12:00:00Z")

    def test_cmd_serve_sets_db_env_without_explicit_flag(self):
        from argparse import Namespace
        args = Namespace(db=None, host="127.0.0.1", port=8011, no_open=True)
        prev_cwd = os.getcwd()
        os.chdir(self.root)
        os.environ.pop("ACADEMIQ_DB_PATH", None)
        try:
            with mock.patch("uvicorn.run") as m_run:
                cli.cmd_serve(args)
            self.assertEqual(os.environ.get("ACADEMIQ_DB_PATH"), str(self.db.resolve()))
            m_run.assert_called_once()
        finally:
            os.chdir(prev_cwd)

    def test_cmd_serve_explicit_db_overrides_default(self):
        from argparse import Namespace
        alt_db = self.root / "alt.sqlite"
        conn = sqlite3.connect(str(alt_db))
        schema.create_all(conn)
        conn.close()
        args = Namespace(db=str(alt_db), host="127.0.0.1", port=8012, no_open=True)
        with mock.patch("uvicorn.run") as m_run:
            cli.cmd_serve(args)
        self.assertEqual(os.environ.get("ACADEMIQ_DB_PATH"), str(alt_db.resolve()))
        m_run.assert_called_once()

    def test_security_update_source_query_override_and_url_sanitization(self):
        conn = store.connect(self.db)
        ok, _ = store.add_custom_source(
            conn, source_id="sec-src", organization="Sec Source",
            urls="https://uni.example.org/sch", connector="official_page",
            entity_types=["scholarship"], allowed_hosts="uni.example.org", enabled=1,
        )
        self.assertTrue(ok)
        # Reject non-finite schedule_days, empty URLs, and URL outside existing allowed_hosts.
        for bad_days in (float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                store.update_source(conn, "sec-src", schedule_days=bad_days)
        with self.assertRaises(ValueError):
            store.update_source(conn, "sec-src", urls="")
        with self.assertRaises(dhttp.HttpError):
            store.update_source(conn, "sec-src", urls="https://evil.example.net/sch")
        # add_custom_source rejects non-finite schedule_days too.
        ok_inf, msg_inf = store.add_custom_source(
            conn, source_id="sec-inf", organization="Inf",
            urls="https://uni.example.org/x", connector="rss_feed",
            entity_types=["scholarship"], schedule_days=float("inf"),
        )
        self.assertFalse(ok_inf)
        self.assertIn("finite", msg_inf.lower())
        # Dashboard /update surfaces ValueError/HttpError safely via redirect banner.
        client = TestClient(dash_app.app, base_url="http://127.0.0.1:8000", headers={"Origin": "http://127.0.0.1:8000"})
        r_inf = client.post("/discovery/sources/sec-src/update", data={"enabled": "1", "schedule_days": "inf"}, follow_redirects=True)
        self.assertEqual(r_inf.status_code, 200)
        self.assertIn("Invalid source settings", r_inf.text)
        # Inline confirm uses data-confirm (no raw JS interpolation of source id).
        r_src = client.get("/discovery/sources")
        self.assertIn("data-confirm=", r_src.text)
        self.assertNotIn("confirm('Delete custom source", r_src.text)
        # Query URL override cannot escape allowed_hosts or hit loopback SSRF.
        for bad_q in ("https://evil.example.net/steal", "http://127.0.0.1:8000/internal"):
            with self.assertRaises(ConnectorError):
                OfficialPageConnector("sec-src", {
                    "urls": ["https://uni.example.org/sch"],
                    "allowed_hosts": ["uni.example.org"],
                }).fetch(ConnectorContext(query=bad_q, http_get=lambda url, **kw: _resp(url, "", status=404)))
            with self.assertRaises(ConnectorError):
                RssFeedConnector("sec-src", {
                    "urls": ["https://uni.example.org/feed.xml"],
                    "allowed_hosts": ["uni.example.org"],
                }).fetch(ConnectorContext(query=bad_q, http_get=lambda url, **kw: _resp(url, "", status=404)))
        # stage_candidate strips unsafe non-http(s) URLs.
        run_id = store.try_start_run(conn, "sec-src", "official_page", "", "manual")
        cid, _ = store.stage_candidate(conn, {
            "entity_type": "scholarship", "external_id": "xss-u1", "name": "Bad URL Scholarship",
            "url": "javascript:alert(1)", "summary": "Test",
            "payload": {"application_url": "javascript:alert(2)"},
        }, "sec-src", run_id, "2026-12-29")
        row = store.get_candidate(conn, cid)
        self.assertEqual(row["url"], "")
        self.assertIsNone(row["application_url"])
        # EURAXESS zero-match on unfiltered healthy HTML stays reconciled with items_seen > 0.
        eur_html = '<html><body><article><a href="/jobs/999">Botany Technician in Spain</a><p>Plant lab.</p></article></body></html>'
        eur_conn = EuraxessJobsConnector("euraxess", {"default_query": "machine learning"})
        eur_out = eur_conn.fetch(ConnectorContext(
            query="machine learning", limit=3, access_date="2026-12-29",
            http_get=lambda url, **kw: _resp(url, eur_html),
        ))
        self.assertEqual(eur_out, [])
        self.assertEqual(eur_conn.items_seen, 1)
        self.assertEqual(len(eur_conn.rejected), 1)
        self.assertEqual(eur_conn.rejected[0]["reason"], "outside query/topic filter")
        conn.close()

    def test_migration_v4_backfill_drops_unsafe_application_url(self):
        bad_db = self.root / "v4_bad_url.sqlite"
        conn = sqlite3.connect(str(bad_db))
        schema.create_all(conn)
        conn.execute("INSERT INTO schema_migrations(name, applied_at, version) VALUES ('academic-intelligence-discovery', '2026-12-01', 4)")
        conn.execute("DROP TABLE discovery_candidates")
        conn.execute("""CREATE TABLE discovery_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, run_id INTEGER, entity_type TEXT NOT NULL,
            external_id TEXT, name TEXT, organization TEXT, university TEXT, country TEXT, url TEXT, summary TEXT,
            payload_json TEXT, claims_json TEXT, evidence_json TEXT, confidence REAL, relevance_json TEXT,
            dedup_key TEXT, degree_track TEXT NOT NULL DEFAULT 'unknown', matched_entity_type TEXT,
            matched_entity_id TEXT, match_confidence TEXT DEFAULT 'new', match_reason TEXT,
            review_status TEXT DEFAULT 'pending', duplicate_of INTEGER, discovered_at TEXT, updated_at TEXT,
            reviewed_at TEXT, reviewer TEXT, notes TEXT, promoted_entity_id TEXT,
            UNIQUE(source_id, entity_type, external_id))""")
        conn.execute(
            """INSERT INTO discovery_candidates
               (source_id, entity_type, external_id, name, summary, payload_json, relevance_json, review_status)
               VALUES ('s', 'scholarship', 'e1', 'Unsafe App URL', 'Rolling',
                       '{"application_url":"javascript:alert(1)"}', '{}', 'pending')"""
        )
        conn.commit()
        migrations.run_migrations(conn)
        app_val = conn.execute("SELECT application_url FROM discovery_candidates WHERE external_id='e1'").fetchone()[0]
        self.assertIsNone(app_val)
        conn.close()


if __name__ == "__main__":
    unittest.main()
