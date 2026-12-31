"""EURAXESS jobs connector with track-aware public facets and honest filtering.

EURAXESS notes (verified 2026-12-26):
  * Some scripted clients receive HTTP 403; this connector reports failures without bypassing access controls.
  * `GET /jobs/search?keywords=...` ignores the keywords parameter on the live site, and `positions:master_positions`
    also fell back to unfiltered listings. `f[0]=positions:php_positions` (EURAXESS's literal facet value) and
    `f[0]=job_research_profile:447` (R1 First Stage Researcher) DO return PhD-filtered listings.
  * We therefore apply honest client-side degree-track and topic filtering and record rejected items for reconciliation.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from ..countries import canonical_country, known_country_names
from ..normalize import extract_degree_levels, extract_internship_details, norm_text, normalize_tracks
from .base import BaseConnector, ConnectorContext, ConnectorError

_INTERNSHIP_TITLE_RE = re.compile(
    r"\b(internships?|trainee(?:ship)?|summer\s+(?:student|research)|student\s+placement)\b|\bintern\b",
    re.I,
)
_INTERN_FALSE_POS_RE = re.compile(r"\b(internal|international)\b", re.I)


def _is_internship_title(title: str) -> bool:
    cleaned = _INTERN_FALSE_POS_RE.sub(" ", str(title or ""))
    return bool(_INTERNSHIP_TITLE_RE.search(cleaned))


def _detect_country(text: str) -> str:
    low = norm_text(text).lower()
    for name in sorted(known_country_names(), key=len, reverse=True):
        if len(name) >= 4 and re.search(rf"\b{re.escape(name.lower())}\b", low):
            return canonical_country(name)
    return ""


class _JobsParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.in_a = False
        self.href = ""
        self.buf: list[str] = []
        self._article_depth = 0
        self._article_buf: list[str] = []
        self._article_links: list[tuple[str, str]] = []
        self.items: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag == "article":
            if self._article_depth == 0:
                self._article_buf = []
                self._article_links = []
            self._article_depth += 1
        elif self._article_depth > 0 and tag in ("p", "div", "li", "br", "h1", "h2", "h3", "h4", "span", "td", "a"):
            self._article_buf.append(" ")
        if tag == "a":
            self.in_a = True
            self.href = attr_map.get("href", "")
            self.buf = []

    def handle_data(self, data):
        if self.in_a:
            self.buf.append(data)
        if self._article_depth > 0:
            self._article_buf.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a" and self.in_a:
            text = " ".join("".join(self.buf).split())
            href = urljoin(self.base_url, self.href)
            if text and len(text) > 12 and ("/jobs/" in href or "/job/" in href):
                if self._article_depth > 0:
                    self._article_links.append((text, href))
                else:
                    self.items.append((text, href, text))
            self.in_a = False
            self.buf = []
            self.href = ""
        if tag == "article" and self._article_depth > 0:
            self._article_depth -= 1
            if self._article_depth == 0:
                context = " ".join("".join(self._article_buf).split())[:800]
                for text, href in self._article_links:
                    self.items.append((text, href, context or text))
                self._article_buf = []
                self._article_links = []


def _matches_topics(text: str, terms: list[str]) -> bool:
    if not terms:
        return True
    low = norm_text(text).lower()
    for term in terms:
        t = norm_text(term).lower().strip()
        if not t:
            continue
        if t in low:
            return True
    return False


class EuraxessJobsConnector(BaseConnector):
    name = "euraxess_jobs"
    source_label = "EURAXESS jobs"

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "machine learning").strip()
        tracks = normalize_tracks(ctx.tracks)
        terms = [str(t).strip() for t in ctx.topics if str(t).strip()] if ctx.topics else ([query] if query else [])
        # Determine public facet parameter for the requested degree track(s).
        facet: str | None = None
        if tracks == ("phd",):
            facet = "positions:php_positions"  # EURAXESS's literal facet key on /jobs/search
        elif tracks == ("masters",):
            facet = "positions:master_positions"
        limit = max(1, int(ctx.limit))
        url = "https://euraxess.ec.europa.eu/jobs/search"
        out: list[dict] = []
        seen: set[str] = set()
        self.pages = 0
        max_pages = 10
        while len(out) < limit and self.pages < max_pages:
            page = self.pages
            params: dict = {}
            if facet:
                # Verified 2026-12-26: EURAXESS ignores GET `keywords=` and sending it alongside
                # facets or `page=1` causes fallback to unfiltered page 0 listings.
                params["f[0]"] = facet
            if page:
                params["page"] = page
            try:
                resp = self._http(
                    ctx,
                    url,
                    params=params,
                    headers={
                        "Accept": "text/html",
                        "User-Agent": "Mozilla/5.0 (compatible; AcademiqDiscovery/0.2)",
                    },
                )
                text = resp.text
            except Exception as exc:
                if self.pages == 0:
                    raise ConnectorError(
                        f"EURAXESS request failed (site may block automated access): {exc}"
                    ) from exc
                self.errors.append(f"EURAXESS page {page + 1}: {exc}")
                break
            parser = _JobsParser(url)
            try:
                parser.feed(text)
            except Exception as exc:
                if self.pages == 0:
                    raise ConnectorError(f"EURAXESS parse failed: {exc}") from exc
                self.errors.append(f"EURAXESS page {page + 1} parse failed: {exc}")
                break
            self.pages += 1
            new_links = 0
            for title, href, context_text in parser.items:
                if href in seen:
                    continue
                seen.add(href)
                self.items_seen += 1
                # Keep only individual EURAXESS job pages (e.g. /jobs/489696), count others as rejected.
                parsed_href = urlparse(href)
                scheme_ok = parsed_href.scheme.lower() in ("http", "https") and not parsed_href.username and not parsed_href.password
                host_ok = (parsed_href.hostname or "").lower() in ("euraxess.ec.europa.eu", "www.euraxess.ec.europa.eu")
                if not scheme_ok or not host_ok or not re.match(r"^/jobs/\d+/?$", parsed_href.path):
                    self.reject({"url": href}, "not an individual job page on euraxess.ec.europa.eu")
                    continue
                new_links += 1
                if not title:
                    self.reject({"url": href}, "missing job title")
                    continue
                if context_text and title.lower() not in context_text.lower():
                    combined_text = f"{title} — {context_text}"
                else:
                    combined_text = context_text if context_text and len(context_text) > len(title) else title
                deg = extract_degree_levels(combined_text)
                detected_track = deg["track"]
                if detected_track == "unknown" and facet == "positions:php_positions":
                    detected_track = "phd"
                # Enforce degree-track filter when user asked for a single track (MSc or PhD).
                if len(tracks) == 1:
                    want = tracks[0]
                    if detected_track not in (want, "both"):
                        self.reject({"url": href, "title": title}, f"outside requested track '{want}' (detected: {detected_track})")
                        continue
                # Enforce honest client-side topic matching (EURAXESS ignores GET keywords=).
                if terms and not _matches_topics(combined_text, terms):
                    self.reject({"url": href, "title": title}, "outside query/topic filter")
                    continue
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                is_intern = _is_internship_title(title)
                entity_type = "internship" if is_intern else "research_position"
                detected_country = _detect_country(combined_text)
                payload = {
                    "source_api": "euraxess",
                    "url": href,
                    "euraxess_facet": facet or "none",
                    "degree_signals": deg,
                    "official_source": True,
                }
                if is_intern:
                    payload["internship_details"] = extract_internship_details(combined_text)
                out.append(self.candidate(
                    entity_type=entity_type,
                    external_id=href.rstrip("/").split("/")[-1],
                    name=title,
                    organization="EURAXESS listing",
                    country=detected_country,
                    url=href,
                    summary=combined_text[:1500],
                    degree_track=detected_track,
                    payload=payload,
                    evidence=[{"url": href, "excerpt": combined_text[:800], "access_date": ctx.access_date}],
                    confidence=0.6,
                ))
            if new_links == 0:
                break
        self._finish_accounting(len(out))
        return out
