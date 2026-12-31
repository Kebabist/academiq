"""SSRF-safe, XXE-safe RSS 2.0 / Atom 1.0 / RDF feed connector.

Uses Python's stdlib XML parser only after rejecting DOCTYPE/ENTITY declarations
to prevent entity expansion and external-entity attacks.
"""
from __future__ import annotations

import email.utils
import hashlib
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

from ..http import check_robots_allowed, host_matches_allowlist, normalize_host_allowlist
from ..normalize import (
    extract_degree_levels,
    extract_internship_details,
    norm_text,
    normalize_tracks,
    safe_href,
)
from .base import BaseConnector, ConnectorContext, ConnectorError

_MAX_FEED_BYTES = 2_000_000
_MAX_ITEMS_PER_FEED = 200
_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)

_CATEGORY_PATTERNS: dict[str, re.Pattern[str]] = {
    "scholarship": re.compile(r"\b(scholarships?|bursar(?:y|ies)|studentships?|fellowships?|tuition\s+(?:waiver|grant)|stipends?)\b", re.I),
    "funding": re.compile(r"\b(funding|grants?|financial\s+aid|call\s+for\s+proposals|award|funded\s+position)\b", re.I),
    "internship": re.compile(r"\b(internships?|intern\b|trainee(?:ship)?|summer\s+(?:student|research|fellowship|school)|student\s+placement)\b", re.I),
    "research_position": re.compile(r"\b(research\s+positions?|ph\.?d\.?\s+positions?|doctoral\s+positions?|vacanc(?:y|ies)|research\s+assistant|postdoc)\b", re.I),
    "programme": re.compile(r"\b(master'?s?|m\.?sc\.?|m\.?eng\.?|ph\.?d\.?|doctoral\s+program(?:me)?|graduate\s+program(?:me)?)\b", re.I),
}
_INTERN_EXCLUSION_RE = re.compile(r"\b(internal|international)\b", re.I)
_APPLY_LINK_RE = re.compile(r"\b(apply\s+now|apply\s+online|apply\s+here|online\s+application|application\s+form|application\s+portal|submit\s+(?:your\s+)?application)\b", re.I)


class _HtmlStripper(HTMLParser):
    def __init__(self, base_url: str = ""):
        super().__init__()
        self.base_url = base_url
        self._skip = 0
        self._text: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._cur_href: str | None = None
        self._cur_link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip += 1
            return
        if tag == "a":
            href = dict(attrs).get("href", "")
            self._cur_href = urljoin(self.base_url, href) if href else None
            self._cur_link_text = []

    def handle_data(self, data):
        if self._skip:
            return
        self._text.append(data)
        if self._cur_href is not None:
            self._cur_link_text.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip = max(0, self._skip - 1)
            return
        if tag == "a" and self._cur_href is not None:
            label = " ".join("".join(self._cur_link_text).split())
            self.links.append((label, self._cur_href))
            self._cur_href = None
            self._cur_link_text = []

    def plain_text(self) -> str:
        return " ".join("".join(self._text).split())


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_feed_date(raw: str) -> str | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


def _reject_unsafe_xml(raw_bytes: bytes, text: str) -> None:
    # Strip NUL bytes so UTF-16/obfuscated declarations cannot slip past regex checks.
    probe_bytes = raw_bytes.replace(b"\x00", b"").decode("latin-1", errors="ignore")
    if _UNSAFE_XML_DECL_RE.search(text) or _UNSAFE_XML_DECL_RE.search(probe_bytes):
        raise ConnectorError("Feed XML contains disallowed DOCTYPE or ENTITY declaration")


