"""Browser-level regression tests for discovery dashboard forms.

These tests launch a real Chromium/Chrome browser, click the actual controls on
the discovery overview and queue pages, and check the resulting database state.
They speak the browser's DevTools protocol directly, so they add no test
dependency. Set ACADEMIQ_BROWSER_PATH if Chromium/Chrome is not found
automatically. The tests skip when no browser is available.
"""
from __future__ import annotations

import base64
import contextlib
import glob
import http.client
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

import uvicorn

from academiq import migrations, schema
from academiq.dashboard import app as appmod
from academiq.discovery import service, store

_DEFAULT = object()


def _find_browser() -> str | None:
    env = os.environ.get("ACADEMIQ_BROWSER_PATH")
    if env and Path(env).is_file():
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "microsoft-edge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    home = Path.home()
    candidates: list[str] = []
    if sys.platform == "win32":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                     os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            for rel in ("Google/Chrome/Application/chrome.exe",
                        "Chromium/Application/chrome.exe",
                        "Microsoft/Edge/Application/msedge.exe"):
                candidates.append(str(Path(base) / rel))
        candidates += glob.glob(str(home / "AppData/Local/ms-playwright/chromium-*/chrome-win*/chrome.exe"))
        candidates += glob.glob(
            str(home / "AppData/Local/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-win*/"
                "chrome-headless-shell.exe"))
    elif sys.platform == "darwin":
        candidates += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                       "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    candidates += glob.glob(str(home / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
    candidates += glob.glob(str(home / ".cache/ms-playwright/chromium_headless_shell-*/"
                                "chrome-headless-shell-linux*/chrome-headless-shell"))
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _devtools_ws_url(port: int) -> str | None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/json/version")
        resp = conn.getresponse()
        if resp.status == 200:
            return json.loads(resp.read().decode("utf-8")).get("webSocketDebuggerUrl")
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()
    return None


class _WebSocket:
    """Minimal blocking WebSocket client for local DevTools traffic."""

    def __init__(self, url: str):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        self.sock = socket.create_connection((host, port), timeout=20)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("DevTools websocket closed during handshake")
            buf += chunk
        header, _, self._buf = buf.partition(b"\r\n\r\n")
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"DevTools websocket handshake failed: {header[:200]!r}")

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("DevTools websocket closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text: str) -> None:
        self._frame(0x1, text.encode("utf-8"))

    def recv(self) -> str:
        while True:
            first, second = self._read(2)
            opcode, length = first & 0x0F, second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(length)  # server frames are never masked
            if opcode == 0x9:  # ping -> pong
                self._frame(0xA, payload)
            elif opcode == 0x8:
                raise ConnectionError("DevTools websocket closed by browser")
            elif opcode == 0x1:
                return payload.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class _CDP:
    """CDP JSON-RPC client. `session_id` routes calls to an attached page target."""

    def __init__(self, ws: _WebSocket):
        self.ws = ws
        self.session_id: str | None = None
        self._next_id = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0,
             session_id=_DEFAULT) -> dict:
        self._next_id += 1
        request_id = self._next_id
        message: dict = {"id": request_id, "method": method, "params": params or {}}
        sid = self.session_id if session_id is _DEFAULT else session_id
        if sid:
            message["sessionId"] = sid
        self.ws.send(json.dumps(message))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = json.loads(self.ws.recv())
            if reply.get("id") == request_id:
                if "error" in reply:
                    raise RuntimeError(f"{method} failed: {reply['error']}")
                return reply.get("result", {})
        raise TimeoutError(f"{method} timed out")

    def close(self) -> None:
        self.ws.close()


