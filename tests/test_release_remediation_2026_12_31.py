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


class ServerErrorNegotiationTests(_TempDbCase):
    def test_500_negotiation_get_post_head_htmx_json_and_hx_false(self) -> None:
        from starlette.routing import Route

        def boom(request):
            raise RuntimeError("NEVER_LEAK_TOKEN_XYZ")

        route = Route("/__rel_boom__", boom, methods=["GET", "POST", "HEAD"])
        appmod.app.router.routes.append(route)
        try:
            c = TestClient(appmod.app, raise_server_exceptions=False)
            for method in ("GET", "POST"):
                r = c.request(method, "/__rel_boom__", headers={"Accept": "text/html", "Origin": "http://testserver"})
                self.assertEqual(r.status_code, 500, method)
                self.assertIn("text/html", r.headers.get("content-type", ""))
                self.assertNotIn("NEVER_LEAK_TOKEN_XYZ", r.text)
                self.assertEqual(r.headers.get("x-frame-options"), "DENY")
                self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")

            # HX-Request: false must NOT be treated as HTMX
            r_hx_false = c.get("/__rel_boom__", headers={"Accept": "text/html", "HX-Request": "false"})
            self.assertEqual(r_hx_false.status_code, 500)
            self.assertIn("text/html", r_hx_false.headers.get("content-type", ""))

            # HX-Request: true returns JSON 500 with security headers
            r_hx_true = c.get("/__rel_boom__", headers={"Accept": "text/html", "HX-Request": "true"})
            self.assertEqual(r_hx_true.status_code, 500)
            self.assertEqual(r_hx_true.json(), {"detail": "Internal Server Error"})
            self.assertEqual(r_hx_true.headers.get("x-frame-options"), "DENY")

            # HEAD with text/html returns empty 500 HTML response with headers
            r_head = c.head("/__rel_boom__", headers={"Accept": "text/html"})
            self.assertEqual(r_head.status_code, 500)
            self.assertIn("text/html", r_head.headers.get("content-type", ""))
            self.assertEqual(r_head.content, b"")
            self.assertEqual(r_head.headers.get("x-content-type-options"), "nosniff")

            # JSON request returns JSON 500
            r_json = c.get("/__rel_boom__", headers={"Accept": "application/json"})
            self.assertEqual(r_json.status_code, 500)
            self.assertEqual(r_json.json(), {"detail": "Internal Server Error"})

            # Fallback HTML still emits headers when TemplateResponse fails on POST
            with mock.patch.object(appmod.templates, "TemplateResponse", side_effect=RuntimeError("TPL_DOWN")):
                r_fb = c.post("/__rel_boom__", headers={"Accept": "text/html", "Origin": "http://testserver"})
            self.assertEqual(r_fb.status_code, 500)
            self.assertIn("text/html", r_fb.headers.get("content-type", ""))
            self.assertNotIn("TPL_DOWN", r_fb.text)
            self.assertEqual(r_fb.headers.get("x-frame-options"), "DENY")
        finally:
            appmod.app.router.routes.remove(route)


class GmailClientHardeningTests(_TempDbCase):
    def _fake_google_modules(self, *, creds_obj=None, flow_creds=None):
        import types

        fake_google = types.ModuleType("google")
        fake_oauth2 = types.ModuleType("google.oauth2")
        fake_creds_mod = types.ModuleType("google.oauth2.credentials")
        fake_creds_mod.Credentials = lambda **kw: creds_obj if creds_obj is not None else types.SimpleNamespace(
            valid=True, refresh_token=None, token="tok", expiry=None, **kw
        )
        fake_auth = types.ModuleType("google.auth")
        fake_transport = types.ModuleType("google.auth.transport")
        fake_req = types.ModuleType("google.auth.transport.requests")
        fake_req.Request = object
        fake_api = types.ModuleType("googleapiclient")
        fake_disc = types.ModuleType("googleapiclient.discovery")
        fake_disc.build = lambda *a, **kw: {"ok": True, "creds": kw.get("credentials")}
        fake_oauthlib = types.ModuleType("google_auth_oauthlib")
        fake_flow_mod = types.ModuleType("google_auth_oauthlib.flow")

        class _FakeFlow:
            @classmethod
            def from_client_secrets_file(cls, path, scopes):
                return cls()

            def run_local_server(self, port=0):
                return flow_creds

        fake_flow_mod.InstalledAppFlow = _FakeFlow
        return {
            "google": fake_google,
            "google.oauth2": fake_oauth2,
            "google.oauth2.credentials": fake_creds_mod,
            "google.auth": fake_auth,
            "google.auth.transport": fake_transport,
            "google.auth.transport.requests": fake_req,
            "googleapiclient": fake_api,
            "googleapiclient.discovery": fake_disc,
            "google_auth_oauthlib": fake_oauthlib,
            "google_auth_oauthlib.flow": fake_flow_mod,
        }

    def test_validate_scopes_fails_closed_on_missing_or_broadened(self) -> None:
        from academiq.gmail import client as gclient

        self.assertEqual(gclient._validate_scopes(gclient.SCOPES), list(gclient.SCOPES))
        self.assertEqual(gclient._validate_scopes([gclient.SCOPES[0]]), [gclient.SCOPES[0]])
        for bad in (
            None,
            [],
            "https://www.googleapis.com/auth/gmail.readonly",
            [""],
            ["https://www.googleapis.com/auth/gmail.modify"],
            list(gclient.SCOPES) + ["https://mail.google.com/"],
        ):
            with self.assertRaises(gclient.GmailUnavailable, msg=repr(bad)):
                gclient._validate_scopes(bad)

    def test_get_service_refresh_save_oserror_does_not_leak_or_corrupt(self) -> None:
        import sys
        import types
        from academiq.gmail import client as gclient

        tp = self.dir / "google_token.json"
        original = json.dumps({
            "token": "old",
            "refresh_token": "ref",
            "token_uri": "https://oauth2.example/token",
            "client_id": "cid",
            "client_secret": "csec",
            "scopes": [gclient.SCOPES[0]],
        })
        tp.write_text(original, encoding="utf-8")

        class _RefreshCreds:
            valid = False
            refresh_token = "ref"
            token = "new-tok"
            expiry = None

            def refresh(self, _req):
                self.token = "refreshed-tok"

        mods = self._fake_google_modules(creds_obj=_RefreshCreds())
        with mock.patch.dict(sys.modules, mods):
            with mock.patch.object(gclient, "save_token", side_effect=OSError("Read-only filesystem /secret/path")):
                with self.assertRaises(gclient.GmailUnavailable) as ctx:
                    gclient.get_service(tp)
        self.assertNotIn("/secret/path", str(ctx.exception))
        self.assertIn("permissions", str(ctx.exception).lower())
        self.assertEqual(tp.read_text(encoding="utf-8"), original)

        # run_oauth_flow with creds.scopes is None fails closed without writing token
        tp2 = self.dir / "oauth_token.json"
        bad_creds = types.SimpleNamespace(
            token="t", refresh_token="r", token_uri="u", client_id="i", client_secret="s", scopes=None
        )
        with mock.patch.dict(sys.modules, self._fake_google_modules(flow_creds=bad_creds)):
            with self.assertRaises(gclient.GmailUnavailable):
                gclient.run_oauth_flow(self.dir / "client_secret.json", tp2)
        self.assertFalse(tp2.exists())


