"""DBLP publication digest for the scoring pass.

Fetches an author's recent publications from the DBLP search API and
condenses them into a compact text digest a reviewer (human or AI agent)
can judge quickly:

    DIGEST Jane Doe | hits=42 | span=2011-2026 | recentSTRONG=3 recentMEDIUM=1
    -- RECENT STRONG/MEDIUM --
    2026 [STOC] Fast algorithms for ...
    ...

Robustness (learned the hard way):
  * DBLP author facets are CASE-SENSITIVE — we try verbatim, title-cased,
    and word-swapped name forms.
  * DBLP occasionally serves stale "0 hits" or rate-limited responses —
    we retry across mirrors with backoff.
  * Results are cached per professor for 24h under <data>/sources_cache/.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import httpx

MIRRORS = ["https://api.dblp.org/v1"]
USER_AGENT = "academiq/0.2 (academic outreach; local tool)"

SKIP_TYPES = {"Informal and Other Publications", "Editorship", "Reference Works"}


def default_venue_tiers() -> tuple[set[str], set[str]]:
    """Fallback tiers if the caller has no profile/preset."""
    return (
        {"stoc", "focs", "soda", "icalp", "esa", "socg", "sicomp",
         "jacm", "podc", "disc", "ec"},
        {"itcs", "wine", "sosa", "approx", "random", "latin", "cpm",
         "wg", "stacs", "mfcs", "isaac", "lipics", "spaa"},
    )


_ALLOWED_DBLP_HOSTS = {"dblp.org", "api.dblp.org"}
_MAX_DBLP_BYTES = 5 * 1024 * 1024
_RETRY_SLEEP_BUDGET_S = 20.0


def safe_dblp_get(client: httpx.Client, url: str, *, timeout: float = 30.0,
                  max_bytes: int = _MAX_DBLP_BYTES, max_redirects: int = 3) -> tuple[str, str]:
    """GET a DBLP URL with bounded body size and host-checked redirects.

    Returns (text, error_summary). Empty error_summary means HTTP 200 succeeded.
    """
    from urllib.parse import urljoin, urlsplit

    current = url
    for _ in range(max_redirects + 1):
        sp = urlsplit(current)
        if (sp.scheme.lower() != "https" or sp.username or sp.password
                or sp.port not in (None, 443)
                or (sp.hostname or "").lower() not in _ALLOWED_DBLP_HOSTS):
            return "", f"disallowed DBLP URL: {sp.hostname or current}"
        try:
            with client.stream(
                "GET", current, headers={"User-Agent": USER_AGENT},
                follow_redirects=False, timeout=timeout,
            ) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("location")
                    if not loc:
                        return "", f"HTTP {r.status_code} redirect without Location"
                    current = urljoin(current, loc)
                    continue
                if r.status_code == 429:
                    return "", "HTTP 429 rate limited"
                if r.status_code >= 400:
                    return "", f"HTTP {r.status_code}"
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return "", f"response exceeded {max_bytes} bytes"
                return buf.decode("utf-8", errors="replace"), ""
        except Exception as exc:
            return "", f"{type(exc).__name__}: {exc}"
    return "", "too many redirects"


def _curl_get(client: httpx.Client, url: str, timeout: float = 30.0) -> str:
    text, _ = safe_dblp_get(client, url, timeout=timeout)
    return text


def name_forms(name: str) -> list[str]:
    """Candidate spellings to try against the case-sensitive DBLP facet.

    CSRankings-style names may carry DBLP disambiguators which ARE valid
    author-facet tokens ("Jane Doe [SWS]", "Aaron Roth 0001") — but not
    every form resolves for every author, so we try several.
    """
    base = name.strip()
    no_bracket = re.sub(r"\s*\[[^\]]+\]\s*$", "", base)
    no_number = re.sub(r"\s+\d{4}$", "", base)
    no_both = re.sub(r"\s+\d{4}$", "", no_bracket)

    forms: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        if value and value.lower() not in seen:
            seen.add(value.lower())
            forms.append(value)

    for candidate in (base, no_bracket, no_number, no_both):
        add(candidate)
        add(candidate.title())
        parts = candidate.split()
        if len(parts) >= 2:
            rev = " ".join(reversed(parts))
            add(rev)
            add(rev.title())
    return forms


def query_url(form: str, h: int = 100, host: str = MIRRORS[0]) -> str:
    q = "author:" + form.replace(" ", "_") + ":"
    # dblp moved automated API access to api.dblp.org/v1 on 2026-12-16.
    return f"{host}/search/publ/api?q={quote(q)}&format=xml&h={h}&app=academiq_0.2"


def has_hits(body: str) -> bool:
    return bool(re.search(r"<hit[\s>]", body))


def looks_suspicious_empty(body: str) -> bool:
    """Completions present but zero hits => stale cache window; retry/mirror."""
    return '<hits total="0"' in body and 'completions total="1"' in body


def looks_rate_limited(body: str) -> bool:
    return "Too Many Requests" in body or 'status code="429"' in body or len(body) < 80


def fetch_xml(client: httpx.Client, name: str, *, tries_per_form: int = 4) -> tuple[str | None, str]:
    """Try every name form across mirrors with a capped retry sleep budget. Returns (xml|None, tried_summary)."""
    tried = []
    slept = 0.0
    for form in name_forms(name):
        for attempt in range(tries_per_form):
            host = MIRRORS[min(attempt // 2, len(MIRRORS) - 1)]
            body, err = safe_dblp_get(client, query_url(form, host=host))
            if has_hits(body) and '<hits total="0"' not in body:
                return body, form
            tried.append(form)
            if ("429" in err or looks_suspicious_empty(body) or looks_rate_limited(body)) and slept < _RETRY_SLEEP_BUDGET_S:
                delay = min(2.0 + 2.0 * attempt, _RETRY_SLEEP_BUDGET_S - slept)
                time.sleep(delay)
                slept += delay
                continue
            break
        if slept < _RETRY_SLEEP_BUDGET_S:
            time.sleep(0.5)
            slept += 0.5
    return None, ", ".join(sorted(set(tried)))


def parse_hits(xml_text: str) -> list[dict]:
    """Minimal XML parse without pulling ElementTree namespaces into play."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for hit in root.iter("hit"):
        info = hit.find("info")
        if info is None:
            continue

        def g(tag: str) -> str:
            el = info.find(tag)
            return (el.text or "") if el is not None else ""

        out.append({"title": g("title").rstrip("."),
                    "venue": g("venue"),
                    "year": g("year"),
                    "type": g("type"),
                    "ee": g("ee")})
    out.sort(key=lambda x: x.get("year") or "", reverse=True)
    return out