class _Browser:
    """Small Chromium driver over the DevTools protocol."""

    def __init__(self, executable: str):
        self._profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.port = _free_port()
        args = [
            executable, "--headless", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", "--disable-extensions", "--disable-background-networking",
            "--no-first-run", "--no-default-browser-check", "--window-size=1280,900",
            f"--remote-debugging-port={self.port}", f"--user-data-dir={self._profile.name}",
            "about:blank",
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        self.proc: subprocess.Popen | None = None
        self.cdp: _CDP | None = None
        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags
            )
            self._connect()
        except Exception:
            self.close()
            raise

    def _connect(self) -> None:
        deadline = time.monotonic() + 20
        browser_ws = None
        while time.monotonic() < deadline and not browser_ws:
            browser_ws = _devtools_ws_url(self.port)
            if not browser_ws:
                time.sleep(0.1)
        if not browser_ws:
            raise RuntimeError("Chromium DevTools endpoint did not answer")
        self.cdp = _CDP(_WebSocket(browser_ws))
        target = self.cdp.call("Target.createTarget", {"url": "about:blank"}, session_id=None)
        attach = self.cdp.call(
            "Target.attachToTarget", {"targetId": target["targetId"], "flatten": True}, session_id=None
        )
        self.cdp.session_id = attach["sessionId"]

    def goto(self, url: str) -> None:
        self.cdp.call("Page.enable")
        self.cdp.call("Page.navigate", {"url": url})
        self.wait_for(
            "document.readyState === 'complete' && location.href.startsWith(" + json.dumps(url) + ")",
            desc=f"page load {url}",
        )

    def eval(self, expression: str):
        result = self.cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"].get("text", "JavaScript error"))
        return result.get("result", {}).get("value")

    def wait_for(self, expression: str, timeout: float = 15.0, desc: str = "condition"):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                value = self.eval(expression)
                if value:
                    return value
                last = value
            except Exception as exc:  # navigation can replace the JS context
                last = exc
            time.sleep(0.1)
        raise AssertionError(f"Timed out waiting for {desc}; last result: {last!r}")

    def _center(self, selector: str) -> dict:
        rect = self.eval(
            "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
            " if (!el) return null; el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
            " const r = el.getBoundingClientRect();"
            " return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()"
        )
        if not rect:
            raise AssertionError(f"Element not found: {selector}")
        return rect

    def click(self, selector: str) -> None:
        rect = self._center(selector)
        for kind in ("mousePressed", "mouseReleased"):
            self.cdp.call("Input.dispatchMouseEvent", {
                "type": kind, "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1,
            })

    def type_into(self, selector: str, text: str) -> None:
        self.click(selector)
        self.cdp.call("Input.insertText", {"text": text})

    def close(self) -> None:
        if self.cdp is not None:
            try:
                self.cdp.call("Browser.close", session_id=None, timeout=5.0)
            except Exception:
                pass
            self.cdp.close()
            self.cdp = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self._profile.cleanup()
        except Exception:
            pass


def _stage_db(path: Path) -> list[int]:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.commit()
    conn.close()
    service.ensure_ready(path)
    conn = store.connect(path)
    ids = []
    try:
        for i, entity_type in enumerate(("university", "research_group", "professor"), start=1):
            cid, _ = store.stage_candidate(
                conn,
                {"entity_type": entity_type, "external_id": f"browser-{i}",
                 "name": f"Browser Candidate {i}", "university": "Test University",
                 "country": "Germany", "url": f"https://example.org/{i}",
                 "summary": "Browser regression candidate.", "confidence": 0.5},
                "ror", 1, "2026-01-01", None, None,
            )
            ids.append(int(cid))
    finally:
        conn.close()
    return ids