def parse_feed_xml(body: bytes | str, base_url: str) -> list[dict[str, Any]]:
    """Parse RSS 2.0, RDF/RSS 1.0, or Atom 1.0 entries safely without resolving entities."""
    if isinstance(body, str):
        text = body
        raw_bytes = body.encode("utf-8", errors="replace")
    else:
        raw_bytes = body
        if len(raw_bytes) > _MAX_FEED_BYTES:
            raise ConnectorError("Feed response exceeds maximum size limit")
        text = raw_bytes.decode("utf-8", errors="replace")
    if not text.strip():
        raise ConnectorError("Feed response is empty")
    _reject_unsafe_xml(raw_bytes, text)
    # Strip leading BOM/whitespace for strict XML parsing.
    cleaned = text.lstrip("\ufeff").strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise ConnectorError(f"Malformed feed XML: {exc}") from exc

    root_name = _local(root.tag)
    entries: list[dict[str, Any]] = []
    if root_name == "rss" or root_name == "rdf":
        nodes = [el for el in root.iter() if _local(el.tag) == "item"]
        for el in nodes[:_MAX_ITEMS_PER_FEED]:
            fields: dict[str, Any] = {"categories": [], "links": []}
            for ch in el:
                name = _local(ch.tag)
                val = (ch.text or "").strip()
                if name == "title" and not fields.get("title"):
                    fields["title"] = val
                elif name == "link" and val:
                    fields["links"].append(val)
                elif name == "guid" and val:
                    fields["id"] = val
                elif name == "description" and val and not fields.get("summary"):
                    fields["summary"] = val
                elif name == "encoded" and val:
                    fields["content"] = val
                elif name in ("pubdate", "date") and val and not fields.get("published"):
                    fields["published"] = val
                elif name == "category" and val:
                    fields["categories"].append(val)
            entries.append(fields)
    elif root_name == "feed":
        nodes = [el for el in root if _local(el.tag) == "entry"]
        for el in nodes[:_MAX_ITEMS_PER_FEED]:
            fields = {"categories": [], "links": []}
            for ch in el:
                name = _local(ch.tag)
                val = (ch.text or "").strip()
                if name == "title" and not fields.get("title"):
                    fields["title"] = val
                elif name == "id" and val:
                    fields["id"] = val
                elif name == "link":
                    href = (ch.attrib.get("href") or val).strip()
                    rel = (ch.attrib.get("rel") or "alternate").strip().lower()
                    if href:
                        if rel in ("alternate", ""):
                            fields["links"].insert(0, href)
                        else:
                            fields["links"].append(href)
                elif name == "summary" and val and not fields.get("summary"):
                    fields["summary"] = val
                elif name == "content" and val and not fields.get("content"):
                    fields["content"] = val
                elif name in ("published", "updated") and val and not fields.get("published"):
                    fields["published"] = val
                elif name == "category":
                    term = (ch.attrib.get("term") or val).strip()
                    if term:
                        fields["categories"].append(term)
            entries.append(fields)
    else:
        raise ConnectorError(f"Unsupported feed root element: {root.tag}")

    out: list[dict[str, Any]] = []
    for raw in entries:
        links = [urljoin(base_url, lk) for lk in raw.get("links") or [] if lk]
        primary_url = next((lk for lk in links if safe_href(lk, allow_relative=False)), "")
        raw_desc = raw.get("content") or raw.get("summary") or ""
        stripper = _HtmlStripper(primary_url or base_url)
        stripper.feed(raw_desc)
        desc_text = stripper.plain_text()
        title_strip = _HtmlStripper(primary_url or base_url)
        title_strip.feed(raw.get("title") or "")
        title_text = title_strip.plain_text()
        app_url = ""
        for lbl, lk in stripper.links:
            if _APPLY_LINK_RE.search(lbl) and safe_href(lk, allow_relative=False):
                app_url = lk
                break
        if not app_url and len(links) > 1:
            for lk in links[1:]:
                if lk != primary_url and safe_href(lk, allow_relative=False):
                    app_url = lk
                    break
        out.append({
            "id": str(raw.get("id") or primary_url or title_text).strip(),
            "title": title_text,
            "url": primary_url,
            "application_url": app_url,
            "summary": desc_text,
            "published_at": _parse_feed_date(raw.get("published") or ""),
            "categories": raw.get("categories") or [],
        })
    return out


def _classify_entry(title: str, summary: str, categories: list[str], entity_types: list[str]) -> str | None:
    combined = f"{title} {' '.join(categories)}"
    full = f"{combined} {summary}"
    for et in entity_types:
        if et == "internship":
            if re.search(r"\b(internships?|trainee(?:ship)?|summer\s+(?:student|research|fellowship|school)|student\s+placement)\b", combined, re.I):
                return "internship"
            if re.search(r"\bintern\b", combined, re.I) and not _INTERN_EXCLUSION_RE.search(combined):
                return "internship"
            continue
        pat = _CATEGORY_PATTERNS.get(et)
        if pat and pat.search(combined):
            return et
    # Fallback pass over summary only for single-purpose feeds where titles are terse.
    if len(entity_types) == 1:
        et = entity_types[0]
        pat = _CATEGORY_PATTERNS.get(et)
        if pat and pat.search(full):
            return et
    return None


