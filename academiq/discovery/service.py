"""Collection orchestration with failure isolation, degree-track handling, and staging only."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from . import normalize as N
from . import store
from .connectors import ConnectorContext, get_connector
from .countries import canonical_country

_TOPIC_CONNECTORS = {
    "openalex_authors", "openalex_works", "semantic_scholar_authors",
    "orcid_search", "crossref_works", "euraxess_jobs",
}


def discovery_settings() -> dict[str, Any]:
    """Return validated discovery settings from profile.toml.

    A missing profile yields clean defaults. A malformed profile raises ValueError.
    """
    from ..profile import load_profile
    try:
        prof = load_profile()
    except FileNotFoundError:
        return {"topics": [], "tracks": ("masters", "phd"), "target_countries": [], "contact_email": "", "citizenship": ""}
    except Exception as exc:
        raise ValueError(f"Invalid profile.toml: {exc}") from exc
    out_topics: list[str] = []
    seen: set[str] = set()
    for raw in getattr(prof.discovery, "topics", []) or []:
        t = str(raw).strip()
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            out_topics.append(t)
    tracks = N.normalize_tracks(getattr(prof.discovery, "tracks", None))
    countries = [canonical_country(c) for c in (getattr(prof.discovery, "target_countries", []) or []) if str(c).strip()]
    contact_email = str(getattr(prof.discovery, "contact_email", "") or "").strip()
    citizenship = str(getattr(prof.discovery, "citizenship", "") or "").strip()
    return {
        "topics": out_topics,
        "tracks": tracks,
        "target_countries": countries,
        "contact_email": contact_email,
        "citizenship": citizenship,
    }


def research_topics() -> list[str]:
    """Return cleaned, de-duplicated research topics from profile.toml."""
    return discovery_settings()["topics"]


def _track_label(tracks: tuple[str, ...]) -> str:
    if set(tracks) == {"masters", "phd"}:
        return "both"
    return tracks[0] if tracks else "both"


def _source_config(src: dict[str, Any]) -> dict[str, Any]:
    try:
        cfg = json.loads(src.get("config_json") or "{}")
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def ensure_ready(db_path: str | Path) -> None:
    conn = store.connect(db_path)
    try:
        store.seed_sources(conn)
    finally:
        conn.close()


def run_source(
    db_path: str | Path,
    source_id: str,
    *,
    query: str | None = None,
    limit: int = 10,
    institution: str | None = None,
    topic: str | None = None,
    tracks: list[str] | tuple[str, ...] | str | None = None,
    mode: str = "auto",
    trigger: str = "manual",
    http_get=None,
    connector=None,
) -> dict[str, Any]:
    """Collect one source. Any error is recorded on the run/source and returned; it never raises to batch callers."""
    conn = store.connect(db_path)
    try:
        src = store.get_source(conn, source_id)
        if not src:
            return {"source_id": source_id, "status": "skipped", "error": "Source not registered."}
        if not src.get("enabled") and trigger != "manual":
            return {"source_id": source_id, "status": "disabled", "stats": {"disabled": 1}}
        if store.recent_running(conn, source_id):
            return {
                "source_id": source_id,
                "status": "skipped",
                "error": "A collection run for this source started less than 30 minutes ago.",
            }
        cfg = _source_config(src)
        explicit_tracks = N.normalize_tracks(tracks) if tracks is not None else None
        initial_track_filter = _track_label(explicit_tracks) if explicit_tracks else "both"
        q = (query or topic or cfg.get("default_query") or "").strip()
        run_id = store.try_start_run(conn, source_id, src["connector"], q, trigger, track_filter=initial_track_filter)
        if run_id is None:
            return {
                "source_id": source_id,
                "status": "skipped",
                "error": "A collection run for this source started less than 30 minutes ago.",
            }
        try:
            settings = discovery_settings()
            effective_tracks = explicit_tracks if explicit_tracks is not None else settings["tracks"]
            track_filter = _track_label(effective_tracks)
            conn.execute("UPDATE discovery_runs SET track_filter=? WHERE id=?", (track_filter, run_id))
            conn.commit()
            effective_topics: tuple[str, ...] = ()
            if topic and topic.strip():
                effective_topics = (topic.strip(),)
            elif not query and src.get("connector") in _TOPIC_CONNECTORS and settings["topics"]:
                effective_topics = tuple(settings["topics"])
                q = " OR ".join(effective_topics) if len(effective_topics) > 1 else effective_topics[0]
                store.update_run_query(conn, run_id, q)
            cache = store.document_cache(conn, source_id)
            run_fp = json.dumps({
                "q": q,
                "tracks": list(effective_tracks),
                "entity_types": sorted(str(x) for x in (cfg.get("entity_types") or [])),
                "keywords": sorted(str(x) for x in (cfg.get("keywords") or [])),
                "limit": max(1, int(limit)),
            }, sort_keys=True)
            etags = {
                u: d.get("etag") for u, d in cache.items()
                if d.get("etag") and store.get_cache_fingerprint(conn, source_id, u) == run_fp
            }
            lastmods = {
                u: d.get("last_modified") for u, d in cache.items()
                if d.get("last_modified") and store.get_cache_fingerprint(conn, source_id, u) == run_fp
            }
            ctx = ConnectorContext(
                query=q,
                limit=max(1, int(limit)),
                institution=institution,
                topic=topic,
                http_get=http_get,
                access_date=date.today().isoformat(),
                extra={"etags": etags, "last_modified": lastmods},
                tracks=effective_tracks,
                topics=effective_topics,
                target_countries=tuple(settings["target_countries"]),
                citizenship=settings["citizenship"],
                contact_email=settings["contact_email"],
                mode=mode,
            )
            conn_obj = connector if connector is not None else get_connector(src["connector"], source_id, cfg)
            candidates = conn_obj.fetch(ctx) or []
            connector_errors = [str(e) for e in (getattr(conn_obj, "errors", []) or [])]
            connector_rejected = list(getattr(conn_obj, "rejected", []) or [])
            items_seen = int(getattr(conn_obj, "items_seen", 0) or 0)
            provider_total = getattr(conn_obj, "provider_total", None)
            truncated = int(getattr(conn_obj, "truncated", 0) or 0)
            if provider_total is None:
                provider_items = items_seen if items_seen else len(candidates) + len(connector_rejected) + truncated
            else:
                provider_items = int(provider_total)
            stats: dict[str, Any] = {
                "provider_items": provider_items,
                "items_seen": items_seen,
                "returned": len(candidates),
                "candidates": 0,
                "inserted": 0,
                "updated": 0,
                "unchanged": 0,
                "failed": 0,
                "invalid": 0,
                "flagged": 0,
                "rejected": len(connector_rejected),
                "truncated": truncated,
                "documents": 0,
                "changed_documents": 0,
                "track_filter": track_filter,
                "errors": [],
                "rejected_records": connector_rejected[:25],
            }
            pending_docs = list(getattr(conn_obj, "documents", []) or [])
            dedup_index = store.build_dedup_index(conn)
            for raw in candidates:
                if not isinstance(raw, dict) or not raw.get("entity_type") or not raw.get("name"):
                    stats["invalid"] += 1
                    stats["errors"].append("connector returned an invalid candidate row")
                    continue
                stats["candidates"] += 1
                try:
                    raw = dict(raw)
                    raw["country"] = canonical_country(raw.get("country"))
                    text = " ".join(
                        str(x or "")
                        for x in (
                            raw.get("name"),
                            raw.get("summary"),
                            raw.get("university"),
                            raw.get("organization"),
                            " ".join((raw.get("payload") or {}).get("topics") or []),
                        )
                    )
                    meta = {"country": raw.get("country")}
                    track_bearing = raw["entity_type"] in ("programme", "scholarship", "funding", "internship", "research_position")
                    if raw.get("degree_track") and raw.get("degree_track") != "unknown":
                        meta["degree_track"] = raw["degree_track"]
                    rel = N.score_relevance(
                        raw["entity_type"],
                        text,
                        meta,
                        target_tracks=effective_tracks,
                        target_countries=settings["target_countries"],
                        topics=settings["topics"],
                        citizenship=settings["citizenship"],
                    )
                    if not raw.get("degree_track") or raw.get("degree_track") == "unknown":
                        raw["degree_track"] = (rel.get("degree_track") or "unknown") if track_bearing else "unknown"
                    dup = store.resolve_duplicate(conn, raw, source_id, dedup_index=dedup_index)
                    staged_cid, state = store.stage_candidate(conn, raw, source_id, run_id, ctx.access_date, rel, dup)
                    if state == "inserted":
                        store.update_dedup_index(conn, dedup_index, staged_cid)
                    stats["inserted" if state == "inserted" else "updated" if state == "updated" else "unchanged"] += 1
                    if dup.get("match_confidence") in ("confident", "possible"):
                        stats["flagged"] += 1
                except Exception as exc:
                    stats["failed"] += 1
                    stats["errors"].append(f"staging {str(raw.get('name'))[:80]}: {type(exc).__name__}: {exc}")
            # Commit ETag/document cache entries ONLY when staging succeeded without
            # invalid rows and either the connector had no errors OR every error is
            # explicitly isolated to a different normalized URL (official_page multi-URL).
            def _norm_err_url(u: str) -> str:
                from urllib.parse import urlsplit
                try:
                    sp = urlsplit(u.strip())
                    if sp.scheme.lower() in ("http", "https") and sp.hostname:
                        return f"{sp.scheme.lower()}://{sp.netloc.lower()}{sp.path}".rstrip("/")
                except ValueError:
                    pass
                return u.strip().rstrip("/").lower()

            def _doc_is_clean(doc_url: str) -> bool:
                if stats["failed"] != 0 or stats["invalid"] != 0:
                    return False
                if not connector_errors:
                    return True
                if not doc_url:
                    return False
                ndoc = _norm_err_url(doc_url)
                for err in connector_errors:
                    if not (err.startswith("http://") or err.startswith("https://")):
                        return False
                    err_url = err.split(": ", 1)[0].strip()
                    nerr = _norm_err_url(err_url)
                    if nerr == ndoc or ndoc in _norm_err_url(err):
                        return False
                return True

            for doc in pending_docs:
                doc_url = str(doc.get("url") or "")
                if not _doc_is_clean(doc_url):
                    continue
                store.record_document(conn, source_id, doc)
                if doc_url:
                    store.set_cache_fingerprint(conn, source_id, doc_url, run_fp)
                stats["documents"] += 1
                stats["changed_documents"] += 1 if doc.get("changed") else 0
            if connector_errors:
                stats["errors"].extend(connector_errors)
            succeeded = stats["inserted"] + stats["updated"] + stats["unchanged"]
            stats["reconciled"] = (
                stats["provider_items"] == stats["returned"] + stats["rejected"] + stats["truncated"]
                and stats["returned"] == stats["candidates"] + stats["invalid"]
                and stats["candidates"] == succeeded + stats["failed"]
            )
            if not stats["reconciled"]:
                stats["errors"].append(
                    "collection accounting did not reconcile: "
                    f"provider={stats['provider_items']} returned={stats['returned']} "
                    f"rejected={stats['rejected']} truncated={stats['truncated']} "
                    f"candidates={stats['candidates']} invalid={stats['invalid']} "
                    f"staged={succeeded} failed={stats['failed']}"
                )
            stats["error_count"] = len(stats["errors"])
            stats["errors"] = stats["errors"][:25]
            if stats["error_count"] > 0 and succeeded == 0 and stats["documents"] == 0:
                err_summary = "; ".join(str(e) for e in stats["errors"][:3]) or "collection failed"
                store.finish_run(conn, run_id, "failed", stats, err_summary)
                store.mark_source_failure(conn, source_id, err_summary)
                return {
                    "source_id": source_id,
                    "run_id": run_id,
                    "status": "failed",
                    "error": err_summary,
                    "stats": stats,
                }
            if stats["error_count"] > 0:
                err_summary = "; ".join(str(e) for e in stats["errors"][:3])
                store.finish_run(conn, run_id, "completed_with_errors", stats, err_summary)
                store.mark_source_partial(conn, source_id, err_summary)
                return {
                    "source_id": source_id,
                    "run_id": run_id,
                    "status": "completed_with_errors",
                    "error": err_summary,
                    "stats": stats,
                }
            store.finish_run(conn, run_id, "completed", stats)
            store.mark_source_success(conn, source_id)
            return {"source_id": source_id, "run_id": run_id, "status": "completed", "stats": stats}
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            stats = {
                "provider_items": 0, "returned": 0, "candidates": 0, "inserted": 0, "updated": 0,
                "unchanged": 0, "failed": 0, "invalid": 0, "flagged": 0, "rejected": 0, "truncated": 0,
                "documents": 0, "changed_documents": 0, "error_count": 1, "errors": [err[:1000]],
                "track_filter": initial_track_filter, "reconciled": True,
            }
            store.finish_run(conn, run_id, "failed", stats, err)
            store.mark_source_failure(conn, source_id, err)
            return {"source_id": source_id, "run_id": run_id, "status": "failed", "error": err, "stats": stats}
    finally:
        conn.close()


def run_sources(
    db_path: str | Path,
    source_ids: list[str] | None = None,
    *,
    due: bool = False,
    query: str | None = None,
    limit: int = 10,
    institution: str | None = None,
    topic: str | None = None,
    tracks: list[str] | tuple[str, ...] | str | None = None,
    mode: str = "auto",
    trigger: str = "manual",
    http_get=None,
) -> dict[str, Any]:
    ensure_ready(db_path)
    conn = store.connect(db_path)
    try:
        if source_ids:
            ids = []
            for s in source_ids:
                ids.extend([x.strip() for x in s.split(",") if x.strip()])
        elif due:
            ids = store.due_source_ids(conn)
        else:
            ids = [s["id"] for s in store.list_sources(conn) if s.get("enabled")]
    finally:
        conn.close()
    results = []
    for sid in ids:
        try:
            results.append(
                run_source(
                    db_path, sid, query=query, limit=limit, institution=institution,
                    topic=topic, tracks=tracks, mode=mode, trigger=trigger, http_get=http_get,
                )
            )
        except Exception as exc:  # isolation guard even if run_source has a bug
            results.append({"source_id": sid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    return {
        "runs": results,
        "selected_sources": len(ids),
        "due_only": bool(due),
        "completed": sum(1 for r in results if r.get("status") == "completed"),
        "completed_with_errors": sum(1 for r in results if r.get("status") == "completed_with_errors"),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "skipped": sum(1 for r in results if r.get("status") in ("skipped", "disabled")),
    }


def recheck_candidate(db_path: str | Path, candidate_id: int) -> dict[str, Any]:
    """Re-run the candidate's source, then return the candidate to pending review if the run succeeded."""
    conn = store.connect(db_path)
    try:
        cand = store.get_candidate(conn, candidate_id)
        if not cand:
            return {"ok": False, "error": "Candidate not found."}
        if cand.get("review_status") == "approved":
            return {"ok": False, "error": "Approved candidates cannot be rechecked; keep the promoted record stable."}
        source_id = cand["source_id"]
        q = cand.get("name") if cand.get("entity_type") in ("university", "professor", "programme") else None
        cand_track = cand.get("degree_track")
    finally:
        conn.close()
    tracks_arg = cand_track if cand_track in ("masters", "phd") else None
    run = run_source(db_path, source_id, query=q, limit=3, tracks=tracks_arg, trigger="recheck")
    if run.get("status") not in ("completed", "completed_with_errors"):
        return {"ok": False, "error": f"Source recheck run failed: {run.get('error') or run.get('status')}", "run": run}
    action = store.review_action(
        db_path, candidate_id, "recheck", note=f"Source recheck run {run.get('run_id')}: {run.get('status')}"
    )
    return {"ok": action.get("ok", False), "run": run, "action": action}