def _rows(db: Path, sql: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


class DiscoveryBrowserTests(unittest.TestCase):
    browser_path: str | None = None

    @classmethod
    def setUpClass(cls):
        cls.browser_path = _find_browser()
        if not cls.browser_path:
            raise unittest.SkipTest(
                "No Chromium/Chrome browser found; set ACADEMIQ_BROWSER_PATH to run browser tests."
            )

    def setUp(self):
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db = Path(td.name) / "browser.sqlite"
        self.ids = _stage_db(self.db)
        old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)

        def restore_env():
            if old_db is None:
                os.environ.pop("ACADEMIQ_DB_PATH", None)
            else:
                os.environ["ACADEMIQ_DB_PATH"] = old_db

        self.addCleanup(restore_env)
        self.port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(appmod.app, host="127.0.0.1", port=self.port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop_server():
            server.should_exit = True
            thread.join(timeout=5)

        self.addCleanup(stop_server)
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError(f"Dashboard server did not start on port {self.port}")
        self.base = f"http://127.0.0.1:{self.port}"
        self.browser = _Browser(self.browser_path or "")
        self.addCleanup(self.browser.close)

    def test_mark_as_seen_submits_and_updates_db_and_banner(self):
        self.browser.goto(f"{self.base}/discovery")
        self.browser.wait_for("document.body.innerText.includes(" + json.dumps(
            "3 new candidate(s) since your last visit.") + ")",
            desc="digest banner on discovery page")

        self.browser.click('form[action="/discovery/digest/seen"] button[type="submit"]')
        self.browser.wait_for(
            "location.pathname === '/discovery' && document.readyState === 'complete'"
            " && !document.body.innerText.includes('since your last visit')",
            desc="digest banner to clear after Mark as seen",
        )

        rows = _rows(self.db, "SELECT value FROM discovery_settings WHERE key='last_seen_candidate_id'")
        self.assertEqual([r["value"] for r in rows], [str(max(self.ids))])
        self.assertEqual(self.browser.eval("document.querySelectorAll('form[action=\"/discovery/digest/seen\"]').length"), 0)

    def test_bulk_approve_reject_defer_submit_and_update_db(self):
        self.browser.goto(f"{self.base}/discovery/queue")
        self.assertIn("Discovery review queue", self.browser.eval("document.title"))

        steps = [
            (self.ids[0], "approve", "approved", "Browser bulk approve check"),
            (self.ids[1], "reject", "rejected", "Browser bulk reject check"),
            (self.ids[2], "defer", "deferred", "Browser bulk defer check"),
        ]
        for cid, action, expected, note in steps:
            with self.subTest(action=action, candidate_id=cid):
                self.browser.click(
                    f'form[action="/discovery/queue/bulk"] input[name="candidate_ids"][value="{cid}"]'
                )
                self.browser.type_into('form[action="/discovery/queue/bulk"] input[name="note"]', note)
                self.browser.click(
                    f'form[action="/discovery/queue/bulk"] button[name="action"][value="{action}"]'
                )
                ran = f"Bulk {action}: 1 done"
                self.browser.wait_for(
                    "location.pathname === '/discovery/queue' && document.readyState === 'complete'"
                    " && new URLSearchParams(location.search).get('ran') === " + json.dumps(ran),
                    desc=f"redirect after bulk {action}",
                )

                status = _rows(self.db, "SELECT review_status FROM discovery_candidates WHERE id=?", (cid,))
                self.assertEqual(status[0]["review_status"], expected)
                history = _rows(
                    self.db,
                    "SELECT action, old_status, new_status, note, reviewer FROM discovery_review_history "
                    "WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
                    (cid,),
                )
                self.assertEqual(history, [{
                    "action": action, "old_status": "pending", "new_status": expected,
                    "note": note, "reviewer": "dashboard",
                }])

        # Each action must change only its own candidate; the other two stay as they are.
        final = {r["id"]: r["review_status"] for r in _rows(self.db, "SELECT id, review_status FROM discovery_candidates")}
        self.assertEqual(final, {self.ids[0]: "approved", self.ids[1]: "rejected", self.ids[2]: "deferred"})

    def test_sources_page_renders_registry_and_controls(self):
        self.browser.goto(f"{self.base}/discovery/sources")
        self.assertEqual(
            self.browser.eval("document.querySelector('h1')?.textContent.trim() || ''"),
            "Discovery sources and collection runs",
        )
        self.assertEqual(self.browser.eval("document.body.innerText.includes('Internal Server Error')"), False)

        source_ids = [r["id"] for r in _rows(self.db, "SELECT id FROM discovery_sources ORDER BY id")]
        self.assertTrue(source_ids)
        rendered = self.browser.eval("""(() => ({
          updateForms: [...document.querySelectorAll('form[action^="/discovery/sources/"][action$="/update"]')]
            .map(f => f.getAttribute('action').split('/')[3]),
          runForms: [...document.querySelectorAll('form[action^="/discovery/sources/"][action$="/run"]')]
            .map(f => f.getAttribute('action').split('/')[3]),
          scheduleInputs: document.querySelectorAll('form[action$="/update"] input[name="schedule_days"]').length,
          enabledToggles: document.querySelectorAll('form[action$="/update"] input[type="checkbox"][name="enabled"]').length,
          hasNavLinks: !!document.querySelector('a[href="/discovery"][href], a[href="/discovery/queue"]'),
        }))()""")
        self.assertEqual(sorted(rendered["updateForms"]), sorted(source_ids))
        self.assertEqual(sorted(rendered["runForms"]), sorted(source_ids))
        self.assertEqual(rendered["scheduleInputs"], len(source_ids))
        self.assertEqual(rendered["enabledToggles"], len(source_ids))
        self.assertTrue(rendered["hasNavLinks"])

    def test_add_custom_source_ssrf_and_active_queue_filter(self):
        self.browser.goto(f"{self.base}/discovery/sources")
        self.browser.eval("document.querySelector('details summary')?.click()")
        self.browser.wait_for("document.querySelector('details')?.open === true", desc="custom source form opens")
        # SSRF URL must be rejected cleanly with an error banner.
        self.browser.type_into('form[action="/discovery/sources/add"] input[name="source_id"]', "browser-bad")
        self.browser.type_into('form[action="/discovery/sources/add"] input[name="organization"]', "Bad SSRF")
        self.browser.type_into('form[action="/discovery/sources/add"] textarea[name="urls"]', "http://127.0.0.1:8000/internal")
        self.browser.click('form[action="/discovery/sources/add"] button[type="submit"]')
        self.browser.wait_for(
            "location.pathname === '/discovery/sources' && document.body.innerText.includes('Invalid URL')",
            desc="SSRF error banner shown",
        )
        self.assertEqual(_rows(self.db, "SELECT id FROM discovery_sources WHERE id='browser-bad'"), [])
        # Valid custom RSS source persists in SQLite.
        self.browser.eval("document.querySelector('details summary')?.click()")
        self.browser.wait_for("document.querySelector('details')?.open === true", desc="custom source form reopens")
        self.browser.type_into('form[action="/discovery/sources/add"] input[name="source_id"]', "browser-rss")
        self.browser.type_into('form[action="/discovery/sources/add"] input[name="organization"]', "Browser RSS")
        self.browser.type_into('form[action="/discovery/sources/add"] textarea[name="urls"]', "https://uni.example.org/feed.rss")
        self.browser.click('form[action="/discovery/sources/add"] button[type="submit"]')
        self.browser.wait_for(
            "location.pathname === '/discovery/sources' && document.body.innerText.includes('browser-rss')",
            desc="custom source appears after save",
        )
        self.assertEqual(len(_rows(self.db, "SELECT id FROM discovery_sources WHERE id='browser-rss' AND is_custom=1")), 1)
        # Seed an expired row directly and confirm Active (excl. expired) hides it while keeping undated rows.
        conn = sqlite3.connect(str(self.db))
        conn.execute(
            "INSERT INTO discovery_candidates (source_id, entity_type, external_id, name, review_status, opportunity_status, deadline_date, discovered_at, updated_at) "
            "VALUES ('browser-rss', 'scholarship', 'exp-b1', 'EXPIRED_BROWSER_ITEM', 'pending', 'expired', '2020-01-01', '2026-12-01', '2026-12-01')"
        )
        conn.commit()
        conn.close()
        self.browser.goto(f"{self.base}/discovery/queue?opportunity_status=active")
        self.browser.wait_for("document.readyState === 'complete'", desc="active queue loaded")
        body_text = self.browser.eval("document.body.innerText")
        self.assertNotIn("EXPIRED_BROWSER_ITEM", body_text)
        self.assertIn("Browser Candidate", body_text) if "Browser Candidate" in body_text else self.assertGreaterEqual(
            self.browser.eval("document.querySelectorAll('input[name=\"candidate_ids\"]').length"), 1
        )

    def test_select_all_sync_desktop_mobile_and_bulk_submit(self):
        # Desktop (1280x800): Select All -> uncheck 1 -> Select All false + indeterminate -> recheck -> true
        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        self.browser.goto(f"{self.base}/discovery/queue")
        self.browser.wait_for("document.getElementById('select-all-desktop') !== null", desc="desktop queue ready")
        s1 = self.browser.eval("""(() => {
            const sa = document.getElementById('select-all-desktop');
            sa.click();
            const desks = Array.from(document.querySelectorAll('.view-desktop input[name="candidate_ids"]'));
            const afterAll = {sa: sa.checked, ind: sa.indeterminate, count: document.getElementById('bulk-selected-count').textContent};
            desks[0].click();
            const afterUncheck = {sa: sa.checked, ind: sa.indeterminate, d0: desks[0].checked, d1: desks[1].checked, count: document.getElementById('bulk-selected-count').textContent};
            desks[0].click();
            const afterRecheck = {sa: sa.checked, ind: sa.indeterminate, count: document.getElementById('bulk-selected-count').textContent};
            desks[0].click(); // leave row 0 unchecked for resize test
            return {len: desks.length, afterAll, afterUncheck, afterRecheck};
        })()""")
        self.assertEqual(s1["afterAll"], {"sa": True, "ind": False, "count": f"{s1['len']} selected"})
        self.assertEqual(s1["afterUncheck"]["sa"], False)
        self.assertEqual(s1["afterUncheck"]["ind"], True)
        self.assertEqual(s1["afterUncheck"]["d0"], False)
        self.assertEqual(s1["afterUncheck"]["count"], f"{s1['len'] - 1} selected")
        self.assertEqual(s1["afterRecheck"], {"sa": True, "ind": False, "count": f"{s1['len']} selected"})

        # Resize to mobile (375x812): unchecked row 0 stays unchecked, count matches, mobile Select All toggle works
        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 375, "height": 812, "deviceScaleFactor": 1, "mobile": True})
        time.sleep(0.25)
        self.browser.eval("window.dispatchEvent(new Event('resize'))")
        s2 = self.browser.eval("""(() => {
            const saM = document.getElementById('select-all-mobile');
            const mobs = Array.from(document.querySelectorAll('.view-mobile input[name="candidate_ids"]'));
            const onEnter = {saM: saM.checked, indM: saM.indeterminate, m0: mobs[0].checked, m1: mobs[1].checked, count: document.getElementById('bulk-selected-count').textContent};
            mobs[0].click();
            const afterRecheck = {saM: saM.checked, indM: saM.indeterminate, count: document.getElementById('bulk-selected-count').textContent};
            mobs[0].click();
            const afterUncheck = {saM: saM.checked, indM: saM.indeterminate, count: document.getElementById('bulk-selected-count').textContent};
            return {len: mobs.length, onEnter, afterRecheck, afterUncheck};
        })()""")
        self.assertEqual(s2["onEnter"]["saM"], False)
        self.assertEqual(s2["onEnter"]["indM"], True)
        self.assertEqual(s2["onEnter"]["m0"], False)
        self.assertEqual(s2["onEnter"]["count"], f"{s2['len'] - 1} selected")
        self.assertEqual(s2["afterRecheck"], {"saM": True, "indM": False, "count": f"{s2['len']} selected"})
        self.assertEqual(s2["afterUncheck"]["saM"], False)
        self.assertEqual(s2["afterUncheck"]["indM"], True)

        # Submit bulk defer on mobile; confirm ONLY ticked rows (not row 0) changed in SQLite
        first_val = int(self.browser.eval("document.querySelector('.view-mobile input[name=\"candidate_ids\"]').value"))
        self.browser.click('form[action="/discovery/queue/bulk"] button[value="defer"]')
        self.browser.wait_for("location.pathname === '/discovery/queue' && location.search.includes('ran=')", desc="bulk defer redirect")
        rows = _rows(self.db, "SELECT id, review_status FROM discovery_candidates")
        by_id = {r["id"]: r["review_status"] for r in rows}
        self.assertEqual(by_id[first_val], "pending")
        for cid, st in by_id.items():
            if cid != first_val:
                self.assertEqual(st, "deferred")

    def test_pageshow_sync_breakpoint_and_positions_select_visible(self):
        # Verify pageshow (bfcache restore) re-syncs badge & Select All state
        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        self.browser.goto(f"{self.base}/discovery/queue")
        self.browser.wait_for("document.getElementById('select-all-desktop') !== null", desc="queue ready")
        ps = self.browser.eval("""(() => {
            const desks = Array.from(document.querySelectorAll('.view-desktop input[name="candidate_ids"]'));
            desks.forEach((el, idx) => { el.checked = idx === 0; });
            window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
            const sa = document.getElementById('select-all-desktop');
            return {count: document.getElementById('bulk-selected-count').textContent, saChecked: sa.checked, saInd: sa.indeterminate};
        })()""")
        self.assertEqual(ps, {"count": "1 selected", "saChecked": False, "saInd": True})

        # Verify exact 767px vs 768px breakpoint handoff in both directions.
        # Wait for both viewport width and listener-synced disabled flags (Chromium
        # updates window.innerWidth before queued matchMedia/resize handlers run).
        for width, exp_mob_dis, exp_desk_dis in (
            (767, False, True),
            (768, True, False),
            (767, False, True),
            (768, True, False),
        ):
            self.browser.cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )
            self.browser.wait_for(
                f"window.innerWidth === {width}"
                f" && document.querySelector('.view-mobile input[name=\"candidate_ids\"]').disabled === {str(exp_mob_dis).lower()}"
                f" && document.querySelector('.view-desktop input[name=\"candidate_ids\"]').disabled === {str(exp_desk_dis).lower()}",
                desc=f"viewport {width} breakpoint sync (mobDis={exp_mob_dis}, deskDis={exp_desk_dis})",
            )
            state = self.browser.eval("""(() => ({
                mobDis: document.querySelector('.view-mobile input[name="candidate_ids"]').disabled,
                deskDis: document.querySelector('.view-desktop input[name="candidate_ids"]').disabled
            }))()""")
            self.assertEqual(state, {"mobDis": exp_mob_dis, "deskDis": exp_desk_dis})

        # Insert one position and verify Contact column parity (768px) and Applied <select> fit (1280px)
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(
                "INSERT INTO positions (id, title, institution, location_country, status, application_status) "
                "VALUES ('POS-CHEV-1', 'PhD ML Systems', 'Example University', 'Germany', 'new', 'applied')"
            )
            conn.commit()
        finally:
            conn.close()
        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 768, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        self.browser.goto(f"{self.base}/positions")
        self.browser.wait_for("document.querySelector('select[name=\"application_status\"]') !== null", desc="positions 768 ready")
        col_parity = self.browser.eval("""(() => {
            const vis = el => getComputedStyle(el).display !== 'none';
            const th = Array.from(document.querySelectorAll('table thead th')).filter(vis).length;
            const td = Array.from(document.querySelectorAll('table tbody tr td')).filter(vis).length;
            return {th, td};
        })()""")
        self.assertEqual(col_parity["th"], col_parity["td"], col_parity)

        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        self.browser.wait_for("window.innerWidth === 1280", desc="viewport 1280")
        fit = self.browser.eval("""(() => {
            const box = document.querySelector('div[role="region"][aria-label="Scrollable table"]');
            const sel = box.querySelector('select[name="application_status"]');
            const br = box.getBoundingClientRect();
            const sr = sel.getBoundingClientRect();
            return {scrollOverflow: box.scrollWidth > box.clientWidth + 1, selRight: sr.right, boxRight: br.right, fits: sr.right <= br.right + 1};
        })()""")
        self.assertTrue(fit["fits"], fit)
        self.assertFalse(fit["scrollOverflow"], fit)


