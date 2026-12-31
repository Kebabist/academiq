"""OpenAlex connectors: institutions, authors and works."""
from __future__ import annotations

import os
import re

from ..countries import canonical_country
from ..normalize import normalize_orcid
from .base import BaseConnector, ConnectorContext, ConnectorError

_TOPIC_ID_RE = re.compile(r"^T\d+$")
_INST_ID_RE = re.compile(r"^I\d+$")


def _short_id(value: str | None) -> str:
    return (value or "").rstrip("/").split("/")[-1]


class _OpenAlexBase(BaseConnector):
    base = "https://api.openalex.org"

    def _params(self, extra: dict, *, contact_email: str = "") -> dict:
        p = {"per_page": max(1, min(self._limit, 50))}
        mailto = (
            contact_email
            or self.config.get("mailto")
            or os.environ.get("OPENALEX_MAILTO", "")
            or ""
        ).strip()
        if mailto:
            p["mailto"] = mailto
        p.update(extra)
        return p

    @property
    def _limit(self) -> int:
        return getattr(self, "_ctx_limit", 10)

    def _get(self, ctx: ConnectorContext, path: str, params: dict) -> dict:
        self._ctx_limit = ctx.limit
        try:
            resp = self._http(
                ctx,
                f"{self.base}{path}",
                params=self._params(params, contact_email=ctx.contact_email),
                headers={"Accept": "application/json"},
            )
            data = resp.json()
        except Exception as exc:
            raise ConnectorError(f"OpenAlex request failed: {exc}") from exc
        if not isinstance(data, dict):
            raise ConnectorError("OpenAlex response is not a JSON object")
        return data

    def _page_items(
        self,
        ctx: ConnectorContext,
        path: str,
        search: str | None,
        page: int,
        page_size: int,
        extra: dict | None = None,
    ) -> tuple[list, int | None]:
        params: dict = {"page": page, "per_page": page_size}
        if search:
            params["search"] = search
        if extra:
            params.update(extra)
        data = self._get(ctx, path, params)
        if "results" not in data:
            raise ConnectorError("OpenAlex response is missing 'results'")
        results = data.get("results")
        meta = data.get("meta")
        if results is None:
            if isinstance(meta, dict) and meta.get("count") == 0:
                results = []
            else:
                raise ConnectorError("OpenAlex response 'results' is null")
        if not isinstance(results, list):
            raise ConnectorError("OpenAlex response 'results' is not a list")
        total = meta.get("count") if isinstance(meta, dict) and isinstance(meta.get("count"), int) and not isinstance(meta.get("count"), bool) else None
        self.pages += 1
        return results, total

    def _run_paged(
        self,
        ctx: ConnectorContext,
        path: str,
        search: str | None,
        convert,
        *,
        extra: dict | None = None,
    ) -> list[dict]:
        """Fetch pages until `ctx.limit` candidates are collected, accounting for every item."""
        limit = max(1, int(ctx.limit))
        page_size = min(50, limit)
        max_pages = 50
        out: list[dict] = []
        seen_ids: set[str] = set()
        page = 1
        while len(out) < limit and page <= max_pages:
            results, total = self._page_items(ctx, path, search, page, page_size, extra=extra)
            if total is not None:
                self.provider_total = total
            if not results:
                break
            new_items = 0
            for item in results:
                self.items_seen += 1
                if not isinstance(item, dict):
                    self.reject(item, "OpenAlex item is not an object")
                    continue
                raw_id = str(item.get("id") or "")
                if raw_id and raw_id in seen_ids:
                    self.reject(item, "duplicate external id in provider response")
                    continue
                if raw_id:
                    seen_ids.add(raw_id)
                new_items += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                try:
                    cand = convert(ctx, item)
                except Exception as exc:
                    self.errors.append(f"{self.name} item: {type(exc).__name__}: {exc}")
                    self.reject(item, "malformed OpenAlex item")
                    continue
                if cand is None:
                    continue
                out.append(cand)
            if len(out) >= limit:
                break
            if new_items == 0 or len(results) < page_size:
                break
            if self.provider_total is not None and self.items_seen >= self.provider_total:
                break
            page += 1
        self._finish_accounting(len(out))
        return out


class OpenAlexInstitutionsConnector(_OpenAlexBase):
    name = "openalex_institutions"
    source_label = "OpenAlex institutions"

    def _convert(self, ctx: ConnectorContext, item: dict) -> dict | None:
        name = item.get("display_name") or item.get("name")
        if not name:
            self.reject(item, "missing display name")
            return None
        oid = _short_id(item.get("id"))
        country = canonical_country(item.get("country_code") or "")
        website = item.get("homepage_url") or ""
        ror = _short_id(item.get("ror"))
        topics_raw = item.get("topics") if isinstance(item.get("topics"), list) else []
        topics = [t.get("display_name") for t in topics_raw if isinstance(t, dict) and t.get("display_name")][:8]
        summary = (
            f"{name} ({item.get('type') or 'institution'}), {country or 'country unknown'}. "
            f"Works: {item.get('works_count') or 'unknown'}. Topics: {', '.join(topics) or 'not listed'}."
        )
        return self.candidate(
            entity_type="university",
            external_id=oid,
            name=name,
            university=name,
            url=website or item.get("id") or "",
            organization=name,
            country=country,
            payload={
                "openalex_id": oid,
                "ror_id": ror,
                "type": item.get("type"),
                "country_code": item.get("country_code") or "",
                "works_count": item.get("works_count"),
                "cited_by_count": item.get("cited_by_count"),
                "topics": topics,
                "geo": item.get("geo"),
                "source_api": "openalex",
            },
            evidence=[{"url": website or (item.get("id") or ""), "excerpt": summary, "access_date": ctx.access_date}],
            confidence=0.85,
            summary=summary,
        )

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "university").strip()
        return self._run_paged(ctx, "/institutions", query, self._convert)


