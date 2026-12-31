"""Official website connector for explicitly configured URLs.

No recursive crawling: only URLs in the source config are fetched. Findings are candidate leads, not verified claims.
"""
from __future__ import annotations

import hashlib
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from ..http import check_robots_allowed, host_matches_allowlist, normalize_host_allowlist
from ..normalize import (
    extract_degree_levels,
    extract_internship_details,
    extract_required_documents,
    norm_text,
    normalize_tracks,
    safe_href,
)
from .base import BaseConnector, ConnectorContext, ConnectorError


class _PageParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []
        self.blocks: list[str] = []
        self._stack: list[tuple[str, str, list[str]]] = []
        self._skip = 0
        self.page_title = ""
        self._in_title = False
        self._title_buf: list[str] = []
        self.h1 = ""
        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._main_depth = 0
        self.main_blocks: list[str] = []
        self._in_main_block: list[str] = []
        self._main_block_tag = ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
            return
        if tag in ("main", "article"):
            self._main_depth += 1
        if tag == "title":
            self._in_title = True
            self._title_buf = []
            return
        if tag == "h1":
            self._in_h1 = True
            self._h1_buf = []
        if tag == "a":
            self._stack.append(("a", dict(attrs).get("href", ""), []))
        elif tag in ("h1", "h2", "h3", "h4", "p", "li"):
            self._stack.append((tag, "", []))
            if self._main_depth > 0 and not self._main_block_tag:
                self._main_block_tag = tag
                self._in_main_block = []

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self._title_buf.append(data)
        if self._in_h1:
            self._h1_buf.append(data)
        if self._main_block_tag:
            self._in_main_block.append(data)
        for tag, href, buf in self._stack:
            buf.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            self._skip = max(0, self._skip - 1)
            return
        if tag == "title" and self._in_title:
            self._in_title = False
            self.page_title = " ".join("".join(self._title_buf).split())
            return
        if tag == "h1" and self._in_h1:
            self._in_h1 = False
            if not self.h1:
                self.h1 = " ".join("".join(self._h1_buf).split())
        if self._main_block_tag == tag:
            txt = " ".join("".join(self._in_main_block).split())
            if len(txt) >= 20:
                self.main_blocks.append(txt)
            self._main_block_tag = ""
            self._in_main_block = []
        if tag in ("main", "article") and self._main_depth > 0:
            self._main_depth -= 1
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
        configured_urls = list(self.config.get("urls") or [])
        urls = list(configured_urls)
        if ctx.query and ctx.query.startswith(("http://", "https://")):
            urls = [ctx.query]
        if not urls:
            raise ConnectorError("official_page source has no configured URLs")
        entity_types = self.config.get("entity_types") or ["programme", "scholarship", "internship"]
        raw_allow = self.config.get("allowed_hosts")
        allowed_hosts = normalize_host_allowlist(raw_allow) if raw_allow else ()
        if not allowed_hosts:
            allowed_hosts = normalize_host_allowlist(
                [urlparse(u).hostname for u in configured_urls if urlparse(u).hostname]
            )
        if not allowed_hosts:
            raise ConnectorError("official_page source requires configured allowed_hosts or urls")
        respect_robots = bool(self.config.get("respect_robots", True))
        raw_kw = self.config.get("keywords") or []
        keywords = [str(k).strip() for k in (raw_kw if isinstance(raw_kw, list) else str(raw_kw).split(",")) if str(k).strip()]
        country_hint = str(self.config.get("country_hint") or "").strip()
        tracks = normalize_tracks(ctx.tracks)
        limit = max(1, int(ctx.limit))
        out: list[dict] = []
        errors: list[str] = []
        successful_urls = 0
        for url in urls:
            if not _valid_configured_url(url) or not safe_href(url, allow_relative=False):
                errors.append(f"{url}: unsupported URL scheme (only http/https allowed)")
                continue
            parsed_url = urlparse(url)
            if allowed_hosts and not host_matches_allowlist(parsed_url.hostname or "", allowed_hosts):
                errors.append(f"{url}: host '{parsed_url.hostname}' is outside allowed_hosts")
                continue
            if respect_robots:
                ok_robots, robots_note = check_robots_allowed(
                    url,
                    http_get=ctx.http_get,
                    allowed_hosts=allowed_hosts,
                )
                if not ok_robots:
                    errors.append(f"{url}: {robots_note}")
                    continue
            etag = (ctx.extra.get("etags") or {}).get(url)
            lastmod = (ctx.extra.get("last_modified") or {}).get(url)
            try:
                kwargs: dict = {
                    "headers": {"Accept": "text/html,application/xhtml+xml"},
                    "etag": etag,
                    "last_modified": lastmod,
                }
                if ctx.http_get is None:
                    kwargs["allowed_hosts"] = allowed_hosts
                resp = self._http(ctx, url, **kwargs)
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
            try:
                parser.feed(text)
                parser.close()
            except Exception as exc:
                errors.append(f"{url}: HTML parse error: {exc}")
                continue
            host = urlparse(url).netloc
            extract_mode = str(self.config.get("extract_mode") or "links").strip().lower()
            apply_links = [
                (t, h) for t, h in parser.links
                if safe_href(h, allow_relative=False)
                and re.search(r"\b(apply\s+now|apply\s+online|apply\s+here|online\s+application|application\s+form|application\s+portal|submit\s+(?:your\s+)?application)\b", t, re.I)
                and not re.search(r"tech-portal", h, re.I)
            ]
            if extract_mode == "page":
                page_heading = (str(self.config.get("title_hint") or "").strip() or parser.h1 or parser.page_title or host).strip()[:400]
                blocks = parser.main_blocks if parser.main_blocks else parser.blocks
                summary = " ".join(blocks)[:3000] if blocks else page_heading
                combined_text = f"{page_heading}. {summary}"
                matched_et = None
                for et in entity_types:
                    pat = KEYWORDS.get(et)
                    if pat and pat.search(combined_text):
                        matched_et = "programme" if et in ("programme_masters", "programme_phd") else et
                        break
                if matched_et is None:
                    self.items_seen += 1
                    self.reject({"url": url, "title": page_heading}, "page text does not match configured opportunity categories")
                    continue
                self.items_seen += 1
                if keywords and not any(norm_text(k).lower() in norm_text(combined_text).lower() for k in keywords if norm_text(k)):
                    self.reject({"url": url, "title": page_heading}, "outside source keyword filter")
                    continue
                if matched_et == "programme":
                    degree_track, deg_signals = _detect_programme_track(page_heading, summary)
                else:
                    deg_signals = extract_degree_levels(combined_text)
                    degree_track = deg_signals["track"]
                if len(tracks) == 1 and degree_track not in (tracks[0], "both", "unknown"):
                    self.reject({"url": url, "title": page_heading}, f"outside requested track '{tracks[0]}' (detected: {degree_track})")
                    continue
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                app_url = next((h for _t, h in apply_links if h != url), "")
                req_docs = extract_required_documents(combined_text)
                intern_meta = extract_internship_details(combined_text) if matched_et == "internship" else {}
                payload_pg: dict = {
                    "configured_page": url,
                    "extract_mode": "page",
                    "source_api": "official_page",
                    "same_host": True,
                    "degree_level": degree_track,
                    "degree_signals": deg_signals,
                    "official_source": True,
                }
                if app_url:
                    payload_pg["application_url"] = app_url
                if req_docs:
                    payload_pg["required_documents"] = req_docs
                if intern_meta:
                    payload_pg["internship_details"] = intern_meta
                out.append(self.candidate(
                    entity_type=matched_et,
                    external_id=hashlib.sha1(f"{matched_et}-page-{url}".encode("utf-8")).hexdigest()[:20],
                    name=page_heading,
                    url=url,
                    organization=self.config.get("organization") or host,
                    country=country_hint,
                    summary=summary,
                    degree_track=degree_track,
                    payload=payload_pg,
                    evidence=[{"url": url, "excerpt": summary[:800], "access_date": ctx.access_date}],
                    confidence=0.65,
                ))
                continue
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
                combined_text = f"{title}. {summary}"
                if keywords and not any(norm_text(k).lower() in norm_text(combined_text).lower() for k in keywords if norm_text(k)):
                    self.reject({"url": href, "title": title}, "outside source keyword filter")
                    continue
                if et == "programme":
                    degree_track, deg_signals = _detect_programme_track(title, summary)
                else:
                    deg_signals = extract_degree_levels(combined_text)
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
                app_url = ""
                for al_text, al_href in apply_links:
                    if al_href != href and urlparse(al_href).hostname and (
                        not allowed_hosts or host_matches_allowlist(urlparse(al_href).hostname or "", allowed_hosts)
                    ):
                        al_words = {w for w in re.findall(r"[a-z]{4,}", al_text.lower())}
                        if len(title_words & al_words) >= 1:
                            app_url = al_href
                            break
                req_docs = extract_required_documents(combined_text)
                intern_meta = extract_internship_details(combined_text) if et == "internship" else {}
                ext_seed = f"{et}-{href}"
                payload: dict = {
                    "configured_page": url,
                    "link_text": title,
                    "source_api": "official_page",
                    "same_host": urlparse(href).netloc == host,
                    "degree_level": degree_track,
                    "degree_signals": deg_signals,
                    "official_source": True,
                }
                if app_url:
                    payload["application_url"] = app_url
                if req_docs:
                    payload["required_documents"] = req_docs
                if intern_meta:
                    payload["internship_details"] = intern_meta
                out.append(self.candidate(
                    entity_type=et,
                    external_id=hashlib.sha1(ext_seed.encode("utf-8")).hexdigest()[:20],
                    name=title[:400],
                    url=href,
                    organization=self.config.get("organization") or host,
                    country=country_hint,
                    summary=summary,
                    degree_track=degree_track,
                    payload=payload,
                    evidence=[{"url": href, "excerpt": (summary or title)[:800],
                               "access_date": ctx.access_date}],
                    confidence=0.55,
                ))
        if successful_urls == 0 and errors:
            raise ConnectorError("; ".join(errors)[:800])
        self.errors = errors
        self._finish_accounting(len(out))
        return out
