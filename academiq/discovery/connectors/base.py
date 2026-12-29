"""Shared connector interface."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any, Callable


class ConnectorError(RuntimeError):
    """Raised when a source cannot be collected (network/API/schema error)."""


@dataclass
class ConnectorContext:
    query: str = ""
    limit: int = 10
    institution: str | None = None
    topic: str | None = None
    http_get: Callable[..., Any] | None = None
    access_date: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    tracks: tuple[str, ...] = ("masters", "phd")
    topics: tuple[str, ...] = ()
    target_countries: tuple[str, ...] = ()
    citizenship: str = ""
    contact_email: str = ""
    mode: str = "auto"


class BaseConnector:
    """A connector returns a list of candidate dictionaries, never writes operational records."""

    name = "base"
    source_label = "Generic connector"

    def __init__(self, source_id: str = "", config: dict[str, Any] | None = None):
        self.source_id = source_id
        self.config = config or {}
        self.documents: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.rejected: list[dict[str, Any]] = []
        self.pages = 0
        self.items_seen = 0
        self.truncated = 0
        self.provider_total: int | None = None

    def fetch(self, ctx: ConnectorContext) -> list[dict[str, Any]]:
        raise NotImplementedError

    def reject(self, item: Any, reason: str) -> None:
        """Account for one provider record that was not converted into a candidate."""
        ident = ""
        if isinstance(item, dict):
            ident = str(item.get("id") or item.get("DOI") or item.get("orcid-id")
                        or item.get("authorId") or item.get("name") or item.get("title") or "")
        self.rejected.append({"reason": reason, "external_id": ident[:200]})

    def _finish_accounting(self, accepted_count: int) -> None:
        """Ensure every available provider item is accepted, rejected, or counted as truncated."""
        available = self.provider_total if self.provider_total is not None else self.items_seen
        self.truncated = max(self.truncated, int(available) - int(accepted_count) - len(self.rejected), 0)

    def _http(self, ctx: ConnectorContext, url: str, **kwargs) -> Any:
        if ctx.http_get is not None:
            return ctx.http_get(url=url, **kwargs)
        from ..http import http_fetch
        return http_fetch(url, **kwargs)

    def candidate(
        self,
        *,
        entity_type: str,
        external_id: str,
        name: str,
        url: str = "",
        summary: str = "",
        organization: str = "",
        university: str = "",
        country: str = "",
        degree_track: str = "unknown",
        payload: dict[str, Any] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        confidence: float = 0.7,
    ) -> dict[str, Any]:
        clean = lambda v, n: re.sub(r"\s+", " ", html.unescape(str(v or ""))).strip()[:n]
        clean_name = clean(name, 500)
        clean_summary = clean(summary, 4000)
        clean_org = clean(organization, 300)
        clean_uni = clean(university, 300)
        clean_country = clean(country, 120)
        clean_url = str(url or "").strip()[:1000]
        track = str(degree_track or "unknown").strip().lower()
        if track not in ("masters", "phd", "both", "postdoc", "undergrad", "unknown"):
            track = "unknown"
        return {
            "entity_type": entity_type,
            "external_id": str(external_id),
            "name": clean_name,
            "organization": clean_org,
            "university": clean_uni,
            "country": clean_country,
            "url": clean_url,
            "summary": clean_summary,
            "degree_track": track,
            "payload": payload or {},
            "evidence": evidence or ([{"url": clean_url, "excerpt": clean_summary[:800]}] if clean_url else []),
            "confidence": confidence,
        }
