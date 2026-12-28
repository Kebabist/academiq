"""Privacy remediation Phase 1 regression tests.

Covers:
- No real Windows user-directory or local workspace paths in sanitized audit/doc files.
- Configurable dashboard display timezone backed by profile.toml (UTC fallback,
  explicit alternate timezone, missing profile/timezone, invalid timezone).
- Cross-page timezone label and timestamp formatting consistency.
- Neutral eligibility / visa labels while preserving underlying enum values and
  IANA timezone validation (including Asia/Tehran).

All tests use isolated temporary directories and synthetic demo data.
"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from academiq import demo, migrations
from academiq.dashboard import app as dashboard_app
from academiq.dashboard import scholarships_db as sdb

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Placeholder-only Windows user names allowed in generic docs/sanitized reports.
_ALLOWED_USER_PLACEHOLDERS = {
    "<user>",
    "<username>",
    "<owner_win_user>",
    "user",
    "username",
    "you",
    "name",
    "example",
    "...",
}


def _seed_temp_app(td: str) -> Path:
    db_path = Path(td) / "demo.sqlite"
    demo.seed_demo(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        migrations.run_migrations(conn)
        conn.execute(
            """INSERT INTO agent_tasks (professor_id, task_type, status, requested_at)
               VALUES (?, ?, ?, ?)""",
            ("ada-lovelace-analytical-engines-university", "fetch_papers", "done", "2026-01-15 12:30:00"),
        )
        conn.execute(
            """INSERT INTO status_history (professor_id, at, status, note, confirmed)
               VALUES (?, ?, ?, ?, ?)""",
            ("ada-lovelace-analytical-engines-university", "2026-01-15 12:30:00", "replied_interested", "Pending review", 0),
        )
        conn.execute(
            """UPDATE professors SET last_contacted_at = ? WHERE id = ?""",
            ("2026-01-15 12:30:00", "grace-hopper-nautical-computing-institute"),
        )
        conn.execute(
            """UPDATE evidence SET fetched_at = ? WHERE professor_id = ?""",
            ("2026-01-15 12:30:00", "ada-lovelace-analytical-engines-university"),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


class SanitizedAuditPathHygieneTests(unittest.TestCase):
    def test_sanitized_audit_and_docs_contain_no_local_paths_or_usernames(self) -> None:
        targets = sorted((_REPO_ROOT / "docs" / "audit").rglob("*"))
        targets.append(_REPO_ROOT / "docs" / "UI_UX_AUDIT_AND_REDESIGN.md")
        win_user_rx = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([^\\/\s\"'`<>:,;)]+)", re.I)
        local_ws_rx = re.compile(r"[A-Za-z]:[\\/]+profdash-2027", re.I)
        linux_home_rx = re.compile(r"/home/([^/\s\"'`<>:,;)]+)", re.I)
        appdata_tmp_rx = re.compile(r"AppData[\\/]+Local[\\/]+Temp", re.I)

        checked = 0
        for path in targets:
            if not path.is_file() or path.suffix.lower() not in {".md", ".json", ".csv", ".txt"}:
                continue
            checked += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            rel = path.relative_to(_REPO_ROOT).as_posix()
            for m in win_user_rx.finditer(text):
                self.assertIn(m.group(1).lower(), _ALLOWED_USER_PLACEHOLDERS, f"Real Windows user path in {rel}")
            self.assertIsNone(local_ws_rx.search(text), f"Workspace-specific path in {rel}")
            self.assertIsNone(appdata_tmp_rx.search(text), f"Local temp path in {rel}")
            for m in linux_home_rx.finditer(text):
                self.assertIn(m.group(1).lower(), _ALLOWED_USER_PLACEHOLDERS, f"Real Linux home path in {rel}")
        self.assertGreaterEqual(checked, 4)


class ConfigurableTimezoneDashboardTests(unittest.TestCase):
    def _reset_tz_cache(self) -> None:
        with dashboard_app._PROFILE_TZ_LOCK:
            dashboard_app._PROFILE_TZ_CACHE = (None, None, None, "UTC", dashboard_app._UTC)

    def _client_for(self, db_path: Path, profile_path: Path | None) -> tuple[TestClient, mock._patch]:
        self._reset_tz_cache()
        env = {"ACADEMIQ_DB_PATH": str(db_path)}
        if profile_path is not None:
            env["ACADEMIQ_PROFILE"] = str(profile_path)
        else:
            env.pop("ACADEMIQ_PROFILE", None)
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        if profile_path is None:
            os.environ.pop("ACADEMIQ_PROFILE", None)
        return TestClient(dashboard_app.app), patcher

    def test_utc_profile_renders_utc_label_and_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            prof = Path(td) / "profile.toml"
            prof.write_text('timezone = "UTC"\n', encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                r = client.get("/")
                self.assertEqual(r.status_code, 200)
                self.assertIn("Times shown in UTC (+00:00)", r.text)
                self.assertNotIn("Tehran time", r.text)
                self.assertIn("2026-01-15 12:30", r.text)
            finally:
                patcher.stop()

    def test_explicit_alternative_timezone_converts_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            prof = Path(td) / "profile.toml"
            prof.write_text('timezone = "America/New_York"\n', encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                r = client.get("/activity")
                self.assertEqual(r.status_code, 200)
                self.assertIn("Times shown in America/New_York (", r.text)
                self.assertNotIn("Tehran time", r.text)
                # 2026-01-15 12:30 UTC == 2026-01-15 07:30 EST (-05:00)
                self.assertIn("2026-01-15 07:30", r.text)
                self.assertNotIn("2026-01-15 12:30", r.text)
            finally:
                patcher.stop()

    def test_missing_profile_and_missing_timezone_fall_back_to_utc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            # Case 1: no profile file at all (isolate cwd and HOME)
            orig_cwd = os.getcwd()
            os.chdir(td)
            try:
                with mock.patch("academiq.paths.find_profile", return_value=None):
                    client, patcher = self._client_for(db_path, None)
                    try:
                        r = client.get("/")
                        self.assertEqual(r.status_code, 200)
                        self.assertIn("Times shown in UTC (+00:00)", r.text)
                        self.assertIn("2026-01-15 12:30", r.text)
                    finally:
                        patcher.stop()
            finally:
                os.chdir(orig_cwd)

            # Case 2: profile file exists but omits timezone key
            prof = Path(td) / "no_tz.toml"
            prof.write_text("[outreach]\nfollow_up_days = 14\n", encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                r = client.get("/activity")
                self.assertEqual(r.status_code, 200)
                self.assertIn("Times shown in UTC (+00:00)", r.text)
                self.assertIn("2026-01-15 12:30", r.text)
            finally:
                patcher.stop()

            # Case 3: ACADEMIQ_PROFILE points to a nonexistent file
            missing_prof = Path(td) / "does_not_exist.toml"
            client, patcher = self._client_for(db_path, missing_prof)
            try:
                r = client.get("/activity")
                self.assertEqual(r.status_code, 200)
                self.assertIn("Times shown in UTC (+00:00)", r.text)
            finally:
                patcher.stop()

    def test_invalid_malformed_nonstring_and_live_profile_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            prof = Path(td) / "profile.toml"
            for content in (
                'timezone = "Mars/Olympus"\n',
                'timezone = "   "\n',
                "timezone = 123\n",
                "[broken toml ===",
            ):
                prof.write_text(content, encoding="utf-8")
                client, patcher = self._client_for(db_path, prof)
                try:
                    r = client.get("/activity")
                    self.assertEqual(r.status_code, 200, content)
                    self.assertIn("Times shown in UTC (+00:00)", r.text, content)
                    self.assertIn("2026-01-15 12:30", r.text, content)
                finally:
                    patcher.stop()

            # Unrelated broken section does not break timezone parsing, and in-place edit invalidates cache.
            prof.write_text('timezone = "Europe/Berlin"\n[venues]\npreset = "nonexistent-preset"\n', encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                r1 = client.get("/activity")
                self.assertIn("Times shown in Europe/Berlin (", r1.text)
                self.assertIn("2026-01-15 13:30", r1.text)
                # Update profile in-place with a different timezone & size/mtime
                prof.write_text('timezone = "America/New_York"\n', encoding="utf-8")
                r2 = client.get("/activity")
                self.assertIn("Times shown in America/New_York (", r2.text)
                self.assertIn("2026-01-15 07:30", r2.text)
            finally:
                patcher.stop()

    def test_cross_page_timezone_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            prof = Path(td) / "profile.toml"
            prof.write_text('timezone = "Europe/Berlin"\n', encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                # 2026-01-15 12:30 UTC == 2026-01-15 13:30 CET (+01:00)
                pages = [
                    "/",
                    "/activity",
                    "/follow-ups",
                    "/professor/ada-lovelace-analytical-engines-university",
                ]
                labels = set()
                for url in pages:
                    r = client.get(url)
                    self.assertEqual(r.status_code, 200, url)
                    self.assertNotIn("Tehran time", r.text, url)
                    m = re.search(r"Times shown in ([^.<]+)", r.text)
                    self.assertIsNotNone(m, f"Missing timezone footer on {url}")
                    labels.add(m.group(1).strip())
                    self.assertIn("2026-01-15 13:30", r.text, f"Inconsistent timestamp on {url}")
                self.assertEqual(len(labels), 1, f"Mismatched labels across pages: {labels}")
                self.assertTrue(next(iter(labels)).startswith("Europe/Berlin ("))
            finally:
                patcher.stop()

    def test_neutral_eligibility_labels_preserve_enums_and_timezone_validation(self) -> None:
        self.assertEqual(
            sdb.ELIGIBILITY_STATUSES,
            ["confirmed", "likely", "unclear", "not_eligible", "unknown"],
        )
        for status, label in sdb.ELIGIBILITY_LABELS.items():
            self.assertNotIn("Iran", label, f"Hardcoded country label on {status}")
            self.assertTrue(label.startswith("Eligibility: "), label)
        # Underlying IANA validation still permits Asia/Tehran for user deadline records.
        self.assertTrue(sdb.valid_timezone("Asia/Tehran"))
        self.assertTrue(sdb.valid_timezone("UTC"))
        with tempfile.TemporaryDirectory() as td:
            db_path = _seed_temp_app(td)
            prof = Path(td) / "profile.toml"
            prof.write_text('timezone = "UTC"\n', encoding="utf-8")
            client, patcher = self._client_for(db_path, prof)
            try:
                r = client.get("/scholarships")
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("Iran-eligibility", r.text)
                self.assertNotIn("Iranian eligibility", r.text)
                self.assertIn("All eligibility states", r.text)
                rn = client.get("/scholarships/new")
                self.assertEqual(rn.status_code, 200)
                self.assertNotIn("Iranian eligibility", rn.text)
                self.assertIn("Eligibility status", rn.text)
                self.assertIn("Eligibility notes", rn.text)
            finally:
                patcher.stop()


if __name__ == "__main__":
    unittest.main()