if __name__ == "__main__":
    unittest.main()


class ShellBrowserTests(unittest.TestCase):
    browser_path: str | None = None

    @classmethod
    def setUpClass(cls):
        cls.browser_path = _find_browser()
        if not cls.browser_path:
            raise unittest.SkipTest("No Chromium/Chrome browser found; set ACADEMIQ_BROWSER_PATH.")

    def setUp(self):
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db = Path(td.name) / "shell.sqlite"
        from academiq import migrations, schema
        from academiq.discovery import service
        conn = sqlite3.connect(str(self.db))
        schema.create_all(conn)
        migrations.run_migrations(conn)
        conn.commit()
        conn.close()
        service.ensure_ready(self.db)

        old_db = os.environ.get("ACADEMIQ_DB_PATH")
        os.environ["ACADEMIQ_DB_PATH"] = str(self.db)

        def restore_env():
            if old_db is None:
                os.environ.pop("ACADEMIQ_DB_PATH", None)
            else:
                os.environ["ACADEMIQ_DB_PATH"] = old_db

        self.addCleanup(restore_env)
        self.port = _free_port()
        server = uvicorn.Server(uvicorn.Config(appmod.app, host="127.0.0.1", port=self.port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop_server():
            server.should_exit = True
            thread.join(timeout=5)

        self.addCleanup(stop_server)
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError("Dashboard server did not start")
        self.base = f"http://127.0.0.1:{self.port}"
        self.browser = _Browser(self.browser_path or "")
        self.addCleanup(self.browser.close)

    def _viewport(self, width, height):
        self.browser.cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 768,
        })

    def _clear_viewport(self):
        with contextlib.suppress(Exception):
            self.browser.cdp.call("Emulation.clearDeviceMetricsOverride")

    def _no_horizontal_overflow(self):
        return bool(self.browser.eval(
            "document.documentElement.scrollWidth <= window.innerWidth + 1 && "
            "document.body.scrollWidth <= window.innerWidth + 1"
        ))

    def test_shell_no_horizontal_overflow_phone_and_desktop(self):
        for width, height in ((390, 844), (1280, 900)):
            self._viewport(width, height)
            self.browser.goto(f"{self.base}/")
            self.assertTrue(self._no_horizontal_overflow(), f"horizontal overflow at {width}px")

    def test_shell_brand_name_absent_on_phone(self):
        self._viewport(390, 844)
        self.browser.goto(f"{self.base}/")
        self.assertEqual(self.browser.eval("document.querySelectorAll('.pd-topbar .pd-brand-name').length"), 0)

    def test_shell_brand_name_present_on_desktop(self):
        self._viewport(1280, 900)
        self.browser.goto(f"{self.base}/")
        self.assertGreater(self.browser.eval("document.querySelectorAll('.pd-sidebar .pd-brand-name').length"), 0)

    def test_shell_navigation_phone(self):
        self._viewport(390, 844)
        self.browser.goto(f"{self.base}/")
        self.browser.click('button[aria-label="Open navigation menu"]')
        self.browser.wait_for("document.querySelector('#mobile-nav') && getComputedStyle(document.querySelector('#mobile-nav')).display !== 'none'", desc="mobile nav open")
        # Clicking a navigation link changes the page.
        self.browser.click('#mobile-nav a[href="/professors"]')
        self.browser.wait_for("location.pathname.startsWith('/professors')", desc="professors page after mobile nav")

    def test_shell_navigation_desktop(self):
        self._viewport(1280, 900)
        self.browser.goto(f"{self.base}/")
        self.browser.click('a.pd-nav-link[href="/professors"]')
        self.browser.wait_for("location.pathname.startsWith('/professors')", desc="professors page after desktop nav")

    def test_shell_light_and_dark_theme(self):
        self._viewport(1280, 900)
        self.browser.goto(f"{self.base}/")
        initial_dark = bool(self.browser.eval("document.documentElement.classList.contains('dark')"))
        self.browser.click('button[aria-label="Toggle light or dark theme"]')
        self.browser.wait_for(
            "document.documentElement.classList.contains('dark') !== " + json.dumps(initial_dark),
            desc="theme toggled",
        )
        self.assertEqual(self.browser.eval("localStorage.getItem('darkMode') === 'dark' || localStorage.getItem('darkMode') === 'light'"), True)
        # Toggle back to the original state.
        self.browser.click('button[aria-label="Toggle light or dark theme"]')
        self.browser.wait_for(
            "document.documentElement.classList.contains('dark') === " + json.dumps(initial_dark),
            desc="theme restored",
        )

    def test_shell_keyboard_focus(self):
        self._viewport(1280, 900)
        self.browser.goto(f"{self.base}/")
        self.browser.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Tab", "code": "Tab"})
        self.browser.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Tab", "code": "Tab"})
        focused = self.browser.eval("document.activeElement && document.activeElement.tagName")
        self.assertIsNotNone(focused)
        has_outline = self.browser.eval(
            "(() => { const el = document.activeElement; if (!el) return false; "
            "const s = getComputedStyle(el); return s.outlineStyle !== 'none' || s.boxShadow !== 'none'; })()"
        )
        self.assertTrue(has_outline, "focused element has no visible focus indicator")
