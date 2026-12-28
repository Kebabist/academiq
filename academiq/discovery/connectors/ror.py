"""Research Organization Registry (ROR) university connector."""
from __future__ import annotations

import hashlib
import json

from ..countries import canonical_country
from .base import BaseConnector, ConnectorContext, ConnectorError


def _pick_name(item: dict) -> str:
    if item.get("name"):
        return item["name"]
    names = item.get("names") or []
    if not isinstance(names, list):
        return ""
    for n in names:
        if isinstance(n, dict) and n.get("types", []) and ("ror_display" in n.get("types", [])):
            return n.get("value", "")
    first = names[0] if names else {}
    return first.get("value", "") if isinstance(first, dict) else ""


def _pick_country(item: dict) -> str:
    locs = item.get("locations") or []
    if isinstance(locs, list):
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            geo = loc.get("geonames_details") or {}
            if isinstance(geo, dict) and geo.get("country_name"):
                return geo["country_name"]
    if isinstance(item.get("country"), dict):
        c = item["country"]
        if c.get("country_name"):
            return c["country_name"]
        if c.get("name"):
            return c["name"]
    return ""


def _pick_website(item: dict) -> str:
    links = item.get("links") or []
    if not isinstance(links, list):
        return ""
    for link in links:
        if isinstance(link, dict) and link.get("type") == "website" and link.get("value"):
            return link["value"]
    for link in links:
        if isinstance(link, dict) and link.get("value"):
            return link["value"]
    return ""


class RorConnector(BaseConnector):
    name = "ror"
    source_label = "Research Organization Registry (ROR)"
    base_url = "https://api.ror.org/v2/organizations"

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "university").strip()
        limit = max(1, int(ctx.limit))
        out: list[dict] = []
        seen_ids: set[str] = set()
        page = 1
        max_pages = 50
        while len(out) < limit and page <= max_pages:
            try:
                resp = self._http(ctx, self.base_url, params={"query": query, "page": page},
                                  headers={"Accept": "application/json"})
                data = resp.json()
            except Exception as exc:
                raise ConnectorError(f"ROR request failed: {exc}") from exc
            if not isinstance(data, dict):
                raise ConnectorError("ROR response is not a JSON object")
            if "items" in data:
                items = data.get("items")
            elif "results" in data:
                items = data.get("results")
            else:
                raise ConnectorError("ROR response is missing 'items'")
            total = data.get("number_of_results", data.get("total"))
            if items is None:
                if total == 0:
                    items = []
                else:
                    raise ConnectorError("ROR response 'items' is null")
            if not isinstance(items, list):
                raise ConnectorError("ROR response 'items' is not a list")
            if isinstance(total, int):
                self.provider_total = total
            self.pages += 1
            if not items:
                break
            new_items = 0
            for item in items:
                self.items_seen += 1
                if not isinstance(item, dict):
                    self.reject(item, "ROR item is not an object")
                    continue
                raw_id = str(item.get("id") or "")
                dedupe_key = raw_id or ("anon:" + hashlib.sha1(
                    json.dumps(item, sort_keys=True, default=str).encode("utf-8")).hexdigest())
                if dedupe_key in seen_ids:
                    self.reject(item, "duplicate external id in provider response")
                    continue
                seen_ids.add(dedupe_key)
                new_items += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                try:
                    name = _pick_name(item)
                    ror_id = raw_id
                    if ror_id and "/" in ror_id:
                        ror_id = ror_id.rstrip("/").split("/")[-1]
                    website = _pick_website(item)
                    country = canonical_country(_pick_country(item))
                    names = item.get("names") or []
                    aliases = [n.get("value") for n in names
                               if isinstance(n, dict) and n.get("value") and n.get("value") != name][:8] if isinstance(names, list) else []
                    types = item.get("types") if isinstance(item.get("types"), list) else []
                except Exception as exc:
                    self.errors.append(f"ROR item: {type(exc).__name__}: {exc}")
                    self.reject(item, "malformed ROR item")
                    continue
                if not name:
                    self.reject(item, "missing organization name")
                    continue
                summary = f"{name} ({', '.join(str(t) for t in types) or 'organization'}), {country or 'country unknown'}"
                out.append(self.candidate(
                    entity_type="university",
                    external_id=ror_id or name,
                    name=name,
                    university=name,
                    url=website,
                    organization=name,
                    country=country,
                    summary=summary,
                    payload={"ror_id": ror_id, "aliases": aliases, "types": types, "website": website,
                             "source_api": "ror", "raw_id": item.get("id")},
                    evidence=[{"url": website or (f"https://ror.org/{ror_id}" if ror_id else ""),
                               "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.9,
                ))
            if len(out) >= limit:
                break
            if new_items == 0:
                # Identical/repeated page: no new unique records, so stop paginating.
                break
            if self.provider_total is not None:
                if self.items_seen >= self.provider_total:
                    break
            elif len(items) < 20:  # ROR serves 20 items/page when no size is requested
                break
            page += 1
        self._finish_accounting(len(out))
        return out
