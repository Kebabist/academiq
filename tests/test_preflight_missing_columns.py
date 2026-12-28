"""Regression tests for missing canonical column detection in scripts/db_preflight.py.

All tests operate strictly on isolated temporary SQLite databases.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

from academiq import migrations, schema


def _load_preflight():
    spec = importlib.util.spec_from_file_location(
        "db_preflight_missing_cols",
        Path(__file__).resolve().parents[1] / "scripts" / "db_preflight.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_canonical_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        schema.create_all(conn)
        migrations.run_migrations(conn)
        conn.commit()
    finally:
        conn.close()


def _recreate_without_columns(path: Path, table: str, drop_cols: set[str], add_cols: list[tuple[str, str]] | None = None) -> None:
    """Rebuild *table* inside a temporary test DB without *drop_cols*, optionally adding *add_cols*."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        cols_info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        keep_defs: list[str] = []
        keep_names: list[str] = []
        for _cid, name, col_type, notnull, dflt, pk in cols_info:
            if name in drop_cols:
                continue
            parts = [f'"{name}"', col_type or "TEXT"]
            if pk:
                parts.append("PRIMARY KEY")
            if notnull and not pk:
                parts.append("NOT NULL")
            if dflt is not None:
                parts.append(f"DEFAULT {dflt}")
            keep_defs.append(" ".join(parts))
            keep_names.append(f'"{name}"')
        for col_name, col_type in add_cols or []:
            keep_defs.append(f'"{col_name}" {col_type}')
        tmp = f"__tmp_{table}"
        conn.execute(f'CREATE TABLE "{tmp}" ({", ".join(keep_defs)})')
        cols_csv = ", ".join(keep_names)
        conn.execute(f'INSERT INTO "{tmp}" ({cols_csv}) SELECT {cols_csv} FROM "{table}"')
        conn.execute(f'DROP TABLE "{table}"')
        conn.execute(f'ALTER TABLE "{tmp}" RENAME TO "{table}"')
        conn.commit()
    finally:
        conn.close()


class PreflightMissingCanonicalColumnsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.preflight = _load_preflight()

    def test_matching_canonical_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "canonical.sqlite"
            _make_canonical_db(db_path)
            report = self.preflight.run_preflight(db_path)
            self.assertTrue(report["read_only"])
            self.assertEqual(report["query_only"], 1)
            self.assertEqual(report["missing_canonical_columns"], {})
            self.assertEqual(report["legacy_extra_columns"], {})
            self.assertEqual(report["table_classification"]["missing_canonical"], [])

    def test_missing_canonical_column_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "missing_col.sqlite"
            _make_canonical_db(db_path)
            _recreate_without_columns(db_path, "discovery_candidates", {"degree_track"})
            report = self.preflight.run_preflight(db_path)
            self.assertEqual(
                report["missing_canonical_columns"],
                {"discovery_candidates": ["degree_track"]},
            )
            self.assertEqual(report["legacy_extra_columns"], {})

    def test_extra_legacy_column_preserves_existing_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "extra_col.sqlite"
            _make_canonical_db(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute('ALTER TABLE "discovery_runs" ADD COLUMN "legacy_note" TEXT')
                conn.commit()
            finally:
                conn.close()
            report = self.preflight.run_preflight(db_path)
            self.assertEqual(report["missing_canonical_columns"], {})
            self.assertEqual(report["legacy_extra_columns"], {"discovery_runs": ["legacy_note"]})

    def test_simultaneous_missing_and_extra_columns_same_table(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "both_drift.sqlite"
            _make_canonical_db(db_path)
            _recreate_without_columns(
                db_path,
                "discovery_candidates",
                {"degree_track"},
                add_cols=[("old_track_label", "TEXT")],
            )
            report = self.preflight.run_preflight(db_path)
            self.assertEqual(
                report["missing_canonical_columns"],
                {"discovery_candidates": ["degree_track"]},
            )
            self.assertEqual(
                report["legacy_extra_columns"],
                {"discovery_candidates": ["old_track_label"]},
            )

    def test_multiple_tables_with_different_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "multi_drift.sqlite"
            _make_canonical_db(db_path)
            _recreate_without_columns(db_path, "discovery_candidates", {"degree_track"})
            _recreate_without_columns(
                db_path,
                "discovery_runs",
                {"track_filter"},
                add_cols=[("legacy_run_tag", "TEXT")],
            )
            report = self.preflight.run_preflight(db_path)
            self.assertEqual(
                report["missing_canonical_columns"],
                {
                    "discovery_candidates": ["degree_track"],
                    "discovery_runs": ["track_filter"],
                },
            )
            self.assertEqual(
                report["legacy_extra_columns"],
                {"discovery_runs": ["legacy_run_tag"]},
            )

    def test_missing_canonical_table_not_listed_as_missing_columns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "missing_table.sqlite"
            _make_canonical_db(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute('DROP TABLE "discovery_runs"')
                conn.commit()
            finally:
                conn.close()
            report = self.preflight.run_preflight(db_path)
            self.assertIn("discovery_runs", report["table_classification"]["missing_canonical"])
            self.assertNotIn("discovery_runs", report["missing_canonical_columns"])
            self.assertEqual(report["missing_canonical_columns"], {})


if __name__ == "__main__":
    unittest.main()
