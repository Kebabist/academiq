"""Regression tests for Academiq UI branding, badge tokens, and layout fixes."""
from __future__ import annotations

import os
import pathlib
import re
import tempfile
import unittest

from fastapi.testclient import TestClient

from academiq import demo, schema
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import db

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent.parent / "academiq" / "dashboard" / "templates"
CSS_FILE = pathlib.Path(__file__).resolve().parent.parent / "academiq" / "dashboard" / "static" / "academiq.css"


class TemplateStaticContractTests(unittest.TestCase):
    def _templates(self) -> list[pathlib.Path]:
        return sorted(TEMPLATES_DIR.glob("*.html"))

    def test_no_neutral_workspace_leftovers_or_old_p_favicon(self) -> None:
        base = (TEMPLATES_DIR / "_base.html").read_text(encoding="utf-8")
        self.assertIn("Academiq", base)
        self.assertIn("research workspace", base)
        self.assertNotIn("M9 22V10h6.5", base)
        for p in self._templates():
            text = p.read_text(encoding="utf-8")
            self.assertNotIn("Research workspace", text, f"{p.name} still says 'Research workspace'")
            self.assertNotIn("Research outreach workspace", text, f"{p.name} still says old footer copy")
            self.assertNotIn("outreach workspace", text, f"{p.name} still says 'outreach workspace'")
            if "{% block title %}" in text:
                title_line = next(line for line in text.splitlines() if "{% block title %}" in line)
                self.assertIn("Academiq", title_line, f"{p.name} title missing Academiq: {title_line}")

    def test_no_bg_accent_text_white_contrast_regressions(self) -> None:
        pat = re.compile(r"bg-accent[^>]*text-white|text-white[^>]*bg-accent")
        for p in self._templates():
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(pat.search(line), f"{p.name}:{i} uses bg-accent with text-white: {line}")

    def test_no_duplicate_tabindex_or_em_dashes_or_entity_emojis(self) -> None:
        dup_tab = re.compile(r'tabindex="0"[^>]*tabindex="0"')
        emoji_ent = re.compile(r"&#(9[0-9]{3}|1[0-9]{5});")
        emoji_chars = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
        for p in self._templates():
            if p.name == "_world_map.html":
                continue
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(dup_tab.search(line), f"{p.name}:{i} has duplicate tabindex")
                self.assertNotIn("\u2014", line, f"{p.name}:{i} contains literal em dash")
                self.assertIsNone(emoji_ent.search(line), f"{p.name}:{i} contains numeric emoji entity: {line}")
                self.assertIsNone(emoji_chars.search(line), f"{p.name}:{i} contains emoji/symbol char: {line}")

    def test_semantic_badge_tokens_immune_to_tailwind_purge(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        for name, val in (
            *dashboard_app.STATUS_COLORS.items(),
            *dashboard_app.REC_COLORS.items(),
            *db.APPLICATION_STATUS_COLORS.items(),
        ):
            self.assertIsInstance(val, str, f"{name} must map to semantic class string")
            self.assertTrue(val.startswith("pd-badge-"), f"{name} mapped to {val}")
            self.assertIn(f".{val}", css, f"Missing CSS rule .{val}")
        for tier, tup in db.TIER_STYLES.items():
            badge_cls, head_cls, label = tup
            self.assertIn(f".{badge_cls}", css, f"Tier {tier} missing .{badge_cls}")
            self.assertIn(f".{head_cls}", css, f"Tier {tier} missing .{head_cls}")
            self.assertTrue(label)


class DashboardBrandingAndBugFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self._tmp.name) / "academiq.sqlite"
        self._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        import sqlite3
        conn = sqlite3.connect(str(self.db_path))
        try:
            schema.create_all(conn)
        finally:
            conn.close()
        demo.seed_demo(self.db_path)
        self.client = TestClient(dashboard_app.app, base_url="http://127.0.0.1:8000")

    def tearDown(self) -> None:
        if self._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_db
        self._tmp.cleanup()

    def test_app_title_and_home_branding_and_followups_parity(self) -> None:
        self.assertEqual(dashboard_app.app.title, "Academiq")
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.text
        self.assertIn("<title>Overview &middot; Academiq</title>", html)
        self.assertIn("Academiq", html)
        self.assertIn("Review queue", html)
        self.assertIn("Open scholarships", html)
        stats = db.get_pipeline_stats(include_hidden=False)
        followups = db.get_follow_up_professors(days=21, include_hidden=False)
        self.assertEqual(stats["followups_needed"], len(followups))

    def test_professor_detail_hides_rank_none(self) -> None:
        res = self.client.get("/professors")
        self.assertEqual(res.status_code, 200)
        m = re.search(r'href="/professor/([^"]+)"', res.text)
        self.assertIsNotNone(m)
        detail = self.client.get(f"/professor/{m.group(1)}")
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("CSRankings #None", detail.text)
        self.assertNotIn("queued via cron worker", detail.text)
        self.assertIn("Academiq</title>", detail.text)

    def test_universities_singular_and_deadlines_track_label(self) -> None:
        uni_res = self.client.get("/universities")
        self.assertEqual(uni_res.status_code, 200)
        self.assertNotRegex(uni_res.text, r"<b>1</b>\s*<span[^>]*>professors</span>")
        self.assertRegex(uni_res.text, r"<b>1</b>\s*<span[^>]*>professor</span>")

        dl_res = self.client.get("/deadlines")
        self.assertEqual(dl_res.status_code, 200)
        self.assertNotIn(">Phd<", dl_res.text)
        self.assertIn(">PhD<", dl_res.text)

    def test_track_label_filter_values(self) -> None:
        self.assertEqual(dashboard_app._track_label("phd"), "PhD")
        self.assertEqual(dashboard_app._track_label("masters"), "MSc")
        self.assertEqual(dashboard_app._track_label("both"), "MSc + PhD")
        self.assertEqual(dashboard_app._track_label(None), "-")
