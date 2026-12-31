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

from fastapi.testclient import TestClient

from academiq import migrations, schema, scholarships_export as sexp
from academiq.dashboard import app as appmod
from academiq.dashboard import scholarships_db as sdb
from academiq.discovery import store as dstore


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


class EncodingAndValidationTests(_TempDbCase):
    def test_dom_id_and_position_row_encoding_for_adversarial_ids(self) -> None:
        from urllib.parse import quote

        ids = [
            "pos space%1?q#h",
            "pos.dot'quote\"dbl",
            "pos-café-東京",
            "pos/slash",
        ]
        dom_ids = [appmod._dom_id(i) for i in ids]
        self.assertEqual(len(set(dom_ids)), len(ids))
        for tok in dom_ids:
            self.assertRegex(tok, r"^[0-9a-f]{16}$")

        conn = sqlite3.connect(str(self.db_path))
        try:
            for pid in ids:
                conn.execute(
                    "INSERT INTO positions (id, title, institution, location_country, status, application_status) "
                    "VALUES (?, ?, 'Enc Uni', 'Germany', 'new', 'not_applied')",
                    (pid, f"Title {pid}"),
                )
            conn.commit()
        finally:
            conn.close()

        c = TestClient(appmod.app, headers={"Origin": "http://testserver"})
        page = c.get("/positions")
        self.assertEqual(page.status_code, 200)
        for pid in ids:
            tok = appmod._dom_id(pid)
            enc = quote(pid, safe="")
            self.assertIn(f'id="pos-row-{tok}"', page.text)
            self.assertIn(f'hx-target="#pos-row-{tok}"', page.text)
            self.assertIn(f'hx-post="/position/{enc}/application-status"', page.text)

        # Round-trip update works for spaces, %, ?, #, dots, quotes, Unicode (excluding '/')
        for pid in ids[:-1]:
            enc = quote(pid, safe="")
            r = c.post(f"/position/{enc}/application-status", data={"application_status": "applied"})
            self.assertEqual(r.status_code, 200, (pid, r.status_code))
            self.assertIn(f'id="pos-row-{appmod._dom_id(pid)}"', r.text)

        # Starlette 1.11.2 decodes %2F before single-segment routing, returning 404
        r_slash = c.post(
            f"/position/{quote('pos/slash', safe='')}/application-status",
            data={"application_status": "applied"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_slash.status_code, 404)

    def test_shortlist_track_validation_and_link_encoding(self) -> None:
        c = TestClient(appmod.app, headers={"Origin": "http://testserver"})
        for valid in ("", "both", "phd", "masters"):
            r = c.get("/shortlist", params={"track": valid} if valid else None)
            self.assertEqual(r.status_code, 200, valid)
        for invalid in ("phd&min_score=1#x", "bogus", "../admin"):
            r = c.get("/shortlist", params={"track": invalid}, headers={"Accept": "application/json"})
            self.assertEqual(r.status_code, 400, invalid)
            r_post = c.post(
                "/professor/missing/mark-contacted",
                data={"track": invalid, "min_score": "7"},
                headers={"Accept": "application/json"},
            )
            self.assertEqual(r_post.status_code, 400, invalid)


class DeadlineAndDocumentTransactionTests(_TempDbCase):
    def test_deadline_routes_return_404_on_concurrent_delete(self) -> None:
        sid = sdb.create_scholarship({"name": "Race Sch", "university": "Uni R", "country": "DE"})
        did = sdb.add_deadline(sid, {"deadline_type": "Scholarship application", "deadline_date": "2027-07-01"})
        c = TestClient(appmod.app, headers={"Origin": "http://testserver", "Accept": "application/json"})

        with mock.patch.object(sdb, "update_deadline", return_value=False):
            r_upd = c.post(
                f"/deadlines/{did}/update",
                data={"deadline_type": "Scholarship application", "deadline_date": "2027-07-02"},
                follow_redirects=False,
            )
        self.assertEqual(r_upd.status_code, 404)

        with mock.patch.object(sdb, "delete_deadline", return_value=False):
            r_del = c.post(f"/deadlines/{did}/delete", follow_redirects=False)
        self.assertEqual(r_del.status_code, 404)

    def test_concurrent_delete_deadline_logs_once(self) -> None:
        sid = sdb.create_scholarship({"name": "Del Sch", "university": "Uni D", "country": "DE"})
        did = sdb.add_deadline(sid, {"deadline_type": "Scholarship application", "deadline_date": "2027-08-01"})
        barrier = threading.Barrier(2)

        def attempt(_: int) -> bool:
            barrier.wait(timeout=5)
            return sdb.delete_deadline(did)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual(sorted(results), [False, True])
        conn = sqlite3.connect(str(self.db_path))
        try:
            logs = conn.execute(
                "SELECT COUNT(*) FROM funding_history WHERE entity_id=? AND action='deadline_delete'",
                (sid,),
            ).fetchone()[0]
            self.assertEqual(logs, 1)
        finally:
            conn.close()

    def test_concurrent_add_document_dedup_and_distinct_sort_order(self) -> None:
        sid = sdb.create_scholarship({"name": "Doc Sch", "university": "Uni C", "country": "DE"})
        barrier = threading.Barrier(2)

        def add_dup(label: str) -> str:
            barrier.wait(timeout=5)
            try:
                sdb.add_document(sid, {"name": label})
                return "ok"
            except sdb.ValidationError:
                return "dup"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            res = list(pool.map(add_dup, ["CV", "cv"]))
        self.assertEqual(sorted(res), ["dup", "ok"])

        barrier2 = threading.Barrier(2)

        def add_distinct(label: str) -> int:
            barrier2.wait(timeout=5)
            return sdb.add_document(sid, {"name": label})

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(add_distinct, ["Transcript", "SOP"]))
        conn = sqlite3.connect(str(self.db_path))
        try:
            orders = [
                r[0] for r in conn.execute(
                    "SELECT sort_order FROM scholarship_documents WHERE scholarship_id=? ORDER BY sort_order",
                    (sid,),
                ).fetchall()
            ]
            self.assertEqual(orders, [1, 2, 3])
        finally:
            conn.close()


