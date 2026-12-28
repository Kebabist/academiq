"""Semantic Scholar connector.

`/graph/v1/author/search` searches author *names*, not research topics.
When an API key is configured (or `mode="topic"` is explicitly set), this
connector searches `/graph/v1/paper/search` and extracts unique author
candidates instead. Without an API key and in `auto`/`author` mode, it
keeps `/author/search` for explicit person-name lookups.
"""
from __future__ import annotations

import os

from ..normalize import normalize_orcid
from .base import BaseConnector, ConnectorContext, ConnectorError


class SemanticScholarAuthorsConnector(BaseConnector):
    name = "semantic_scholar_authors"
    source_label = "Semantic Scholar authors"

    def _headers(self) -> tuple[dict[str, str], str]:
        headers = {"Accept": "application/json"}
        api_key = (self.config.get("api_key") or os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "") or "").strip()
        if api_key:
            headers["x-api-key"] = api_key
        return headers, api_key

    def _fetch_authors_via_papers(self, ctx: ConnectorContext, query: str, headers: dict[str, str]) -> list[dict]:
        limit = max(1, int(ctx.limit))
        url = "https://api.semanticscholar.org/graph/v1/paper/search"
        try:
            resp = self._http(
                ctx,
                url,
                params={
                    "query": query,
                    "limit": min(25, max(limit * 2, 5)),
                    "fields": "title,year,venue,externalIds,authors.authorId,authors.name,authors.externalIds,authors.affiliations",
                },
                headers=headers,
            )
            data = resp.json()
        except Exception as exc:
            raise ConnectorError(f"Semantic Scholar paper search failed (rate limit or access): {exc}") from exc
        if not isinstance(data, dict):
            raise ConnectorError("Semantic Scholar response is not a JSON object")
        if "data" not in data:
            raise ConnectorError("Semantic Scholar response is missing 'data'")
        papers = data.get("data")
        if papers is None:
            papers = [] if data.get("total") == 0 else None
        if not isinstance(papers, list):
            raise ConnectorError("Semantic Scholar response 'data' is invalid")
        self.pages += 1
        out: list[dict] = []
        seen_ids: set[str] = set()
        for paper in papers:
            if not isinstance(paper, dict):
                self.reject(paper, "Semantic Scholar paper is not an object")
                continue
            title = str(paper.get("title") or "").strip()
            year = paper.get("year")
            authors = paper.get("authors") if isinstance(paper.get("authors"), list) else []
            for a in authors:
                self.items_seen += 1
                if not isinstance(a, dict):
                    self.reject(a, "Semantic Scholar author is not an object")
                    continue
                aid = str(a.get("authorId") or "").strip()
                ext = a.get("externalIds") if isinstance(a.get("externalIds"), dict) else {}
                orcid = normalize_orcid(ext.get("ORCID") or ext.get("orcid"))
                if not aid and orcid:
                    aid = f"orcid:{orcid}"
                if not aid:
                    self.reject(a, "missing authorId/ORCID")
                    continue
                if aid in seen_ids:
                    self.reject(a, "duplicate external id in provider response")
                    continue
                seen_ids.add(aid)
                name = str(a.get("name") or "").strip()
                if not name:
                    self.reject(a, "missing author name")
                    continue
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                affs_raw = a.get("affiliations") if isinstance(a.get("affiliations"), list) else []
                affs = [str(x) for x in affs_raw if x]
                profile_url = f"https://orcid.org/{orcid}" if orcid else f"https://www.semanticscholar.org/author/{aid}"
                summary = f"{name} — {', '.join(affs) or 'affiliation not listed'}. Matched via paper: {title} ({year or 'year unknown'})."
                out.append(self.candidate(
                    entity_type="professor",
                    external_id=aid,
                    name=name,
                    university=affs[0] if affs else "",
                    organization=affs[0] if affs else "",
                    url=profile_url,
                    summary=summary,
                    payload={
                        "semantic_scholar_id": aid,
                        "orcid": orcid,
                        "affiliations": affs,
                        "matched_paper": title,
                        "matched_paper_year": year,
                        "discovery_mode": "paper_search",
                        "source_api": "semantic_scholar",
                    },
                    evidence=[{"url": profile_url, "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.7,
                ))
        self._finish_accounting(len(out))
        return out

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "machine learning").strip()
        headers, api_key = self._headers()
        if ctx.mode == "topic" or (ctx.mode == "auto" and api_key and ctx.topics):
            topic_q = " ".join(str(t).strip() for t in ctx.topics if str(t).strip()) or query
            return self._fetch_authors_via_papers(ctx, topic_q, headers)
        limit = max(1, int(ctx.limit))
        url = "https://api.semanticscholar.org/graph/v1/author/search"
        out: list[dict] = []
        seen_ids: set[str] = set()
        offset = 0
        page_size = min(100, limit)
        page = 0
        while len(out) < limit and page < 50:
            try:
                resp = self._http(ctx, url, params={
                    "query": query, "limit": page_size, "offset": offset,
                    "fields": "name,paperCount,citationCount,affiliations,homepage,externalIds",
                }, headers=headers)
                data = resp.json()
            except Exception as exc:
                raise ConnectorError(f"Semantic Scholar request failed (rate limit or access): {exc}") from exc
            if not isinstance(data, dict):
                raise ConnectorError("Semantic Scholar response is not a JSON object")
            if "data" not in data:
                raise ConnectorError("Semantic Scholar response is missing 'data'")
            items = data.get("data")
            total = data.get("total")
            if items is None:
                if total == 0:
                    items = []
                else:
                    raise ConnectorError("Semantic Scholar response 'data' is null")
            if not isinstance(items, list):
                raise ConnectorError("Semantic Scholar response 'data' is not a list")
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
                    self.reject(item, "Semantic Scholar item is not an object")
                    continue
                # Never use a display name as an identifier: use authorId, else a stable ORCID.
                aid = str(item.get("authorId") or "").strip()
                ext = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
                orcid = normalize_orcid(ext.get("ORCID") or ext.get("orcid"))
                if not aid and orcid:
                    aid = f"orcid:{orcid}"
                if not aid:
                    self.reject(item, "missing authorId/ORCID")
                    continue
                if aid in seen_ids:
                    self.reject(item, "duplicate external id in provider response")
                    continue
                seen_ids.add(aid)
                new_items += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                try:
                    name = item.get("name")
                    affs_raw = item.get("affiliations") if isinstance(item.get("affiliations"), list) else []
                    affs = [str(a) for a in affs_raw if a]
                    homepage = item.get("homepage") or ""
                except Exception as exc:
                    self.errors.append(f"Semantic Scholar item: {type(exc).__name__}: {exc}")
                    self.reject(item, "malformed Semantic Scholar item")
                    continue
                if not name:
                    self.reject(item, "missing author name")
                    continue
                profile_url = f"https://orcid.org/{orcid}" if orcid else f"https://www.semanticscholar.org/author/{aid}"
                summary = (
                    f"{name} — {', '.join(affs) or 'affiliation not listed'}. "
                    f"Papers: {item.get('paperCount') or 'unknown'}; citations: {item.get('citationCount') or 'unknown'}."
                )
                out.append(self.candidate(
                    entity_type="professor",
                    external_id=aid,
                    name=name,
                    university=affs[0] if affs else "",
                    organization=affs[0] if affs else "",
                    url=homepage or profile_url,
                    summary=summary,
                    payload={
                        "semantic_scholar_id": aid,
                        "orcid": orcid or ext.get("ORCID"),
                        "affiliations": affs,
                        "paper_count": item.get("paperCount"),
                        "citation_count": item.get("citationCount"),
                        "discovery_mode": "author_search",
                        "source_api": "semantic_scholar",
                    },
                    evidence=[{"url": profile_url, "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.7,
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