class OpenAlexAuthorsConnector(_OpenAlexBase):
    name = "openalex_authors"
    source_label = "OpenAlex authors"

    def _resolve_institution_id(self, ctx: ConnectorContext, institution: str) -> str:
        inst = institution.strip()
        short = _short_id(inst)
        if _INST_ID_RE.match(short):
            return short
        inst_data = self._get(ctx, "/institutions", {"search": inst, "per_page": 1})
        results = inst_data.get("results") or []
        if isinstance(results, list) and results and isinstance(results[0], dict):
            resolved = _short_id(results[0].get("id"))
            if _INST_ID_RE.match(resolved):
                return resolved
        return ""

    def _resolve_topic_ids(self, ctx: ConnectorContext, topics: list[str]) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        last_err: Exception | None = None
        succeeded = 0
        per_page = max(1, min(int(ctx.limit), 3))
        for raw_topic in topics[:3]:
            topic = raw_topic.strip()
            if not topic:
                continue
            try:
                data = self._get(ctx, "/topics", {"search": topic, "per_page": per_page})
                succeeded += 1
            except Exception as exc:
                last_err = exc
                continue
            results = data.get("results")
            if not isinstance(results, list):
                continue
            for row in results:
                if not isinstance(row, dict):
                    continue
                tid = _short_id(row.get("id"))
                if _TOPIC_ID_RE.match(tid) and tid not in seen:
                    seen.add(tid)
                    found.append(tid)
        if succeeded == 0 and last_err is not None:
            raise last_err
        return found

    def _convert(self, ctx: ConnectorContext, item: dict) -> dict | None:
        name = item.get("display_name")
        if not name:
            self.reject(item, "missing display name")
            return None
        oid = _short_id(item.get("id"))
        insts_raw = item.get("last_known_institutions") if isinstance(item.get("last_known_institutions"), list) else []
        pref_inst_id = getattr(self, "_preferred_inst_id", "")
        inst = {}
        if pref_inst_id:
            inst = next(
                (i for i in insts_raw if isinstance(i, dict) and _short_id(i.get("id")) == pref_inst_id),
                {},
            )
        if not inst:
            inst = insts_raw[0] if insts_raw and isinstance(insts_raw[0], dict) else {}
        uni = inst.get("display_name") or ""
        country = canonical_country(inst.get("country_code") or "")
        orcid = normalize_orcid(item.get("orcid"))
        topics_raw = item.get("topics") if isinstance(item.get("topics"), list) else []
        topics = [t.get("display_name") for t in topics_raw if isinstance(t, dict) and t.get("display_name")][:10]
        summary = (
            f"{name} — {uni or 'affiliation unknown'}. Works: {item.get('works_count') or 'unknown'}; "
            f"cited: {item.get('cited_by_count') or 'unknown'}. Topics: {', '.join(topics) or 'not listed'}."
        )
        return self.candidate(
            entity_type="professor",
            external_id=oid,
            name=name,
            university=uni,
            organization=uni,
            country=country,
            url=item.get("homepage_url") or item.get("id") or "",
            summary=summary,
            payload={
                "openalex_id": oid,
                "orcid": orcid,
                "country_code": inst.get("country_code") or "",
                "works_count": item.get("works_count"),
                "cited_by_count": item.get("cited_by_count"),
                "topics": topics,
                "last_known_institutions": [
                    i.get("display_name") for i in insts_raw if isinstance(i, dict) and i.get("display_name")
                ],
                "source_api": "openalex",
            },
            evidence=[{"url": item.get("id") or "", "excerpt": summary, "access_date": ctx.access_date}],
            confidence=0.75,
        )

    def _authors_from_works(
        self,
        ctx: ConnectorContext,
        query: str,
        inst_id: str,
    ) -> list[dict]:
        """Fallback when topic lookup yields no T-IDs: derive authors from matching works."""
        limit = max(1, int(ctx.limit))
        filters = [f"authorships.institutions.id:{inst_id}"] if inst_id else []
        extra: dict = {"sort": "cited_by_count:desc"}
        if filters:
            extra["filter"] = ",".join(filters)
        works, _ = self._page_items(ctx, "/works", query, 1, max(1, min(limit, 25)), extra=extra)
        out: list[dict] = []
        seen_ids: set[str] = set()
        for work in works:
            if not isinstance(work, dict):
                continue
            authorships = work.get("authorships") if isinstance(work.get("authorships"), list) else []
            for auth in authorships:
                if not isinstance(auth, dict):
                    continue
                author = auth.get("author") if isinstance(auth.get("author"), dict) else {}
                aid = _short_id(author.get("id"))
                name = author.get("display_name")
                if not aid or not name or aid in seen_ids:
                    continue
                insts = auth.get("institutions") if isinstance(auth.get("institutions"), list) else []
                if inst_id and not any(_short_id(i.get("id")) == inst_id for i in insts if isinstance(i, dict)):
                    continue
                seen_ids.add(aid)
                self.items_seen += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                inst = insts[0] if insts and isinstance(insts[0], dict) else {}
                uni = inst.get("display_name") or ""
                country = canonical_country(inst.get("country_code") or "")
                orcid = normalize_orcid(author.get("orcid"))
                work_title = work.get("display_name") or work.get("title") or ""
                summary = f"{name} — {uni or 'affiliation unknown'}. Matched via work: {work_title}."
                out.append(self.candidate(
                    entity_type="professor",
                    external_id=aid,
                    name=name,
                    university=uni,
                    organization=uni,
                    country=country,
                    url=author.get("id") or "",
                    summary=summary,
                    payload={
                        "openalex_id": aid,
                        "orcid": orcid,
                        "country_code": inst.get("country_code") or "",
                        "matched_work": work_title,
                        "matched_work_id": _short_id(work.get("id")),
                        "source_api": "openalex",
                    },
                    evidence=[{"url": work.get("doi") or work.get("id") or "", "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.72,
                ))
        self._finish_accounting(len(out))
        return out

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "machine learning").strip()
        topics = list(ctx.topics) if ctx.topics else ([query] if query else [])
        filters: list[str] = []
        inst_id = ""
        if ctx.institution:
            inst_id = self._resolve_institution_id(ctx, ctx.institution)
            if inst_id:
                filters.append(f"last_known_institutions.id:{inst_id}")
        self._preferred_inst_id = inst_id
        if ctx.mode == "author":
            extra = {"filter": ",".join(filters)} if filters else None
            return self._run_paged(ctx, "/authors", query, self._convert, extra=extra)
        # OpenAlex /authors?search= searches author display names, not research topics.
        # Resolve topic IDs via /topics first, then filter /authors cleanly.
        topic_ids = self._resolve_topic_ids(ctx, topics)
        if topic_ids:
            filters.append("topics.id:" + "|".join(topic_ids))
            extra = {"filter": ",".join(filters), "sort": "cited_by_count:desc"}
            return self._run_paged(ctx, "/authors", None, self._convert, extra=extra)
        if inst_id:
            # Never combine institution filter with broken author-name `search=<topic>`.
            from_works = self._authors_from_works(ctx, query, inst_id)
            if from_works:
                return from_works
            return self._run_paged(
                ctx,
                "/authors",
                None,
                self._convert,
                extra={"filter": ",".join(filters), "sort": "cited_by_count:desc"},
            )
        return self._run_paged(ctx, "/authors", query, self._convert)


class OpenAlexWorksConnector(_OpenAlexBase):
    name = "openalex_works"
    source_label = "OpenAlex works"

    def _convert(self, ctx: ConnectorContext, item: dict) -> dict | None:
        title = item.get("display_name") or item.get("title")
        if not title:
            self.reject(item, "missing title")
            return None
        oid = _short_id(item.get("id"))
        doi = item.get("doi") or ""
        topics_raw = item.get("topics") if isinstance(item.get("topics"), list) else []
        topics = [t.get("display_name") for t in topics_raw if isinstance(t, dict) and t.get("display_name")][:6]
        auth_raw = item.get("authorships") if isinstance(item.get("authorships"), list) else []
        authors = []
        for a in auth_raw:
            author = a.get("author") if isinstance(a, dict) else None
            if isinstance(author, dict) and author.get("display_name"):
                authors.append(author["display_name"])
        authors = authors[:8]
        summary = f"{title} ({item.get('publication_year') or 'year unknown'}). Topics: {', '.join(topics) or 'not listed'}."
        return self.candidate(
            entity_type="research_output",
            external_id=oid,
            name=title,
            url=doi or item.get("id") or "",
            summary=summary,
            payload={
                "openalex_id": oid,
                "doi": doi,
                "year": item.get("publication_year"),
                "authors": authors,
                "topics": topics,
                "source_api": "openalex",
            },
            evidence=[{"url": doi or item.get("id") or "", "excerpt": summary, "access_date": ctx.access_date}],
            confidence=0.8,
        )

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "machine learning computer vision").strip()
        extra = None
        if ctx.institution:
            inst = ctx.institution.strip()
            short = _short_id(inst)
            if _INST_ID_RE.match(short):
                extra = {"filter": f"authorships.institutions.id:{short}"}
        return self._run_paged(ctx, "/works", query, self._convert, extra=extra)
