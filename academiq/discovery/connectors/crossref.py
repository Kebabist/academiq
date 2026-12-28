"""Crossref works connector (publication metadata and funder hints)."""
from __future__ import annotations

import html
import os

from .base import BaseConnector, ConnectorContext, ConnectorError


class CrossrefWorksConnector(BaseConnector):
    name = "crossref_works"
    source_label = "Crossref works"

    def _headers(self, ctx: ConnectorContext) -> dict[str, str]:
        mailto = (
            ctx.contact_email
            or self.config.get("mailto")
            or os.environ.get("CROSSREF_MAILTO", "")
            or os.environ.get("OPENALEX_MAILTO", "")
            or ""
        ).strip()
        ua = f"AcademiqDiscovery/0.2 (mailto:{mailto})" if mailto else "AcademiqDiscovery/0.2 (local academic research tool)"
        return {"User-Agent": ua, "Accept": "application/json"}

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        if ctx.topics:
            query = " ".join(str(t).strip() for t in ctx.topics if str(t).strip())
        else:
            query = (ctx.query or self.config.get("default_query") or "machine learning computer vision").strip()
        limit = max(1, int(ctx.limit))
        url = "https://api.crossref.org/works"
        out: list[dict] = []
        seen_dois: set[str] = set()
        offset = 0
        page_size = min(100, limit)
        page = 0
        headers = self._headers(ctx)
        while len(out) < limit and page < 50:
            try:
                resp = self._http(ctx, url, params={"query": query, "rows": page_size, "offset": offset},
                                  headers=headers)
                data = resp.json()
            except Exception as exc:
                raise ConnectorError(f"Crossref request failed: {exc}") from exc
            if not isinstance(data, dict):
                raise ConnectorError("Crossref response is not a JSON object")
            message = data.get("message")
            if not isinstance(message, dict):
                raise ConnectorError("Crossref response is missing the 'message' object")
            items = message.get("items")
            if not isinstance(items, list):
                raise ConnectorError("Crossref response 'message.items' is missing or not a list")
            total = message.get("total-results")
            if isinstance(total, int) and not isinstance(total, bool):
                self.provider_total = total
            self.pages += 1
            page += 1
            if not items:
                break
            new_items = 0
            for item in items:
                self.items_seen += 1
                if not isinstance(item, dict):
                    self.reject(item, "Crossref item is not an object")
                    continue
                doi = str(item.get("DOI") or "")
                if doi and doi.lower() in seen_dois:
                    self.reject(item, "duplicate external id in provider response")
                    continue
                if doi:
                    seen_dois.add(doi.lower())
                new_items += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                try:
                    title_list = item.get("title") if isinstance(item.get("title"), list) else []
                    title = html.unescape(str(title_list[0])).strip() if title_list else ""
                    authors = []
                    for a in item.get("author") if isinstance(item.get("author"), list) else []:
                        if not isinstance(a, dict):
                            continue
                        nm = html.unescape(" ".join(str(x) for x in (a.get("given"), a.get("family")) if x)).strip()
                        if nm:
                            authors.append(nm)
                    funders = []
                    for f in item.get("funder") if isinstance(item.get("funder"), list) else []:
                        if isinstance(f, dict) and f.get("name"):
                            funders.append(html.unescape(str(f["name"])).strip())
                    year = None
                    for key in ("published-print", "published-online", "issued", "created"):
                        parts_obj = item.get(key)
                        parts = parts_obj.get("date-parts") if isinstance(parts_obj, dict) else None
                        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0] and parts[0][0]:
                            year = parts[0][0]
                            break
                    container = item.get("container-title")
                    container = html.unescape(str(container[0])).strip() if isinstance(container, list) and container else ""
                except Exception as exc:
                    self.errors.append(f"Crossref item: {type(exc).__name__}: {exc}")
                    self.reject(item, "malformed Crossref item")
                    continue
                if not title or not doi:
                    self.reject(item, "missing title or DOI")
                    continue
                summary = f"{title} ({year or 'year unknown'}). Authors: {', '.join(authors[:6]) or 'not listed'}. Funders: {', '.join(funders) or 'none listed'}."
                out.append(self.candidate(
                    entity_type="research_output",
                    external_id=doi,
                    name=title,
                    url=f"https://doi.org/{doi}",
                    summary=summary,
                    payload={"doi": doi, "title": title, "authors": authors, "year": year, "funders": funders,
                             "container": container, "source_api": "crossref"},
                    evidence=[{"url": f"https://doi.org/{doi}", "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.8,
                ))
            offset += len(items)
            if len(out) >= limit:
                break
            if new_items == 0 or len(items) < page_size:
                break
            if self.provider_total is not None and offset >= self.provider_total:
                break
        self._finish_accounting(len(out))
        return out
