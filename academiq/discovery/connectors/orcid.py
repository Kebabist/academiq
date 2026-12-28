"""ORCID public expanded-search connector."""
from __future__ import annotations

from ..normalize import normalize_orcid
from .base import BaseConnector, ConnectorContext, ConnectorError

_SOLR_SPECIAL = set('+-&|!(){}[]^"~*?:/\\')


def escape_solr_phrase(value: str) -> str:
    """Escape Lucene/Solr syntax inside a quoted phrase so user text cannot widen the query."""
    out = []
    for ch in str(value or ""):
        if ch in _SOLR_SPECIAL:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


class OrcidSearchConnector(BaseConnector):
    name = "orcid_search"
    source_label = "ORCID public registry"

    def fetch(self, ctx: ConnectorContext) -> list[dict]:
        query = (ctx.query or self.config.get("default_query") or "machine learning").strip()
        limit = max(1, int(ctx.limit))
        # Scope unfielded topic queries to `keyword:"..."` to avoid millions of noisy name/bio hits.
        if ctx.topics and ":" not in query and ctx.mode != "author":
            clauses = [f'keyword:"{escape_solr_phrase(t.strip())}"' for t in ctx.topics if str(t).strip()]
            base_q = "(" + " OR ".join(clauses) + ")" if len(clauses) > 1 else (clauses[0] if clauses else query)
        elif ":" not in query and ctx.mode != "author":
            base_q = f'keyword:"{escape_solr_phrase(query)}"'
        else:
            base_q = query
        if ctx.institution and "affiliation-org-name" not in base_q.lower():
            safe_inst = escape_solr_phrase(ctx.institution.strip())
            q = f'affiliation-org-name:"{safe_inst}" AND ({base_q})'
        else:
            q = base_q
        url = "https://pub.orcid.org/v3.0/expanded-search/"
        out: list[dict] = []
        seen_ids: set[str] = set()
        offset = 0
        page_size = min(50, limit)
        page = 0
        while len(out) < limit and page < 50:
            try:
                resp = self._http(ctx, url, params={"q": q, "rows": page_size, "start": offset},
                                  headers={"Accept": "application/json"})
                data = resp.json()
            except Exception as exc:
                raise ConnectorError(f"ORCID request failed: {exc}") from exc
            if not isinstance(data, dict):
                raise ConnectorError("ORCID response is not a JSON object")
            if "expanded-result" not in data:
                raise ConnectorError("ORCID response is missing 'expanded-result'")
            items = data.get("expanded-result")
            if items is None:
                if data.get("num-found") == 0:
                    items = []
                else:
                    raise ConnectorError("ORCID response 'expanded-result' is null")
            if not isinstance(items, list):
                raise ConnectorError("ORCID response 'expanded-result' is not a list")
            total = data.get("num-found")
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
                    self.reject(item, "ORCID item is not an object")
                    continue
                oid = str(item.get("orcid-id") or "")
                if oid and oid in seen_ids:
                    self.reject(item, "duplicate external id in provider response")
                    continue
                if oid:
                    seen_ids.add(oid)
                new_items += 1
                if len(out) >= limit:
                    self.truncated += 1
                    continue
                try:
                    oid = normalize_orcid(oid) or oid
                    given = item.get("given-names") or ""
                    family = item.get("family-names") or ""
                    name = " ".join(x for x in (given, family) if x).strip()
                    if not name:
                        name = str(item.get("credit-name") or "").strip()
                    if not name:
                        other_names = item.get("other-name") if isinstance(item.get("other-name"), list) else []
                        name = str(other_names[0]).strip() if other_names and other_names[0] else ""
                    insts_raw = item.get("institution-name") if isinstance(item.get("institution-name"), list) else []
                    insts = [str(x) for x in insts_raw if x]
                except Exception as exc:
                    self.errors.append(f"ORCID item: {type(exc).__name__}: {exc}")
                    self.reject(item, "malformed ORCID item")
                    continue
                if not oid or not name:
                    self.reject(item, "missing ORCID id or name")
                    continue
                uni = insts[0] if insts else ""
                summary = f"{name} — ORCID {oid}. Institutions: {', '.join(insts) or 'not listed'}."
                out.append(self.candidate(
                    entity_type="professor",
                    external_id=oid,
                    name=name,
                    university=uni,
                    organization=uni,
                    url=f"https://orcid.org/{oid}",
                    summary=summary,
                    payload={"orcid": oid, "institutions": insts, "source_api": "orcid"},
                    evidence=[{"url": f"https://orcid.org/{oid}", "excerpt": summary, "access_date": ctx.access_date}],
                    confidence=0.85,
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
