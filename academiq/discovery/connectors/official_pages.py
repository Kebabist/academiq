"""Official website connector for explicitly configured URLs.

No recursive crawling: only URLs in the source config are fetched. Findings are candidate leads, not verified claims.
"""
from __future__ import annotations

import hashlib
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from ..normalize import extract_degree_levels, normalize_tracks
from .base import BaseConnector, ConnectorContext, ConnectorError


class _PageParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []
        self.blocks: list[str] = []
        self._stack: list[tuple[str, str, list[str]]] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip += 1
            return
        if tag == "a":
            self._stack.append(("a", dict(attrs).get("href", ""), []))
        elif tag in ("h1", "h2", "h3", "h4", "p", "li"):
            self._stack.append((tag, "", []))

    def handle_data(self, data):
        if self._skip:
            return
        for tag, href, buf in self._stack:
            buf.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip = max(0, self._skip - 1)
            return
        if not self._stack:
            return
        if self._stack[-1][0] == tag:
            t, href, buf = self._stack.pop()
            text = " ".join("".join(buf).split())
            if not text:
                return
            if t == "a":
                self.links.append((text, urljoin(self.base_url, href)))
            elif len(text) >= 25:
                self.blocks.append(text)


PROGRAMME_MASTERS_RE = re.compile(
    r"\b(master'?s?|m\.?sc\.?|m\.?eng\.?|postgraduate taught|taught master'?s?|mphil|m\.phil)\b",
    re.I,
)
PROGRAMME_PHD_RE = re.compile(
    r"\b(ph\.?d\.?|doctoral(?:\s+(?:school|program(?:me)?|positions?|fellowship|students?|studies|training))?|doctorate|dphil|d\.phil|graduiertenkolleg)\b",
    re.I,
)

KEYWORDS = {
    "programme_masters": PROGRAMME_MASTERS_RE,
    "programme_phd": PROGRAMME_PHD_RE,
    "programme": re.compile(
        r"\b(master'?s?|m\.?sc\.?|m\.?eng\.?|ph\.?d\.?|doctoral|doctorate|dphil|postgraduate taught|graduate program(?:me)?s?)\b",
        re.I,
    ),
    "scholarship": re.compile(r"\b(scholarship|funding|financial aid|studentship|fellowship)\b", re.I),
    "internship": re.compile(r"\b(internship|intern\b|summer research|placement)\b", re.I),
    "research_position": re.compile(r"\b(research position|vacanc|job opening|research assistant|postdoc|career)\b", re.I),
}
NEGATIVE_TITLE = re.compile(
    r"\b(how to|managing (?:your|a|the)?\s*grant|appointments?|audits?|petitions?|requirements?|"
    r"skip to|find jobs|oldest offers|sort|first stage|privacy|contact us|log ?in|sign ?in|apply now|degree audit)\b",
    re.I,
)


def _valid_configured_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc) and not parsed.username and not parsed.password


def _detect_programme_track(title: str, summary: str) -> tuple[str, dict]:
    is_m = bool(PROGRAMME_MASTERS_RE.search(title))
    is_p = bool(PROGRAMME_PHD_RE.search(title))
    if is_m and is_p:
        return "both", extract_degree_levels(f"{title}. {summary}")
    if is_p:
        return "phd", extract_degree_levels(f"{title}. {summary}")
    if is_m:
        return "masters", extract_degree_levels(f"{title}. {summary}")
    deg = extract_degree_levels(f"{title}. {summary}")
    return deg["track"], deg


