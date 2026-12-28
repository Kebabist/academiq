"""Small polite HTTP client for discovery connectors (standard library only)."""
from __future__ import annotations

import contextlib
import email.utils
import http.client
import ipaddress
import json
import math
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

USER_AGENT = "AcademiqDiscovery/0.2 (local academic research tool; respectful low-rate collector)"
DEFAULT_TIMEOUT = 20.0
_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}


def _is_numeric_label(label: str) -> bool:
    label = label.strip().lower()
    if not label:
        return False
    if label.startswith("0x"):
        return len(label) > 2 and all(ch in "0123456789abcdef" for ch in label[2:])
    return label.isdigit()


def _has_noncanonical_numeric_host(host: str) -> bool:
    """True for alternate numeric IP forms like 2130706433, 127.1, 0x7f000001 or octal."""
    labels = [part for part in host.split(".") if part]
    if not labels or not all(_is_numeric_label(part) for part in labels):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified or not ip.is_global)


def _resolved_ips(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError):
        return []
    out: list[str] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if addr not in out:
            out.append(addr)
    return out


def _validate_resolved_ips(host: str, port: int, url: str) -> None:
    for addr in _resolved_ips(host, port):
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise HttpError(0, url, "host resolved to an invalid address") from exc
        if _ip_is_blocked(ip):
            raise HttpError(0, url, "local/private hosts are not allowed")


def validate_fetch_url(url: str) -> None:
    """Allow only http(s) URLs to public hosts; block credentials, localhost, private IPs and DNS to private IPs."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise HttpError(0, url, "invalid URL") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise HttpError(0, url, "unsupported URL scheme or missing host")
    if parsed.username or parsed.password:
        raise HttpError(0, url, "credentials in URL are not allowed")
    host = parsed.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS or _has_noncanonical_numeric_host(host):
        raise HttpError(0, url, "local/private hosts are not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _ip_is_blocked(ip):
            raise HttpError(0, url, "local/private hosts are not allowed")
        return
    try:
        port = parsed.port
    except ValueError as exc:
        raise HttpError(0, url, "invalid port") from exc
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80
    # Resolve hostnames and reject any destination in loopback/private/link-local/reserved space.
    # Unresolvable hosts are left for the connection attempt to fail safely.
    _validate_resolved_ips(host, port, url)


def _pick_public_ip(host: str, port: int) -> str:
    """Resolve again at connect time and return one validated global IP (pins the connection)."""
    for addr in _resolved_ips(host, port):
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not _ip_is_blocked(ip):
            return addr
    raise OSError(f"no public address for host {host}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        ip = _pick_public_ip(self.host, self.port)
        self.sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        ip = _pick_public_ip(self.host, self.port)
        sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinnedHTTPConnection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


_CROSS_ORIGIN_STRIP_HEADERS = {"x-api-key", "authorization", "cookie", "proxy-authorization"}


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_fetch_url(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_p = urllib.parse.urlsplit(req.full_url)
            new_p = urllib.parse.urlsplit(newurl)
            if (old_p.scheme.lower(), (old_p.hostname or "").lower(), old_p.port) != (
                new_p.scheme.lower(), (new_p.hostname or "").lower(), new_p.port
            ):
                for hdict in (new_req.headers, new_req.unredirected_hdrs):
                    for key in [k for k in list(hdict) if k.lower() in _CROSS_ORIGIN_STRIP_HEADERS]:
                        hdict.pop(key, None)
        return new_req


# Private opener for discovery requests only: redirects are validated and every connection
# is pinned to a validated public IP. It is never installed globally, so other code in the
# same process (dashboard, CLI, tests) keeps the default urllib behaviour.
_OPENER = urllib.request.build_opener(
    _SafeRedirectHandler(), _PinnedHTTPHandler(), _PinnedHTTPSHandler())


class HttpError(RuntimeError):
    def __init__(self, status: int, url: str, body: str = ""):
        self.status = status
        self.url = url
        self.body = body[:500]
        super().__init__(f"HTTP {status} for {url}: {self.body[:160]}")


@dataclass
class HttpResponse:
    status: int
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    not_modified: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


def _parse_retry_after(value: str | None) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if not math.isfinite(secs):
            return None
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def _decompress_gzip_bounded(raw: bytes, max_bytes: int, url: str) -> bytes:
    """Decompress gzip payload with a hard output size cap to prevent gzip bombs."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decomp.decompress(raw, max_bytes + 1)
        if len(out) > max_bytes or decomp.unconsumed_tail:
            raise HttpError(413, url, "decompressed response exceeds size limit")
        out += decomp.flush(max_bytes + 1 - len(out))
    except zlib.error as exc:
        raise HttpError(502, url, f"invalid gzip payload: {exc}") from exc
    if len(out) > max_bytes:
        raise HttpError(413, url, "decompressed response exceeds size limit")
    return out


def http_fetch(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = 2,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = 3_000_000,
) -> HttpResponse:
    """GET a URL with retries, backoff, size cap and conditional-request headers."""
    if params:
        sp = urllib.parse.urlsplit(url)
        extra = urllib.parse.urlencode(params)
        merged_q = f"{sp.query}&{extra}" if sp.query else extra
        url = urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, merged_q, sp.fragment))
    validate_fetch_url(url)
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/html, application/xml;q=0.9, */*;q=0.5"}
    if headers:
        req_headers.update(headers)
    if etag:
        req_headers["If-None-Match"] = etag
    if last_modified:
        req_headers["If-Modified-Since"] = last_modified

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise HttpError(413, url, "response exceeds size limit")
                enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
                if enc in ("gzip", "x-gzip"):
                    raw = _decompress_gzip_bounded(raw, max_bytes, url)
                final_url = resp.geturl()
                validate_fetch_url(final_url)
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HttpResponse(resp.status, final_url, hdrs, raw)
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = ""
            with contextlib.suppress(Exception):
                body = exc.read(1000).decode("utf-8", errors="replace")
            if status == 304:
                hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
                return HttpResponse(304, url, hdrs, b"", not_modified=True)
            if status == 429 or 500 <= status < 600:
                last_err = HttpError(status, url, body)
                if attempt < retries:
                    parsed_wait = _parse_retry_after((exc.headers or {}).get("Retry-After"))
                    if parsed_wait is not None:
                        delay = min(5.0, max(0.5, parsed_wait))
                    else:
                        delay = min(5.0, 0.5 * (attempt + 1))
                    time.sleep(delay)
                    continue
            raise HttpError(status, url, body) from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead, http.client.RemoteDisconnected) as exc:
            if isinstance(exc, ssl.SSLCertVerificationError) or (
                isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), ssl.SSLCertVerificationError)
            ):
                raise HttpError(0, url, str(exc)) from exc
            last_err = exc
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
                continue
            raise HttpError(0, url, str(exc)) from exc
    raise HttpError(0, url, str(last_err))
