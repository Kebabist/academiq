"""Regression tests for the 2026-12-31 final release remediation."""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from academiq import migrations, schema, scholarships_export as sexp
from academiq.dashboard import scholarships_db as sdb


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="academiq-rel-20261231-")
        self.dir = Path(self._tmp.name)
        self.db_path = self.dir / "test.sqlite"
        self._old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db_path)
        conn = sqlite3.connect(str(self.db_path))
        try:
            schema.create_all(conn)
            migrations.run_migrations(conn)
        finally:
            conn.close()

    def tearDown(self) -> None:
        if self._old_db is None:
            os.environ.pop("ACADEMIQ_DB_PATH", None)
        else:
            os.environ["ACADEMIQ_DB_PATH"] = self._old_db
        self._tmp.cleanup()


class ExportConcurrencyTests(_TempDbCase):
    def test_default_export_dir_unique_within_same_second(self) -> None:
        fixed_dt = mock.MagicMock()
        fixed_dt.strftime.return_value = "20261231-120000"
        with mock.patch.object(sexp, "datetime") as mock_dt:
            mock_dt.now.return_value = fixed_dt
            dirs = {sexp.default_export_dir(self.db_path) for _ in range(32)}
        self.assertEqual(len(dirs), 32)
        for d in dirs:
            self.assertTrue(d.name.startswith("export_20261231-120000-"))

    def test_concurrent_exports_same_new_and_existing_dir_serialize_cleanly(self) -> None:
        sdb.create_scholarship({"name": "Alpha Sch", "university": "Uni A", "country": "DE"})
        out = self.dir / "shared_export"
        barrier = threading.Barrier(4)

        def run_one(_: int) -> dict:
            barrier.wait(timeout=5)
            return sexp.export_all(self.db_path, out)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            manifests = list(pool.map(run_one, range(4)))
        self.assertEqual(len(manifests), 4)
        disk_manifest = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
        self.assertIn("manifest", disk_manifest["files"])
        self.assertEqual(disk_manifest["files"], manifests[-1]["files"])
        leftovers = [p.name for p in self.dir.iterdir() if p.name.startswith(".shared_export-")]
        self.assertEqual(leftovers, [])
        self.assertEqual(sexp._EXPORT_LOCKS, {})

    def test_concurrent_export_lock_timeout_is_bounded(self) -> None:
        sdb.create_scholarship({"name": "Lock Sch", "university": "Uni L", "country": "DE"})
        out = self.dir / "locked_export"
        target_key = str(out.resolve(strict=False))
        entered = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with sexp._export_target_lock(target_key, timeout=5.0):
                entered.set()
                release.wait(timeout=5.0)

        t = threading.Thread(target=holder)
        t.start()
        try:
            self.assertTrue(entered.wait(timeout=5.0))
            with self.assertRaises(TimeoutError):
                sexp.export_all(self.db_path, out, lock_timeout=0.1)
        finally:
            release.set()
            t.join(timeout=5.0)
        self.assertEqual(sexp._EXPORT_LOCKS, {})

    def test_export_rejects_regular_file_and_subdir_collision(self) -> None:
        sdb.create_scholarship({"name": "Target Sch", "university": "Uni T", "country": "FR"})
        reg = self.dir / "existing_file"
        reg.write_text("keep me", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            sexp.export_all(self.db_path, reg)
        self.assertEqual(reg.read_text(encoding="utf-8"), "keep me")

        existing_dir = self.dir / "dir_with_collision"
        existing_dir.mkdir()
        (existing_dir / "funding_database.json").mkdir()
        with self.assertRaises(IsADirectoryError):
            sexp.export_all(self.db_path, existing_dir)
        self.assertFalse((existing_dir / "export_manifest.json").exists())

    def test_export_midway_failure_hides_manifest_and_incomplete_rollback_preserves_backup(self) -> None:
        sdb.create_scholarship({"name": "Old Sch", "university": "U1", "country": "DE"})
        out = self.dir / "rollback_export"
        sexp.export_all(self.db_path, out)
        old_json = (out / "funding_database.json").read_text(encoding="utf-8")
        old_manifest = (out / "export_manifest.json").read_text(encoding="utf-8")
        sentinel = out / "unrelated.txt"
        sentinel.write_text("untouched", encoding="utf-8")

        sdb.create_scholarship({"name": "New Sch", "university": "U2", "country": "FR"})
        real_replace = Path.replace
        state = {"count": 0, "fail_rb": False}

        def flaky(self_p: Path, target: Path):
            if target.parent == out and self_p.parent != out and "-bak-" not in self_p.parent.name:
                state["count"] += 1
                if state["count"] == 3:
                    state["fail_rb"] = True
                    raise OSError("disk full mid-export")
            if state["fail_rb"] and "-bak-" in self_p.parent.name:
                raise OSError("cannot restore backup")
            return real_replace(self_p, target)

        with mock.patch.object(Path, "replace", flaky):
            with self.assertLogs("academiq.scholarships_export", level="WARNING") as cm:
                with self.assertRaises(OSError) as ctx:
                    sexp.export_all(self.db_path, out)
        self.assertIn("preserved at", str(ctx.exception))
        self.assertTrue(any("preserved at" in line for line in cm.output))
        bak_dirs = [p for p in self.dir.iterdir() if p.name.startswith(".rollback_export-bak-")]
        self.assertEqual(len(bak_dirs), 1)
        self.assertGreaterEqual(len(list(bak_dirs[0].iterdir())), 1)
        self.assertEqual((out / "export_manifest.json").read_text(encoding="utf-8"), old_manifest)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        shutil.rmtree(bak_dirs[0], ignore_errors=True)
        self.assertNotEqual(old_json, "")

    def test_export_dangling_symlink_fails_closed_if_symlinks_supported(self) -> None:
        sym = self.dir / "dangling_export"
        try:
            os.symlink(str(self.dir / "does_not_exist"), str(sym))
        except OSError:
            self.skipTest("OS/user policy disallows creating symlinks")
        with self.assertRaises(FileExistsError):
            sexp.export_all(self.db_path, sym)


if __name__ == "__main__":
    unittest.main()