def build_digest(name: str, hits: list[dict], strong: set[str], moderate: set[str],
                 *, now_y: int | None = None) -> str:
    now_y = now_y or datetime.date.today().year
    strong = {s.lower().strip() for s in strong}
    moderate = {s.lower().strip() for s in moderate}
    strong_recent, med_recent, other, years = [], [], [], []
    for h in hits:
        y = int(h["year"]) if str(h["year"]).isdigit() else None
        if y:
            years.append(y)
        v = (h["venue"] or "").lower().strip()
        line = "%s [%s] %s" % (y, ((h["venue"] or "?"))[:30], h["title"][:90])
        recent = y is not None and y >= now_y - 3
        if v in strong:
            (strong_recent if recent else other).append(line)
        elif v in moderate:
            (med_recent if recent else other).append(line)
        else:
            other.append(line)
    span = "%d-%d" % (min(years), max(years)) if years else "?"
    lines = ["DIGEST %s | hits=%d | span=%s | recentSTRONG=%d recentMEDIUM=%d"
             % (name, len(hits), span, len(strong_recent), len(med_recent)),
             "-- RECENT STRONG/MEDIUM --"]
    lines += (strong_recent + med_recent) if (strong_recent or med_recent) else ["  (none)"]
    lines += ["-- OTHER (max 14) --"] + other[:14]
    return "\n".join(lines)


def fetch_digest(prof_id: str, db_path: Path, *, cache_root: Path | None = None,
                 strong: set[str] | None = None, moderate: set[str] | None = None,
                 max_age_h: float = 24.0, client: httpx.Client | None = None) -> str:
    """Digest for one professor id. Cached 24h under cache_root/<prof_id>/."""
    own_client = client is None
    client = client or httpx.Client(timeout=30, trust_env=False)
    try:
        strong = strong or set()
        moderate = moderate or set()
        if not strong and not moderate:
            strong, moderate = default_venue_tiers()

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("SELECT professor FROM professors WHERE id=?",
                               (prof_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return json.dumps({"error": "not_found", "id": prof_id})
        name = row[0]

        cache_root = cache_root or (Path(db_path).parent / "sources_cache")
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", prof_id).strip("._") or "unknown"
        pdir = cache_root / safe_pid
        pdir.mkdir(parents=True, exist_ok=True)
        metap, xmlp = pdir / "meta.json", pdir / "dblp.xml"

        if metap.exists() and xmlp.exists() and (time.time() - metap.stat().st_mtime) / 3600.0 < max_age_h:
            xml = xmlp.read_text(encoding="utf-8", errors="replace")
            if has_hits(xml) and '<hits total="0"' not in xml:
                return build_digest(name, parse_hits(xml), strong, moderate)

        xml, form = fetch_xml(client, name)
        if xml is None:
            (pdir / "dblp_fail.txt").write_text(
                "no hits for %r\n" % name_forms(name), encoding="utf-8")
            return json.dumps({"error": "dblp_no_hits", "id": prof_id, "name": name})
        xmlp.write_text(xml, encoding="utf-8")
        metap.write_text(json.dumps({
            "prof": name, "form": form,
            "sha256": hashlib.sha256(xml.encode("utf-8")).hexdigest(),
            "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat()},
            indent=1), encoding="utf-8")
        return build_digest(name, parse_hits(xml), strong, moderate)
    finally:
        if own_client:
            client.close()


def fetch_digests(prof_ids: list[str], db_path: Path, **kwargs) -> dict[str, str]:
    """Digests for several ids, politely rate-limited."""
    out: dict[str, str] = {}
    with httpx.Client(timeout=30) as client:
        for pid in prof_ids:
            out[pid] = fetch_digest(pid, db_path, client=client, **kwargs)
            time.sleep(0.6)
    return out