class CsRankingsStreamingTests(_TempDbCase):
    def _mock_client(self, responder):
        import contextlib

        class _FakeClient:
            @contextlib.contextmanager
            def stream(self, method, url):
                yield responder(url)

            def close(self):
                pass

        return _FakeClient()

    def test_refresh_cache_uses_trust_env_false_and_streams_valid_csv(self) -> None:
        from academiq.ingest import csrankings as csr

        cache = self.dir / "csr"
        seen_kwargs = {}

        class _StubResp:
            headers = {"content-length": str(len(b"institution,region,countryabbrv\nMIT,northamerica,us\n"))}

            def raise_for_status(self):
                pass

            def iter_bytes(self):
                yield b"institution,region,countryabbrv\n"
                yield b"MIT,northamerica,us\n"

        import contextlib

        class _CaptureClient:
            def __init__(self, **kw):
                seen_kwargs.update(kw)

            @contextlib.contextmanager
            def stream(self, method, url):
                yield _StubResp()

            def close(self):
                pass

        with mock.patch.object(csr, "NEEDED_FILES", ["institutions.csv"]):
            with mock.patch.object(csr.httpx, "Client", _CaptureClient):
                csr.refresh_cache(cache, force=True, log=lambda *_: None)
        self.assertIs(seen_kwargs.get("trust_env"), False)
        self.assertTrue((cache / "institutions.csv").is_file())
        self.assertEqual([p.name for p in cache.iterdir()], ["institutions.csv"])

    def test_refresh_cache_rejects_oversized_truncated_invalid_and_error_without_replacing(self) -> None:
        from academiq.ingest import csrankings as csr

        cache = self.dir / "csr_err"
        cache.mkdir()
        dst = cache / "institutions.csv"
        dst.write_text("institution,region,countryabbrv\nGoodUni,europe,de\n", encoding="utf-8")

        class _Resp:
            def __init__(self, chunks, headers=None, raise_mid=False):
                self._chunks = chunks
                self.headers = headers or {}
                self._raise_mid = raise_mid

            def raise_for_status(self):
                pass

            def iter_bytes(self):
                for ch in self._chunks:
                    yield ch
                if self._raise_mid:
                    raise RuntimeError("stream reset")

        with mock.patch.object(csr, "NEEDED_FILES", ["institutions.csv"]):
            # Oversized body
            with mock.patch.object(csr, "_MAX_CSV_BYTES", 20):
                with self.assertRaises(ValueError):
                    csr.refresh_cache(cache, client=self._mock_client(lambda _: _Resp([b"x" * 25])), force=True, log=lambda *_: None)
            # Truncated body
            with self.assertRaises(ValueError):
                csr.refresh_cache(
                    cache,
                    client=self._mock_client(lambda _: _Resp([b"institution,region,countryabbrv\n"], headers={"content-length": "999"})),
                    force=True,
                    log=lambda *_: None,
                )
            # Invalid CSV header
            with self.assertRaises(ValueError):
                csr.refresh_cache(
                    cache,
                    client=self._mock_client(lambda _: _Resp([b"<html>not a csv</html>"])),
                    force=True,
                    log=lambda *_: None,
                )
            # Streaming exception
            with self.assertRaises(RuntimeError):
                csr.refresh_cache(
                    cache,
                    client=self._mock_client(lambda _: _Resp([b"institution,region,countryabbrv\n"], raise_mid=True)),
                    force=True,
                    log=lambda *_: None,
                )
            # Replacement failure cleans temp file
            with mock.patch.object(Path, "replace", side_effect=OSError("replace denied")):
                with self.assertRaises(OSError):
                    csr.refresh_cache(
                        cache,
                        client=self._mock_client(lambda _: _Resp([b"institution,region,countryabbrv\nNew,eu,de\n"])),
                        force=True,
                        log=lambda *_: None,
                    )

        self.assertIn("GoodUni", dst.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in cache.iterdir()], ["institutions.csv"])


if __name__ == "__main__":
    unittest.main()