class OfficialPageConnector(BaseConnector):
    name = "official_page"
    source_label = "Official website (configured URLs)"

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        urls = list(self.config.get("urls") or [])
        if ctx.query and ctx.query.startswith("http"):
            urls = [ctx.query]
        if not urls:
            raise ConnectorError("official_page source has no configured URLs")
        entity_types = self.config.get("entity_types") or ["programme", "scholarship", "internship"]
        tracks = normalize_tracks(ctx.tracks)
        limit = max(1, int(ctx.limit))
        out: list[dict] = []
        errors: list[str] = []
        successful_urls = 0
        for url in urls:
            if not _valid_configured_url(url):
                errors.append(f"{url}: unsupported URL scheme (only http/https allowed)")
                continue
            etag = (ctx.extra.get("etags") or {}).get(url)
            lastmod = (ctx.extra.get("last_modified") or {}).get(url)
            try:
                resp = self._http(ctx, url, headers={"Accept": "text/html,application/xhtml+xml"},
                                  etag=etag, last_modified=lastmod)
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                continue
            successful_urls += 1
            if getattr(resp, "not_modified", False):
                self.documents.append({"url": url, "status_code": 304, "etag": etag, "last_modified": lastmod,
                                       "content_hash": None, "changed": 0, "content_type": "text/html", "excerpt": ""})
                continue
            text = resp.text
            hdrs = getattr(resp, "headers", {}) or {}
            content_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
            self.documents.append({
                "url": url, "status_code": getattr(resp, "status", 200),
                "etag": hdrs.get("etag"), "last_modified": hdrs.get("last-modified"),
                "content_hash": content_hash, "changed": 1,
                "content_type": hdrs.get("content-type", "text/html"), "excerpt": text[:4000],
            })
            parser = _PageParser(url)
            parser.feed(text)
            host = urlparse(url).netloc
            seen = set()
            items: list[tuple[str, str, str]] = []
            for title, href in parser.links:
                p = urlparse(href)
                if p.scheme not in ("http", "https") or not p.netloc:
                    continue
                if len(title) < 8 or href in seen or NEGATIVE_TITLE.search(title):
                    continue
                if "#" in href or p.path.strip("/") == "":
                    continue
                for et in entity_types:
                    pat = KEYWORDS.get(et)
                    if pat and pat.search(title):
                        seen.add(href)
                        mapped_et = "programme" if et in ("programme_masters", "programme_phd") else et
                        items.append((mapped_et, title, href))
                        break
            for et, title, href in items:
                self.items_seen += 1
                title_words = {w for w in re.findall(r"[a-z]{4,}", title.lower())}
                matched_blocks = []
                for b in parser.blocks:
                    b_words = {w for w in re.findall(r"[a-z]{4,}", b.lower())}
                    if len(title_words & b_words) >= 2:
                        matched_blocks.append(b)
                summary = "; ".join(matched_blocks)[:1500] if matched_blocks else title
                if et == "programme":
                    degree_track, deg_signals = _detect_programme_track(title, summary)
                else:
                    deg_signals = extract_degree_levels(f"{title}. {summary}")
                    degree_track = deg_signals["track"]
                # Skip explicit opposite-track candidates when user selected a single track.
                if len(tracks) == 1:
                    want = tracks[0]
                    if degree_track not in (want, "both", "unknown"):
                        self.reject({"url": href, "title": title}, f"outside requested track '{want}' (detected: {degree_track})")
                        continue
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                ext_seed = f"{et}-{href}"
                out.append(self.candidate(
                    entity_type=et,
                    external_id=hashlib.sha1(ext_seed.encode("utf-8")).hexdigest()[:20],
                    name=title[:400],
                    url=href,
                    organization=host,
                    summary=summary,
                    degree_track=degree_track,
                    payload={
                        "configured_page": url,
                        "link_text": title,
                        "source_api": "official_page",
                        "same_host": urlparse(href).netloc == host,
                        "degree_level": degree_track,
                        "degree_signals": deg_signals,
                    },
                    evidence=[{"url": href, "excerpt": (summary or title)[:800],
                               "access_date": ctx.access_date}],
                    confidence=0.5,
                ))
        if successful_urls == 0 and errors:
            raise ConnectorError("; ".join(errors)[:800])
        self.errors = errors
        self._finish_accounting(len(out))
        return out