def _matches_keywords(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    low = norm_text(text).lower()
    return any(norm_text(k).lower() in low for k in keywords if norm_text(k))


class RssFeedConnector(BaseConnector):
    name = "rss_feed"
    source_label = "RSS / Atom feed"

    def fetch(self, ctx: ConnectorContext) -> list[dict[str, Any]]:
        configured_urls = list(self.config.get("urls") or [])
        urls = list(configured_urls)
        if ctx.query and ctx.query.startswith(("http://", "https://")):
            urls = [ctx.query]
        if not urls:
            raise ConnectorError("rss_feed source has no configured URLs")
        entity_types = [str(e).strip() for e in (self.config.get("entity_types") or ["scholarship", "funding", "internship"]) if str(e).strip()]
        raw_allow = self.config.get("allowed_hosts")
        allowed_hosts = normalize_host_allowlist(raw_allow) if raw_allow else ()
        if not allowed_hosts:
            allowed_hosts = normalize_host_allowlist(
                [urlparse(u).hostname for u in configured_urls if urlparse(u).hostname]
            )
        if not allowed_hosts:
            raise ConnectorError("rss_feed source requires configured allowed_hosts or urls")
        respect_robots = bool(self.config.get("respect_robots", True))
        raw_kw = self.config.get("keywords") or []
        keywords = [str(k).strip() for k in (raw_kw if isinstance(raw_kw, list) else str(raw_kw).split(",")) if str(k).strip()]
        country_hint = str(self.config.get("country_hint") or "").strip()
        tracks = normalize_tracks(ctx.tracks)
        limit = max(1, int(ctx.limit))

        out: list[dict[str, Any]] = []
        errors: list[str] = []
        successful_urls = 0
        for url in urls:
            if not safe_href(url, allow_relative=False):
                errors.append(f"{url}: unsupported URL scheme or credentials in URL")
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
                kwargs: dict[str, Any] = {
                    "headers": {"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9"},
                    "etag": etag,
                    "last_modified": lastmod,
                    "max_bytes": _MAX_FEED_BYTES,
                }
                if ctx.http_get is None:
                    kwargs["allowed_hosts"] = allowed_hosts
                resp = self._http(ctx, url, **kwargs)
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                continue
            if getattr(resp, "not_modified", False):
                successful_urls += 1
                self.documents.append({
                    "url": url, "status_code": 304, "etag": etag, "last_modified": lastmod,
                    "content_hash": None, "changed": 0, "content_type": "application/xml", "excerpt": "",
                })
                continue
            raw_body = getattr(resp, "body", b"") or b""
            if not raw_body and getattr(resp, "text", ""):
                raw_body = resp.text.encode("utf-8", errors="replace")
            if len(raw_body) > _MAX_FEED_BYTES:
                errors.append(f"{url}: feed exceeds {_MAX_FEED_BYTES} byte limit")
                continue
            text = raw_body.decode("utf-8", errors="replace")
            hdrs = getattr(resp, "headers", {}) or {}
            content_hash = hashlib.sha256(raw_body).hexdigest()
            try:
                items = parse_feed_xml(raw_body, url)
            except ConnectorError as exc:
                errors.append(f"{url}: {exc}")
                continue
            successful_urls += 1
            self.documents.append({
                "url": url,
                "status_code": getattr(resp, "status", 200),
                "etag": hdrs.get("etag"),
                "last_modified": hdrs.get("last-modified"),
                "content_hash": content_hash,
                "changed": 1,
                "content_type": hdrs.get("content-type", "application/xml"),
                "excerpt": text[:4000],
            })
            feed_host = (urlparse(url).hostname or "").lower()
            for item in items:
                self.items_seen += 1
                title = item["title"]
                item_url = item["url"]
                summary = item["summary"]
                if not title:
                    self.reject({"url": item_url, "id": item["id"]}, "missing feed item title")
                    continue
                if item_url and not safe_href(item_url, allow_relative=False):
                    self.reject({"title": title, "url": item_url}, "invalid or unsafe entry URL")
                    continue
                matched_et = _classify_entry(title, summary, item["categories"], entity_types)
                if not matched_et:
                    self.reject({"title": title, "url": item_url}, "entry does not match configured opportunity categories")
                    continue
                combined = f"{title} {summary} {' '.join(item['categories'])}"
                if keywords and not _matches_keywords(combined, keywords):
                    self.reject({"title": title, "url": item_url}, "outside source keyword filter")
                    continue
                deg = extract_degree_levels(combined)
                degree_track = deg["track"]
                if len(tracks) == 1:
                    want = tracks[0]
                    if degree_track not in (want, "both", "unknown"):
                        self.reject({"title": title, "url": item_url}, f"outside requested track '{want}' (detected: {degree_track})")
                        continue
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                intern_meta = extract_internship_details(combined) if matched_et == "internship" else {}
                ext_seed = f"{matched_et}:{item['id'] or item_url}"
                payload: dict[str, Any] = {
                    "source_api": "rss_feed",
                    "configured_feed": url,
                    "same_host": (urlparse(item_url).hostname or "").lower() == feed_host if item_url else False,
                    "categories": item["categories"],
                    "published_at": item["published_at"],
                    "degree_signals": deg,
                    "official_source": bool(self.config.get("official", False)),
                }
                if item["application_url"]:
                    payload["application_url"] = item["application_url"]
                if intern_meta:
                    payload["internship_details"] = intern_meta
                out.append(self.candidate(
                    entity_type=matched_et,
                    external_id=hashlib.sha1(ext_seed.encode("utf-8")).hexdigest()[:20],
                    name=title[:400],
                    url=item_url or url,
                    organization=self.config.get("organization") or feed_host,
                    country=country_hint,
                    summary=summary or title,
                    degree_track=degree_track,
                    payload=payload,
                    evidence=[{
                        "url": item_url or url,
                        "excerpt": (summary or title)[:800],
                        "access_date": ctx.access_date,
                    }],
                    confidence=0.65 if self.config.get("official") else 0.5,
                ))
        if successful_urls == 0 and errors:
            raise ConnectorError("; ".join(errors)[:800])
        self.errors = errors
        self._finish_accounting(len(out))
        return out