class CustomSourceDeletionTests(_TempDbCase):
    def test_delete_custom_source_reconciles_duplicates_and_rolls_back(self) -> None:
        conn = dstore.connect(self.db_path)
        try:
            ok, err = dstore.add_custom_source(
                conn, source_id="cust_src_a", organization="Org A",
                urls=["https://a.example.org/list"], connector="official_page",
                entity_types="scholarship", resolve_dns=False,
            )
            self.assertTrue(ok, err)
            run_a = dstore.start_run(conn, "cust_src_a", "official_page", "q", "manual", "both")
            cid_a = conn.execute(
                "INSERT INTO discovery_candidates (source_id, run_id, entity_type, name, url, dedup_key, review_status) "
                "VALUES ('cust_src_a', ?, 'scholarship', 'SrcA Cand', 'https://a.example.org/1', 'a-1', 'pending')",
                (run_a,),
            ).lastrowid
            run_b = dstore.start_run(conn, "ror", "ror_api", "q", "manual", "both")
            cid_orphan = conn.execute(
                "INSERT INTO discovery_candidates (source_id, run_id, entity_type, name, url, dedup_key, duplicate_of, "
                "match_confidence, match_reason, review_status) "
                "VALUES ('ror', ?, 'scholarship', 'Orphan Dup', 'https://b.example.org/1', 'b-1', ?, 'possible', 'matched #1', 'duplicate')",
                (run_b, cid_a),
            ).lastrowid
            cid_entity = conn.execute(
                "INSERT INTO discovery_candidates (source_id, run_id, entity_type, name, url, dedup_key, duplicate_of, "
                "matched_entity_type, matched_entity_id, match_confidence, review_status) "
                "VALUES ('ror', ?, 'scholarship', 'Entity Dup', 'https://b.example.org/2', 'b-2', ?, 'scholarship', 'SCH-1', 'confident', 'duplicate')",
                (run_b, cid_a),
            ).lastrowid
            conn.commit()

            # Simulate a prior SELECT before calling delete_custom_source
            conn.execute("SELECT COUNT(*) FROM discovery_sources").fetchone()

            # Verify rollback preserves source and surviving duplicate state on failure
            real_exec = conn.execute
            class _BoomConn:
                def __getattr__(self, name):
                    return getattr(conn, name)
                def execute(self, sql, params=()):
                    if "DELETE FROM discovery_sources" in sql:
                        raise sqlite3.OperationalError("injected delete failure")
                    return real_exec(sql, params)

            with self.assertRaises(sqlite3.OperationalError):
                dstore.delete_custom_source(_BoomConn(), "cust_src_a")  # type: ignore[arg-type]
            self.assertIsNotNone(dstore.get_source(conn, "cust_src_a"))
            still_dup = conn.execute(
                "SELECT review_status, duplicate_of FROM discovery_candidates WHERE id=?", (cid_orphan,)
            ).fetchone()
            self.assertEqual((still_dup["review_status"], still_dup["duplicate_of"]), ("duplicate", cid_a))

            # Real delete succeeds and reconciles surviving candidates
            ok_rm, _ = dstore.delete_custom_source(conn, "cust_src_a")
            self.assertTrue(ok_rm)
            orphan = conn.execute(
                "SELECT review_status, duplicate_of, match_confidence FROM discovery_candidates WHERE id=?", (cid_orphan,)
            ).fetchone()
            self.assertEqual((orphan["review_status"], orphan["duplicate_of"], orphan["match_confidence"]),
                             ("needs_review", None, "new"))
            hist = conn.execute(
                "SELECT action, old_status, new_status FROM discovery_review_history WHERE candidate_id=?", (cid_orphan,)
            ).fetchone()
            self.assertEqual((hist["action"], hist["old_status"], hist["new_status"]),
                             ("recheck", "duplicate", "needs_review"))
            ent = conn.execute(
                "SELECT review_status, duplicate_of FROM discovery_candidates WHERE id=?", (cid_entity,)
            ).fetchone()
            self.assertEqual((ent["review_status"], ent["duplicate_of"]), ("duplicate", None))

            # Repeated deletion fails cleanly
            ok_again, msg_again = dstore.delete_custom_source(conn, "cust_src_a")
            self.assertFalse(ok_again)
            self.assertIn("not found", msg_again.lower())
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
