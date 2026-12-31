"""SQLite staging store, entity resolution, review workflow and approval promotion."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import http as dhttp
from . import normalize as N
from .countries import canonical_country
from .registry import DEFAULT_SOURCES

VALID_DEGREE_TRACKS = ("masters", "phd", "both", "postdoc", "undergrad", "unknown")
VALID_OPPORTUNITY_STATUSES = ("open", "upcoming", "expired", "undated")
OPPORTUNITY_STATUS_LABELS = {
    "open": "Open",
    "upcoming": "Upcoming",
    "expired": "Expired",
    "undated": "Undated (verify)",
}
DEGREE_TRACK_LABELS = {
    "masters": "MSc / Master's",
    "phd": "PhD / Doctoral",
    "both": "MSc & PhD",
    "postdoc": "Postdoc",
    "undergrad": "Undergraduate",
    "unknown": "Unknown",
}

VALID_ACTIONS = {"approve", "reject", "request_evidence", "mark_duplicate", "merge", "defer", "recheck", "edit"}
STATUS_LABELS = {
    "pending": "Pending review", "needs_review": "Possible match (review)",
    "needs_evidence": "Needs evidence", "approved": "Approved", "rejected": "Rejected",
    "deferred": "Deferred", "duplicate": "Duplicate",
}
ENTITY_LABELS = {
    "university": "Universities", "professor": "Professors", "research_group": "Research groups",
    "programme": "Programmes", "scholarship": "Scholarships", "funding": "Funding announcements",
    "internship": "Internships", "research_position": "Research positions", "research_output": "Research outputs",
}
ENTITY_TYPES = list(ENTITY_LABELS)


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _format_allowed_hosts(raw: Any) -> str:
    if not raw:
        return ""
    hosts = dhttp.normalize_host_allowlist(raw)
    return ",".join(hosts)


def seed_sources(conn: sqlite3.Connection) -> int:
    inserted = 0
    ts = now_iso()
    for s in DEFAULT_SOURCES:
        allow_str = _format_allowed_hosts(s.get("allowed_hosts") or (s.get("config") or {}).get("allowed_hosts"))
        cur = conn.execute("SELECT allowed_hosts, is_custom FROM discovery_sources WHERE id=?", (s["id"],))
        row = cur.fetchone()
        if row is not None:
            if not (row["allowed_hosts"] or "") and not row["is_custom"] and allow_str:
                conn.execute("UPDATE discovery_sources SET allowed_hosts=? WHERE id=?", (allow_str, s["id"]))
            continue
        cfg = dict(s.get("config", {}))
        if allow_str and "allowed_hosts" not in cfg:
            cfg["allowed_hosts"] = allow_str.split(",")
        conn.execute(
            """INSERT INTO discovery_sources
               (id, organization, website, source_type, supported_entities, coverage, official, connector,
                access_requirements, rate_limit, schedule_days, enabled, reliability, api_key_env,
                config_json, allowed_hosts, is_custom, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (s["id"], s["organization"], s["website"], s["source_type"], _dumps(s["supported_entities"]),
             s["coverage"], s["official"], s["connector"], s["access_requirements"], s["rate_limit"],
             s["schedule_days"], s["enabled"], s["reliability"], s["api_key_env"], _dumps(cfg), allow_str, ts, ts),
        )
        inserted += 1
    conn.commit()
    return inserted


def compute_next_due_at(src: dict[str, Any], *, now: datetime | None = None) -> tuple[str | None, bool]:
    """Return (next_due_iso_or_none, is_due) for a discovery source."""
    if not src.get("enabled"):
        return None, False
    ref = now or datetime.now(timezone.utc)
    schedule_seconds = max(0.1, float(src.get("schedule_days") or 7)) * 86400
    last_success = _parse_stamp(src.get("last_success_at"))
    last_failure = _parse_stamp(src.get("last_failure_at"))
    if last_success is None and last_failure is None:
        return None, True
    if last_failure is not None and (last_success is None or last_failure > last_success):
        due_dt = last_failure + timedelta(seconds=min(schedule_seconds, FAILURE_RETRY_SECONDS))
    elif last_success is not None:
        due_dt = last_success + timedelta(seconds=schedule_seconds)
    else:
        return None, True
    is_due = ref >= due_dt
    iso = due_dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return iso, is_due


def list_sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM discovery_sources ORDER BY organization, id").fetchall()
    now_dt = datetime.now(timezone.utc)
    out = []
    for r in rows:
        d = dict(r)
        try:
            cfg = json.loads(d.get("config_json") or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
        d["config"] = cfg
        d["default_query"] = cfg.get("default_query", "")
        d["urls"] = list(cfg.get("urls") or [])
        d["keywords"] = list(cfg.get("keywords") or []) if isinstance(cfg.get("keywords"), list) else (
            [x.strip() for x in str(cfg.get("keywords") or "").split(",") if x.strip()]
        )
        d["country_hint"] = str(cfg.get("country_hint") or "")
        try:
            ents = json.loads(d.get("supported_entities") or "[]")
            d["supported_entities_list"] = [str(e) for e in ents] if isinstance(ents, list) else []
        except Exception:
            d["supported_entities_list"] = []
        next_due, is_due = compute_next_due_at(d, now=now_dt)
        d["next_due_at"] = next_due
        d["is_due"] = is_due
        d["due_label"] = "disabled" if not d.get("enabled") else ("Due now" if is_due else (next_due or "Due now"))
        out.append(d)
    return out


def get_source(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM discovery_sources WHERE id=?", (source_id,)).fetchone()
    return dict(r) if r else None


def add_custom_source(
    conn: sqlite3.Connection,
    *,
    source_id: str,
    organization: str,
    urls: list[str] | str,
    connector: str,
    entity_types: list[str] | str,
    allowed_hosts: list[str] | str = "",
    schedule_days: float = 7.0,
    country_hint: str = "",
    keywords: list[str] | str = "",
    official: int = 0,
    enabled: int = 1,
    coverage: str = "",
    resolve_dns: bool = True,
) -> tuple[bool, str]:
    """Validate and register a custom official_page or rss_feed source."""
    sid = str(source_id or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,48}", sid):
        return False, "Source ID must be 2-49 lowercase letters, digits, '-' or '_'."
    if connector not in ("official_page", "rss_feed"):
        return False, "Custom source connector must be 'official_page' or 'rss_feed'."
    org = str(organization or "").strip()[:200]
    if not org:
        return False, "Organization or source name is required."
    if get_source(conn, sid):
        return False, f"Source ID '{sid}' already exists."
    raw_urls = urls.replace("\n", ",").split(",") if isinstance(urls, str) else list(urls or [])
    clean_urls = [str(u).strip() for u in raw_urls if str(u).strip()]
    if not clean_urls:
        return False, "At least one http/https URL is required."
    if len(clean_urls) > 10:
        return False, "At most 10 URLs are allowed per custom source."
    if isinstance(entity_types, str):
        ents = [x.strip() for x in entity_types.split(",") if x.strip()]
    else:
        ents = [str(x).strip() for x in (entity_types or []) if str(x).strip()]
    valid_custom_ents = {"scholarship", "funding", "internship", "programme", "research_position"}
    ents = [e for e in ents if e in valid_custom_ents]
    if not ents:
        return False, "Select at least one valid opportunity category."
    try:
        allow_tuple = dhttp.normalize_host_allowlist(allowed_hosts) if allowed_hosts else ()
        if not allow_tuple:
            allow_tuple = dhttp.normalize_host_allowlist(
                [urlsplit(u).hostname for u in clean_urls if urlsplit(u).hostname]
            )
        for u in clean_urls:
            dhttp.validate_fetch_url(u, allowed_hosts=allow_tuple, resolve_dns=resolve_dns)
    except dhttp.HttpError as exc:
        return False, f"Invalid URL or allowed_hosts: {exc.body}"
    try:
        days = float(schedule_days)
        if not math.isfinite(days):
            raise ValueError("not finite")
        days = max(0.1, min(365.0, days))
    except (TypeError, ValueError):
        return False, "Schedule days must be a valid finite number."
    kw_list = (
        [x.strip() for x in keywords.split(",") if x.strip()]
        if isinstance(keywords, str)
        else [str(x).strip() for x in (keywords or []) if str(x).strip()]
    )
    country = canonical_country(country_hint) if country_hint else ""
    cfg: dict[str, Any] = {
        "urls": clean_urls,
        "entity_types": ents,
        "allowed_hosts": list(allow_tuple),
        "respect_robots": True,
        "organization": org,
        "official": bool(official),
    }
    if kw_list:
        cfg["keywords"] = kw_list
    if country:
        cfg["country_hint"] = country
    ts = now_iso()
    allow_str = ",".join(allow_tuple)
    stype = "custom_rss_feed" if connector == "rss_feed" else "custom_official_page"
    cov = (coverage or f"Custom {connector} source ({len(clean_urls)} URL(s))")[:300]
    conn.execute(
        """INSERT INTO discovery_sources
           (id, organization, website, source_type, supported_entities, coverage, official, connector,
            access_requirements, rate_limit, schedule_days, enabled, reliability, api_key_env,
            config_json, allowed_hosts, is_custom, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
        (
            sid, org, clean_urls[0][:500], stype, _dumps(ents), cov, 1 if official else 0, connector,
            "User-configured public URL/feed; respects robots.txt and allowed_hosts",
            "Low volume; conditional GET + bounded retries",
            days, 1 if enabled else 0, "custom", "", _dumps(cfg), allow_str, ts, ts,
        ),
    )
    conn.commit()
    return True, f"Added custom source '{sid}'."


def delete_custom_source(conn: sqlite3.Connection, source_id: str) -> tuple[bool, str]:
    """Delete a custom discovery source and reconcile surviving duplicate references.

    Invariant: no surviving candidate may remain ``review_status='duplicate'``
    with a cleared ``duplicate_of`` and no ``matched_entity_id``. Such rows are
    reopened as ``needs_review`` (with ``match_confidence='new'`` and an audit
    history entry) so reviewers can re-evaluate them.
    """
    use_savepoint = conn.in_transaction
    sp_name = "sp_delete_custom_source"
    if use_savepoint:
        conn.execute(f"SAVEPOINT {sp_name}")
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        src = get_source(conn, source_id)
        if not src:
            if use_savepoint:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.rollback()
            return False, "Source not found."
        if not src.get("is_custom"):
            if use_savepoint:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            else:
                conn.rollback()
            return False, "Built-in registry sources cannot be deleted; disable the source instead."

        ts = now_iso()
        affected = conn.execute(
            """SELECT id, review_status, match_confidence, matched_entity_id
               FROM discovery_candidates
               WHERE source_id != ?
                 AND duplicate_of IN (SELECT id FROM discovery_candidates WHERE source_id=?)""",
            (source_id, source_id),
        ).fetchall()
        for row in affected:
            cid = int(row["id"])
            old_status = row["review_status"]
            has_entity = bool(row["matched_entity_id"])
            if old_status == "duplicate" and not has_entity:
                conn.execute(
                    """UPDATE discovery_candidates
                       SET duplicate_of=NULL, review_status='needs_review', match_confidence='new',
                           match_reason=?, updated_at=?
                       WHERE id=?""",
                    ("Prior duplicate target source was removed; re-review required.", ts, cid),
                )
                conn.execute(
                    """INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at)
                       VALUES (?, 'recheck', ?, 'needs_review', ?, 'system', ?)""",
                    (cid, old_status, f"Reopened: duplicate target custom source '{source_id}' was deleted.", ts),
                )
            elif not has_entity and row["match_confidence"] in ("possible", "confident"):
                conn.execute(
                    """UPDATE discovery_candidates
                       SET duplicate_of=NULL, match_confidence='new', match_reason=?, updated_at=?
                       WHERE id=?""",
                    ("Prior duplicate target source was removed; re-review required.", ts, cid),
                )
                conn.execute(
                    """INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at)
                       VALUES (?, 'recheck', ?, ?, ?, 'system', ?)""",
                    (cid, old_status, old_status, f"Cleared duplicate pointer: custom source '{source_id}' was deleted.", ts),
                )
            else:
                conn.execute(
                    "UPDATE discovery_candidates SET duplicate_of=NULL, updated_at=? WHERE id=?",
                    (ts, cid),
                )

        conn.execute(
            "DELETE FROM discovery_claims WHERE candidate_id IN "
            "(SELECT id FROM discovery_candidates WHERE source_id=?)",
            (source_id,),
        )
        conn.execute(
            "DELETE FROM discovery_review_history WHERE candidate_id IN "
            "(SELECT id FROM discovery_candidates WHERE source_id=?)",
            (source_id,),
        )
        conn.execute("DELETE FROM discovery_candidates WHERE source_id=?", (source_id,))
        conn.execute("DELETE FROM discovery_source_documents WHERE source_id=?", (source_id,))
        conn.execute("DELETE FROM discovery_runs WHERE source_id=?", (source_id,))
        escaped_sid = source_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conn.execute(
            "DELETE FROM discovery_settings WHERE key LIKE ? ESCAPE '\\'",
            (f"doc_cache_fp:{escaped_sid}:%",),
        )
        conn.execute("DELETE FROM discovery_sources WHERE id=? AND is_custom=1", (source_id,))
        if use_savepoint:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.commit()
    except Exception:
        if use_savepoint:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        else:
            conn.rollback()
        raise
    return True, f"Deleted custom source '{source_id}'."


def update_source(
    conn: sqlite3.Connection,
    source_id: str,
    *,
    enabled: int | None = None,
    schedule_days: float | None = None,
    default_query: str | None = None,
    allowed_hosts: str | list[str] | None = None,
    urls: str | list[str] | None = None,
    keywords: str | list[str] | None = None,
    country_hint: str | None = None,
) -> bool:
    src = get_source(conn, source_id)
    if not src:
        return False
    sets, params = [], []
    if enabled is not None:
        sets.append("enabled=?"); params.append(1 if enabled else 0)
    if schedule_days is not None:
        days_val = float(schedule_days)
        if not math.isfinite(days_val):
            raise ValueError("schedule_days must be a finite number.")
        sets.append("schedule_days=?"); params.append(max(0.1, min(365.0, days_val)))
    try:
        cfg = json.loads(src.get("config_json") or "{}")
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    cfg_dirty = False
    if default_query is not None:
        cfg["default_query"] = default_query.strip()
        cfg_dirty = True
    eff_allow: tuple[str, ...] | None = None
    if allowed_hosts is not None:
        eff_allow = dhttp.normalize_host_allowlist(allowed_hosts)
        if src.get("connector") in ("official_page", "rss_feed") and not eff_allow:
            raise ValueError("allowed_hosts cannot be empty for official_page or rss_feed sources.")
        cfg["allowed_hosts"] = list(eff_allow)
        sets.append("allowed_hosts=?"); params.append(",".join(eff_allow))
        cfg_dirty = True
    else:
        existing_allow = src.get("allowed_hosts") or cfg.get("allowed_hosts") or ""
        if existing_allow:
            eff_allow = dhttp.normalize_host_allowlist(existing_allow)
    if urls is not None and src.get("connector") in ("official_page", "rss_feed"):
        raw_u = urls.replace("\n", ",").split(",") if isinstance(urls, str) else list(urls)
        clean_u = [str(u).strip() for u in raw_u if str(u).strip()]
        if not clean_u:
            raise ValueError("At least one http/https URL is required.")
        if len(clean_u) > 10:
            raise ValueError("At most 10 URLs are allowed per source.")
        for u in clean_u:
            if src.get("connector") in ("official_page", "rss_feed") and not eff_allow:
                eff_allow = dhttp.normalize_host_allowlist(
                    [urlsplit(x).hostname for x in clean_u if urlsplit(x).hostname]
                )
            dhttp.validate_fetch_url(u, allowed_hosts=eff_allow, resolve_dns=True)
        cfg["urls"] = clean_u
        cfg_dirty = True
    if keywords is not None:
        kw_list = (
            [x.strip() for x in keywords.split(",") if x.strip()]
            if isinstance(keywords, str)
            else [str(x).strip() for x in keywords if str(x).strip()]
        )
        cfg["keywords"] = kw_list
        cfg_dirty = True
    if country_hint is not None:
        cfg["country_hint"] = canonical_country(country_hint) if country_hint.strip() else ""
        cfg_dirty = True
    if cfg_dirty:
        sets.append("config_json=?"); params.append(_dumps(cfg))
    if not sets:
        return True
    sets.append("updated_at=?"); params.append(now_iso()); params.append(source_id)
    conn.execute(f"UPDATE discovery_sources SET {', '.join(sets)} WHERE id=?", params)
    conn.commit()
    return True


FAILURE_RETRY_SECONDS = 6 * 3600


def _parse_stamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def due_source_ids(conn: sqlite3.Connection) -> list[str]:
    """Return enabled sources that are due.

    Failures retry after a bounded backoff (6 hours, or the schedule if shorter) instead
    of waiting for the full collection interval. A full success uses schedule_days.
    """
    now = datetime.now(timezone.utc)
    out = []
    for src in list_sources(conn):
        if not src.get("enabled"):
            continue
        schedule_seconds = float(src.get("schedule_days") or 7) * 86400
        last_success = _parse_stamp(src.get("last_success_at"))
        last_failure = _parse_stamp(src.get("last_failure_at"))
        if last_success is None and last_failure is None:
            out.append(src["id"]); continue
        if last_failure is not None and (last_success is None or last_failure > last_success):
            if (now - last_failure).total_seconds() >= min(schedule_seconds, FAILURE_RETRY_SECONDS):
                out.append(src["id"])
        elif last_success is not None:
            if (now - last_success).total_seconds() >= schedule_seconds:
                out.append(src["id"])
        else:
            out.append(src["id"])
    return out


# --- runs -------------------------------------------------------------------

def start_run(conn: sqlite3.Connection, source_id: str, connector: str, query: str, trigger: str,
              track_filter: str = "both") -> int:
    tf = track_filter if track_filter in ("masters", "phd", "both") else "both"
    cur = conn.execute(
        "INSERT INTO discovery_runs(source_id, connector, query, trigger, started_at, status, track_filter) VALUES (?,?,?,?,?, 'running', ?)",
        (source_id, connector, query, trigger, now_iso(), tf),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, stats: dict, error: str = "") -> None:
    conn.execute(
        "UPDATE discovery_runs SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
        (now_iso(), status, _dumps(stats), (error or "")[:2000], run_id),
    )
    conn.commit()


def try_start_run(conn: sqlite3.Connection, source_id: str, connector: str, query: str, trigger: str,
                  lock_minutes: int = 30, track_filter: str = "both") -> int | None:
    """Atomically claim a run slot. Returns None when a recent run is already running."""
    tf = track_filter if track_filter in ("masters", "phd", "both") else "both"
    try:
        conn.execute("BEGIN IMMEDIATE")
        if recent_running(conn, source_id, lock_minutes):
            conn.rollback()
            return None
        cur = conn.execute(
            "INSERT INTO discovery_runs(source_id, connector, query, trigger, started_at, status, track_filter) VALUES (?,?,?,?,?, 'running', ?)",
            (source_id, connector, query, trigger, now_iso(), tf),
        )
        run_id = int(cur.lastrowid)
        conn.commit()
        return run_id
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return None
        raise


def update_run_query(conn: sqlite3.Connection, run_id: int, query: str) -> None:
    conn.execute("UPDATE discovery_runs SET query=? WHERE id=?", (query, run_id))
    conn.commit()


def recent_running(conn: sqlite3.Connection, source_id: str, minutes: int = 30) -> bool:
    r = conn.execute(
        "SELECT started_at FROM discovery_runs WHERE source_id=? AND status='running' ORDER BY id DESC LIMIT 1",
        (source_id,),
    ).fetchone()
    if not r or not r["started_at"]:
        return False
    try:
        dt = datetime.fromisoformat(r["started_at"].replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).total_seconds() < minutes * 60
    except Exception:
        return False


def recent_runs(conn: sqlite3.Connection, limit: int = 30, source_id: str | None = None) -> list[dict[str, Any]]:
    if source_id:
        rows = conn.execute("SELECT * FROM discovery_runs WHERE source_id=? ORDER BY id DESC LIMIT ?", (source_id, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM discovery_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["stats"] = json.loads(d.get("stats_json") or "{}")
        except Exception:
            d["stats"] = {}
        out.append(d)
    return out


def mark_source_success(conn: sqlite3.Connection, source_id: str) -> None:
    conn.execute("UPDATE discovery_sources SET last_success_at=?, last_error=NULL, updated_at=? WHERE id=?",
                 (now_iso(), now_iso(), source_id)); conn.commit()


def mark_source_failure(conn: sqlite3.Connection, source_id: str, error: str) -> None:
    conn.execute("UPDATE discovery_sources SET last_failure_at=?, last_error=?, updated_at=? WHERE id=?",
                 (now_iso(), (error or "")[:1000], now_iso(), source_id)); conn.commit()


def mark_source_partial(conn: sqlite3.Connection, source_id: str, error: str) -> None:
    """Record a partial collection: keep last_error and a failure stamp so it retries, but do not claim full success."""
    conn.execute("UPDATE discovery_sources SET last_failure_at=?, last_error=?, updated_at=? WHERE id=?",
                 (now_iso(), (error or "")[:1000], now_iso(), source_id)); conn.commit()


# --- source document cache (ETag/Last-Modified/hash) -----------------------

def document_cache(conn: sqlite3.Connection, source_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """SELECT d.* FROM discovery_source_documents d
           JOIN (SELECT url, MAX(id) AS mid FROM discovery_source_documents WHERE source_id=? GROUP BY url) x
             ON d.id = x.mid""", (source_id,)).fetchall()
    return {r["url"]: dict(r) for r in rows}


def get_cache_fingerprint(conn: sqlite3.Connection, source_id: str, url: str) -> str:
    return get_setting(conn, f"doc_cache_fp:{source_id}:{url}", "")


def set_cache_fingerprint(conn: sqlite3.Connection, source_id: str, url: str, fp: str) -> None:
    set_setting(conn, f"doc_cache_fp:{source_id}:{url}", fp)


def record_document(conn: sqlite3.Connection, source_id: str, doc: dict[str, Any]) -> None:
    prev = conn.execute(
        "SELECT id, etag, last_modified, content_hash, content_type FROM discovery_source_documents WHERE source_id=? AND url=? ORDER BY id DESC LIMIT 1",
        (source_id, doc.get("url")),
    ).fetchone()
    if doc.get("status_code") == 304:
        # Insert a separate 304 check row instead of mutating fetched_at on the prior changed=1 row.
        conn.execute(
            """INSERT INTO discovery_source_documents
               (source_id, url, fetched_at, etag, last_modified, content_hash, status_code, content_type, excerpt, changed)
               VALUES (?,?,?,?,?,?,?,?,?,0)""",
            (source_id, doc.get("url"), now_iso(),
             doc.get("etag") if doc.get("etag") is not None else (prev["etag"] if prev else None),
             doc.get("last_modified") if doc.get("last_modified") is not None else (prev["last_modified"] if prev else None),
             prev["content_hash"] if prev else None,
             304,
             doc.get("content_type") or (prev["content_type"] if prev else "text/html"),
             ""),
        )
        conn.commit()
        return
    changed = 1
    if prev and prev["content_hash"] and doc.get("content_hash") == prev["content_hash"]:
        changed = 0
    conn.execute(
        """INSERT INTO discovery_source_documents
           (source_id, url, fetched_at, etag, last_modified, content_hash, status_code, content_type, excerpt, changed)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (source_id, doc.get("url"), now_iso(), doc.get("etag"), doc.get("last_modified"),
         doc.get("content_hash"), doc.get("status_code"), doc.get("content_type"), (doc.get("excerpt") or "")[:4000], changed),
    )
    conn.commit()


# --- entity resolution ------------------------------------------------------

def _existing_university_names(conn: sqlite3.Connection) -> dict[str, str]:
    names: dict[str, str] = {}
    for table, col in (("university_programs", "university"), ("professors", "university")):
        for r in conn.execute(f"SELECT DISTINCT {col} AS n FROM {table} WHERE {col} IS NOT NULL AND {col} != ''"):
            n = r["n"]
            names.setdefault(N.norm_name(n), n)
    return names


def _professor_payload_orcid(cand: dict[str, Any]) -> str:
    payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else {}
    return N.normalize_orcid(payload.get("orcid") or payload.get("orcid_id") or payload.get("ORCID"))


def _find_professor_match(conn: sqlite3.Connection, name: str, university: str, orcid: str,
                          url: str) -> tuple[str, str, str] | None:
    """Compare against professors using canonical ORCID, homepage, then normalized name."""
    rows = conn.execute("SELECT id, professor, university, orcid, homepage FROM professors").fetchall()
    if orcid:
        for r in rows:
            if N.normalize_orcid(r["orcid"]) == orcid:
                return "confident", r["id"], f"exact ORCID match with existing professor {r['professor']}"
    if url:
        u = url.strip().rstrip("/").lower()
        for r in rows:
            if (r["homepage"] or "").strip().rstrip("/").lower() == u:
                existing_orcid = N.normalize_orcid(r["orcid"])
                if orcid and existing_orcid and existing_orcid != orcid:
                    continue
                return "confident", r["id"], f"exact homepage URL match with existing professor {r['professor']}"
    nn = N.norm_name(name)
    if nn:
        uni = N.norm_name(university or "")
        fallback: tuple[str, str, str] | None = None
        for r in rows:
            if N.norm_name(r["professor"]) != nn:
                continue
            if uni and N.norm_name(r["university"]) == uni:
                return "possible", r["id"], "same name AND same university — possible match; confirm identity before merging"
            if fallback is None:
                if uni:
                    fallback = ("possible", r["id"], "same name, different university — do not merge without ORCID or profile evidence")
                else:
                    fallback = ("possible", r["id"], "same name only — identity not confirmed; never merge on name alone")
        if fallback is not None:
            return fallback
    return None


def _conflicting_professor(conn: sqlite3.Connection, name: str, orcid: str) -> sqlite3.Row | None:
    if not orcid:
        return None
    nn = N.norm_name(name)
    if not nn:
        return None
    for r in conn.execute("SELECT id, professor, university, orcid FROM professors WHERE orcid IS NOT NULL AND orcid != ''"):
        other = N.normalize_orcid(r["orcid"])
        if N.norm_name(r["professor"]) == nn and other and other != orcid:
            return r
    return None


def _normalize_doi(value: Any) -> str:
    s = str(value or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    return s


_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref"}


def _norm_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        if sp.scheme.lower() in ("http", "https") and sp.hostname:
            scheme = sp.scheme.lower()
            host = sp.hostname.lower().rstrip(".")
            port = sp.port
            netloc = host if (port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443)) else f"{host}:{port}"
            path = sp.path.rstrip("/") or "/"
            pairs = [
                (k, v) for k, v in parse_qsl(sp.query, keep_blank_values=False)
                if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
            ]
            query = urlencode(sorted(pairs))
            return urlunsplit((scheme, netloc, path, query, "")).rstrip("/")
    except ValueError:
        pass
    return raw.rstrip("/").lower()


def _norm_openalex_id(value: Any) -> str:
    raw = str(value or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if not raw:
        return ""
    tok = raw.rsplit("/", 1)[-1].upper()
    if tok in ("OPENALEX.ORG", "API.OPENALEX.ORG", ""):
        return ""
    return tok


def _norm_ror_id(value: Any) -> str:
    raw = str(value or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if not raw:
        return ""
    tok = raw.rsplit("/", 1)[-1].lower()
    if tok in ("ror.org", "api.ror.org", ""):
        return ""
    return tok


def _norm_s2_id(value: Any) -> str:
    return str(value or "").strip()


def _safe_load_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw or "{}")
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def build_dedup_index(conn: sqlite3.Connection) -> dict[str, Any]:
    """Preload normalized lookup maps for batch resolve_duplicate() calls."""
    prof_rows = conn.execute("SELECT id, professor, university, orcid, homepage FROM professors").fetchall()
    prof_by_orcid: dict[str, sqlite3.Row] = {}
    prof_by_homepage: dict[str, list[sqlite3.Row]] = {}
    prof_by_name: dict[str, list[sqlite3.Row]] = {}
    for r in prof_rows:
        ro = N.normalize_orcid(r["orcid"])
        if ro:
            prof_by_orcid.setdefault(ro, r)
        hp = (r["homepage"] or "").strip().rstrip("/").lower()
        if hp:
            prof_by_homepage.setdefault(hp, []).append(r)
        nn = N.norm_name(r["professor"] or "")
        if nn:
            prof_by_name.setdefault(nn, []).append(r)

    uni_names = _existing_university_names(conn)
    cands_by_dedup: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_orcid: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_oa: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_s2: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_url: dict[tuple[str, str], list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_ror: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    cands_by_doi: dict[str, list[tuple[str, str, str, dict[str, Any]]]] = {}
    for r in conn.execute("SELECT id, source_id, entity_type, external_id, dedup_key, payload_json, url FROM discovery_candidates ORDER BY id"):
        p = _safe_load_dict(r["payload_json"])
        entry = (r["source_id"], r["entity_type"], r["external_id"] or "", {"id": r["id"], "source_id": r["source_id"], "entity_type": r["entity_type"], "payload_json": r["payload_json"], "url": r["url"], "payload": p})
        if r["dedup_key"]:
            cands_by_dedup.setdefault(r["dedup_key"], []).append(entry)
        et = r["entity_type"]
        if et == "professor":
            ro = N.normalize_orcid(p.get("orcid") or p.get("orcid_id") or p.get("ORCID"))
            if not ro and "orcid.org/" in (r["url"] or "").lower():
                ro = N.normalize_orcid(r["url"])
            if ro:
                cands_by_orcid.setdefault(ro, []).append(entry)
            oa = _norm_openalex_id(p.get("openalex_id"))
            if oa:
                cands_by_oa.setdefault(oa, []).append(entry)
            s2 = _norm_s2_id(p.get("semantic_scholar_id"))
            if s2:
                cands_by_s2.setdefault(s2, []).append(entry)
            un = _norm_url(r["url"])
            if un:
                cands_by_url.setdefault((et, un), []).append(entry)
        elif et == "university":
            rr = _norm_ror_id(p.get("ror_id"))
            oa = _norm_openalex_id(p.get("openalex_id"))
            if rr:
                cands_by_ror.setdefault(rr, []).append(entry)
            if oa:
                cands_by_oa.setdefault(oa, []).append(entry)
        elif et == "research_output":
            d = _normalize_doi(p.get("doi"))
            if d:
                cands_by_doi.setdefault(d, []).append(entry)
        elif et in ("scholarship", "funding", "internship", "research_position"):
            un = _norm_url(r["url"])
            if un:
                cands_by_url.setdefault((et, un), []).append(entry)
    return {
        "prof_by_orcid": prof_by_orcid,
        "prof_by_homepage": prof_by_homepage,
        "prof_by_name": prof_by_name,
        "uni_names": uni_names,
        "cands_by_dedup": cands_by_dedup,
        "cands_by_orcid": cands_by_orcid,
        "cands_by_oa": cands_by_oa,
        "cands_by_s2": cands_by_s2,
        "cands_by_url": cands_by_url,
        "cands_by_ror": cands_by_ror,
        "cands_by_doi": cands_by_doi,
    }


def update_dedup_index(conn: sqlite3.Connection, dedup_index: dict[str, Any], candidate_id: int) -> None:
    """Incrementally add a newly staged candidate to an in-memory batch dedup_index."""
    row = conn.execute(
        "SELECT id, source_id, entity_type, external_id, dedup_key, payload_json, url "
        "FROM discovery_candidates WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if row is None:
        return
    p = _safe_load_dict(row["payload_json"])
    rec = {
        "id": row["id"], "source_id": row["source_id"], "entity_type": row["entity_type"],
        "external_id": row["external_id"], "payload_json": row["payload_json"],
        "payload": p, "url": row["url"] or "",
    }
    s_i = row["source_id"] or ""
    e_i = row["entity_type"] or ""
    x_i = str(row["external_id"] or "")
    entry = (s_i, e_i, x_i, rec)
    if row["dedup_key"]:
        dedup_index["cands_by_dedup"].setdefault(row["dedup_key"], []).append(entry)
    if e_i == "professor":
        orcid = N.normalize_orcid(p.get("orcid") or p.get("orcid_id") or p.get("ORCID"))
        if not orcid and "orcid.org/" in (row["url"] or "").lower():
            orcid = N.normalize_orcid(row["url"])
        if orcid:
            dedup_index["cands_by_orcid"].setdefault(orcid, []).append(entry)
        oa_id = _norm_openalex_id(p.get("openalex_id"))
        if oa_id:
            dedup_index["cands_by_oa"].setdefault(oa_id, []).append(entry)
        s2_id = _norm_s2_id(p.get("semantic_scholar_id"))
        if s2_id:
            dedup_index["cands_by_s2"].setdefault(s2_id, []).append(entry)
        un = _norm_url(row["url"])
        if un:
            dedup_index["cands_by_url"].setdefault((e_i, un), []).append(entry)
    elif e_i == "university":
        ror_id = _norm_ror_id(p.get("ror_id"))
        oa_id = _norm_openalex_id(p.get("openalex_id"))
        if ror_id:
            dedup_index["cands_by_ror"].setdefault(ror_id, []).append(entry)
        if oa_id:
            dedup_index["cands_by_oa"].setdefault(oa_id, []).append(entry)
    elif e_i == "research_output":
        doi = _normalize_doi(p.get("doi"))
        if doi:
            dedup_index["cands_by_doi"].setdefault(doi, []).append(entry)
    elif e_i in ("scholarship", "funding", "internship", "research_position"):
        un = _norm_url(row["url"])
        if un:
            dedup_index["cands_by_url"].setdefault((e_i, un), []).append(entry)


def _find_cross_source_candidate(conn: sqlite3.Connection, cand: dict[str, Any], source_id: str,
                                 et: str, dedup_key: str, orcid: str,
                                 dedup_index: dict[str, Any] | None = None) -> Any | None:
    ext = str(cand.get("external_id") or "")
    payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else {}
    ror_id = _norm_ror_id(payload.get("ror_id"))
    oa_id = _norm_openalex_id(payload.get("openalex_id"))
    s2_id = _norm_s2_id(payload.get("semantic_scholar_id"))
    doi = _normalize_doi(payload.get("doi"))
    url_norm = _norm_url(cand.get("url"))

    if dedup_index is not None:
        existing_cand = None
        for s_i, e_i, x_i, rec in dedup_index["cands_by_dedup"].get(dedup_key, []):
            if not (s_i == source_id and e_i == et and x_i == ext):
                existing_cand = rec
                break
        if existing_cand and orcid:
            other_p = existing_cand.get("payload") or _safe_load_dict(existing_cand.get("payload_json"))
            other_orcid = N.normalize_orcid(other_p.get("orcid") or other_p.get("orcid_id") or other_p.get("ORCID"))
            if not other_orcid and "orcid.org/" in (existing_cand.get("url") or "").lower():
                other_orcid = N.normalize_orcid(existing_cand["url"])
            if other_orcid and other_orcid != orcid:
                existing_cand = None
        if existing_cand is not None:
            return existing_cand
        if not any((orcid, ror_id, oa_id, s2_id, doi, url_norm)):
            return None
        if et == "professor":
            buckets = []
            if orcid:
                buckets.append(dedup_index["cands_by_orcid"].get(orcid, []))
            if oa_id:
                buckets.append(dedup_index["cands_by_oa"].get(oa_id, []))
            if s2_id:
                buckets.append(dedup_index["cands_by_s2"].get(s2_id, []))
            if url_norm:
                buckets.append(dedup_index["cands_by_url"].get((et, url_norm), []))
            for bucket in buckets:
                for s_i, e_i, x_i, rec in bucket:
                    if e_i != et or (s_i == source_id and e_i == et and x_i == ext):
                        continue
                    p = rec["payload"]
                    ro = N.normalize_orcid(p.get("orcid") or p.get("orcid_id") or p.get("ORCID"))
                    if not ro and "orcid.org/" in (rec.get("url") or "").lower():
                        ro = N.normalize_orcid(rec["url"])
                    if orcid and ro and ro != orcid:
                        continue
                    return rec
            return None
        if et == "university":
            for key_name, key_val in (("cands_by_ror", ror_id), ("cands_by_oa", oa_id)):
                if not key_val:
                    continue
                for s_i, e_i, x_i, rec in dedup_index[key_name].get(key_val, []):
                    if e_i == et and not (s_i == source_id and e_i == et and x_i == ext):
                        return rec
            return None
        if et == "research_output" and doi:
            for s_i, e_i, x_i, rec in dedup_index["cands_by_doi"].get(doi, []):
                if e_i == et and not (s_i == source_id and e_i == et and x_i == ext):
                    return rec
            return None
        if et in ("scholarship", "funding", "internship", "research_position") and url_norm:
            for s_i, e_i, x_i, rec in dedup_index["cands_by_url"].get((et, url_norm), []):
                if e_i == et and not (s_i == source_id and e_i == et and x_i == ext):
                    return rec
            return None
        return None

    existing_cand = conn.execute(
        "SELECT id, source_id, payload_json, url FROM discovery_candidates WHERE dedup_key=? AND NOT (source_id=? AND entity_type=? AND external_id=?) ORDER BY id LIMIT 1",
        (dedup_key, source_id, et, ext),
    ).fetchone()
    if existing_cand and orcid:
        other_payload = _safe_load_dict(existing_cand["payload_json"])
        other_orcid = N.normalize_orcid(other_payload.get("orcid") or other_payload.get("orcid_id") or other_payload.get("ORCID"))
        if not other_orcid and "orcid.org/" in (existing_cand["url"] or "").lower():
            other_orcid = N.normalize_orcid(existing_cand["url"])
        if other_orcid and other_orcid != orcid:
            existing_cand = None  # conflicting stable IDs are not cross-source duplicates
    if existing_cand is not None:
        return existing_cand

    if not any((orcid, ror_id, oa_id, s2_id, doi, url_norm)):
        return None
    # Match semantic precedence identically to build_dedup_index() (ORCID > OpenAlex > S2 > URL; ROR > OpenAlex).
    rows = conn.execute(
        "SELECT id, source_id, entity_type, payload_json, url FROM discovery_candidates "
        "WHERE entity_type=? AND NOT (source_id=? AND entity_type=? AND COALESCE(external_id,'')=?) ORDER BY id",
        (et, source_id, et, ext),
    ).fetchall()
    parsed_rows = [(r, _safe_load_dict(r["payload_json"])) for r in rows]
    if et == "professor":
        best_oa = best_s2 = best_url = None
        for r, p in parsed_rows:
            ro = N.normalize_orcid(p.get("orcid") or p.get("orcid_id") or p.get("ORCID"))
            if not ro and "orcid.org/" in (r["url"] or "").lower():
                ro = N.normalize_orcid(r["url"])
            if orcid and ro and ro != orcid:
                continue  # conflicting ORCIDs are never the same person
            if orcid and ro and ro == orcid:
                return r
            if best_oa is None and oa_id and _norm_openalex_id(p.get("openalex_id")) == oa_id:
                best_oa = r
            if best_s2 is None and s2_id and _norm_s2_id(p.get("semantic_scholar_id")) == s2_id:
                best_s2 = r
            if best_url is None and url_norm and url_norm == _norm_url(r["url"]):
                best_url = r
        return best_oa or best_s2 or best_url
    if et == "university":
        best_oa = None
        for r, p in parsed_rows:
            r_ror = _norm_ror_id(p.get("ror_id"))
            r_oa = _norm_openalex_id(p.get("openalex_id"))
            if ror_id and r_ror and ror_id == r_ror:
                return r
            if best_oa is None and oa_id and r_oa and oa_id == r_oa:
                best_oa = r
        return best_oa
    if et == "research_output" and doi:
        for r, p in parsed_rows:
            if _normalize_doi(p.get("doi")) == doi:
                return r
    if et in ("scholarship", "funding", "internship", "research_position") and url_norm:
        for r, _p in parsed_rows:
            if _norm_url(r["url"]) == url_norm:
                return r
    return None


def resolve_duplicate(conn: sqlite3.Connection, cand: dict[str, Any], source_id: str,
                      *, dedup_index: dict[str, Any] | None = None) -> dict[str, Any]:
    et = cand["entity_type"]
    payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else {}
    name = cand.get("name") or ""; nn = N.norm_name(name)
    url = (cand.get("url") or "").strip().rstrip("/")
    orcid = N.normalize_orcid(payload.get("orcid") or payload.get("orcid_id") or payload.get("ORCID"))
    if not orcid and "orcid.org/" in url.lower():
        orcid = N.normalize_orcid(url)
    result: dict[str, Any] = {"match_confidence": "new", "matched_entity_type": None, "matched_entity_id": None,
                              "match_reason": "no existing match found", "duplicate_of": None}
    dedup_key = hashlib.sha1(f"{et}|{nn}|{N.norm_name(cand.get('university') or cand.get('organization') or '')}".encode()).hexdigest()
    existing_cand = _find_cross_source_candidate(conn, cand, source_id, et, dedup_key, orcid, dedup_index=dedup_index)

    def set_match(conf: str, mtype: str | None, mid: str | None, reason: str):
        result.update(match_confidence=conf, matched_entity_type=mtype, matched_entity_id=mid, match_reason=reason)

    if et == "university":
        names = dedup_index["uni_names"] if dedup_index is not None else _existing_university_names(conn)
        aliases = [N.norm_name(a) for a in (payload.get("aliases") or []) if a]
        ror_id = _norm_ror_id(payload.get("ror_id"))
        oa_id = _norm_openalex_id(payload.get("openalex_id"))
        if ror_id or oa_id:
            note_rows = conn.execute(
                "SELECT id, university, notes FROM university_programs WHERE json_valid(notes) ORDER BY id"
            ).fetchall()
            if ror_id:
                for nr in note_rows:
                    nd = _safe_load_dict(nr["notes"])
                    if _norm_ror_id(nd.get("ror_id")) == ror_id:
                        set_match("confident", "university", nr["university"], f"ROR ID {ror_id} matches existing university '{nr['university']}'")
                        break
            if result["match_confidence"] == "new" and oa_id:
                for nr in note_rows:
                    nd = _safe_load_dict(nr["notes"])
                    if _norm_openalex_id(nd.get("openalex_id")) == oa_id:
                        set_match("confident", "university", nr["university"], f"OpenAlex ID {oa_id} matches existing university '{nr['university']}'")
                        break
        if result["match_confidence"] == "new":
            if nn in names:
                set_match("confident", "university", names[nn], "normalized name matches existing Academiq university")
            else:
                alias_hit = next((names[a] for a in aliases if a in names), None)
                if alias_hit:
                    set_match("confident", "university", alias_hit, f"ROR alias matches existing university '{alias_hit}'")
                else:
                    for k, display in names.items():
                        if len(nn) >= 4 and len(k) >= 4 and (
                            re.search(rf"\b{re.escape(nn)}\b", k)
                            or re.search(rf"\b{re.escape(k)}\b", nn)
                        ):
                            set_match("possible", "university", display, f"name variant of existing university '{display}' — review before merge")
                            break
    elif et == "professor":
        if dedup_index is not None:
            match = None
            if orcid and orcid in dedup_index["prof_by_orcid"]:
                r = dedup_index["prof_by_orcid"][orcid]
                match = ("confident", r["id"], f"exact ORCID match with existing professor {r['professor']}")
            if match is None and url:
                u = url.strip().rstrip("/").lower()
                for r in dedup_index["prof_by_homepage"].get(u, []):
                    existing_orcid = N.normalize_orcid(r["orcid"])
                    if orcid and existing_orcid and existing_orcid != orcid:
                        continue
                    match = ("confident", r["id"], f"exact homepage URL match with existing professor {r['professor']}")
                    break
            if match is None and nn:
                uni = N.norm_name(cand.get("university") or "")
                fallback = None
                for r in dedup_index["prof_by_name"].get(nn, []):
                    if uni and N.norm_name(r["university"]) == uni:
                        match = ("possible", r["id"], "same name AND same university — possible match; confirm identity before merging")
                        break
                    if fallback is None:
                        fallback = (
                            "possible", r["id"],
                            "same name, different university — do not merge without ORCID or profile evidence"
                            if uni else "same name only — identity not confirmed; never merge on name alone",
                        )
                if match is None:
                    match = fallback
            conflict = None
            if orcid and nn:
                for r in dedup_index["prof_by_name"].get(nn, []):
                    other = N.normalize_orcid(r["orcid"])
                    if other and other != orcid:
                        conflict = r
                        break
        else:
            match = _find_professor_match(conn, name, cand.get("university") or "", orcid, url)
            conflict = None if (match and match[0] == "confident") else _conflicting_professor(conn, name, orcid)
        if match and match[0] == "confident":
            set_match("confident", "professor", match[1], match[2])
        elif conflict is not None:
            set_match("possible", "professor", conflict["id"],
                      f"conflicting ORCID for same name: candidate {orcid} vs existing {N.normalize_orcid(conflict['orcid'])} — review identity before merging")
        elif match:
            set_match(match[0], "professor", match[1], match[2])
    elif et in ("programme", "research_group"):
        if url:
            r = conn.execute("SELECT id, university FROM university_programs WHERE LOWER(COALESCE(department_url,''))=LOWER(?) LIMIT 1", (url,)).fetchone()
            if r:
                set_match("confident", "programme", r["id"], "exact URL match with existing university_program")
        if result["match_confidence"] == "new":
            uni = N.norm_name(cand.get("university") or cand.get("organization") or "")
            for r in conn.execute("SELECT id, program_name, university FROM university_programs WHERE program_name IS NOT NULL AND program_name != ''"):
                if N.norm_name(r["program_name"]) == nn and (not uni or N.norm_name(r["university"] or "") == uni):
                    set_match("possible", "programme", r["id"], "same programme name/affiliation as existing entry — review")
                    break
    elif et in ("scholarship", "funding"):
        if url:
            un = _norm_url(url)
            for r in conn.execute("SELECT id, name, official_url, scholarship_url, programme_url FROM scholarships"):
                if any(_norm_url(r[col]) == un for col in ("official_url", "scholarship_url", "programme_url") if r[col]):
                    set_match("confident", "scholarship", r["id"], f"exact canonical URL match with existing scholarship {r['id']}")
                    break
        if result["match_confidence"] == "new" and nn:
            r = conn.execute("SELECT id, name FROM scholarships WHERE LOWER(name)=LOWER(?) LIMIT 1", (name,)).fetchone()
            if r:
                set_match("possible", "scholarship", r["id"], f"same scholarship name as existing {r['id']} -- review before merging")
    elif et == "research_position":
        if url:
            un = _norm_url(url)
            for r in conn.execute("SELECT id, title, source_url FROM positions WHERE source_url IS NOT NULL AND source_url != ''"):
                if _norm_url(r["source_url"]) == un:
                    set_match("confident", "research_position", r["id"], f"exact canonical URL match with existing position {r['id']}")
                    break
        if result["match_confidence"] == "new" and nn:
            inst = N.norm_name(cand.get("university") or cand.get("organization") or "")
            for r in conn.execute("SELECT id, title, institution FROM positions WHERE title IS NOT NULL AND title != ''"):
                if N.norm_name(r["title"]) == nn and (not inst or N.norm_name(r["institution"] or "") == inst):
                    set_match("possible", "research_position", r["id"], "same position title and institution -- review before merging")
                    break
    elif et == "internship":
        if url:
            un = _norm_url(url)
            for r in conn.execute("SELECT id, position, official_url FROM internships WHERE official_url IS NOT NULL AND official_url != ''"):
                if _norm_url(r["official_url"]) == un:
                    set_match("confident", "internship", r["id"], f"exact canonical URL match with existing internship {r['id']}")
                    break
        if result["match_confidence"] == "new" and nn:
            org = N.norm_name(cand.get("organization") or "")
            for r in conn.execute("SELECT id, position, organization FROM internships WHERE LOWER(position)=LOWER(?)", (name,)):
                if org and N.norm_name(r["organization"] or "") == org:
                    set_match("possible", "internship", r["id"], "same position and organization -- review before merging")
                    break
    if result["match_confidence"] == "new" and existing_cand:
        result.update(match_confidence="possible", match_reason="possible cross-source duplicate of another staged candidate",
                      duplicate_of=existing_cand["id"])
        result["matched_entity_type"] = "candidate"; result["matched_entity_id"] = str(existing_cand["id"])
    return result


# --- staging upsert ---------------------------------------------------------

def _derive_external_id(cand: dict[str, Any]) -> str:
    """Stable identifier for records that lack a provider ID (content-scoped, never date/name-only)."""
    seed = _dumps({"name": cand.get("name") or "", "url": cand.get("url") or "",
                   "university": cand.get("university") or "", "organization": cand.get("organization") or "",
                   "summary": cand.get("summary") or "", "payload": cand.get("payload") or {},
                   "evidence": cand.get("evidence") or []})
    return "auto:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:24]


def _validated_confidence(cand: dict[str, Any]) -> float:
    raw = cand.get("confidence", 0.6)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"confidence must be a number between 0 and 1, got {raw!r}")
    value = float(raw)
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"confidence must be between 0 and 1, got {raw!r}")
    return value


def _claim_key(field_name: Any, claim_text: Any, source_url: Any, excerpt: Any) -> tuple[str, str, str, str]:
    return (field_name or "", claim_text or "", source_url or "", excerpt or "")


def _insert_claims(conn: sqlite3.Connection, cid: int, claims: list[dict[str, Any]],
                   preserved: dict[tuple[str, str, str, str], dict[str, Any]] | None = None) -> None:
    for cl in claims:
        meta = (preserved or {}).get(_claim_key(cl.get("field_name"), cl.get("claim_text"),
                                              cl.get("source_url"), cl.get("excerpt"))) or {}
        conn.execute(
            """INSERT INTO discovery_claims(candidate_id, field_name, claim_text, source_url, excerpt, access_date,
               verification_status, reviewer, last_verified_date)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (cid, cl["field_name"], cl["claim_text"], cl["source_url"], cl["excerpt"], cl["access_date"],
             meta.get("verification_status") or "unverified",
             meta.get("reviewer"), meta.get("last_verified_date")),
        )


def _merge_provenance(existing_payload: dict[str, Any], new_payload: dict[str, Any],
                      source_id: str, url: str, confidence: float, ts: str) -> dict[str, Any]:
    merged = dict(new_payload)
    prov: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in (existing_payload.get("provenance_sources") or []) + (new_payload.get("provenance_sources") or []):
        if isinstance(entry, dict):
            k = (str(entry.get("source_id") or ""), str(entry.get("url") or ""))
            if k not in seen:
                seen.add(k)
                prov.append(entry)
    cur_key = (source_id, url)
    cur_entry = {
        "source_id": source_id,
        "url": url,
        "official": bool(new_payload.get("official_source", False)),
        "confidence": confidence,
        "observed_at": ts[:10],
    }
    if cur_key not in seen:
        prov.append(cur_entry)
    else:
        for i, item in enumerate(prov):
            if (str(item.get("source_id") or ""), str(item.get("url") or "")) == cur_key:
                prov[i] = {**item, "official": bool(cur_entry["official"] or item.get("official")),
                           "confidence": max(float(item.get("confidence") or 0), confidence)}
                break
    # Sort strongest/official sources first so display never loses authoritative provenance.
    prov.sort(key=lambda x: (1 if x.get("official") else 0, float(x.get("confidence") or 0)), reverse=True)
    merged["provenance_sources"] = prov
    if existing_payload.get("deadline_history") and not merged.get("deadline_history"):
        merged["deadline_history"] = list(existing_payload["deadline_history"])
    return merged


def _record_cross_source_provenance(conn: sqlite3.Connection, other_id: int, source_id: str,
                                    url: str, official: bool, confidence: float, ts: str) -> None:
    row = conn.execute("SELECT payload_json FROM discovery_candidates WHERE id=?", (other_id,)).fetchone()
    if not row:
        return
    p = _safe_load_dict(row["payload_json"])
    prov = list(p.get("provenance_sources") or [])
    key = (source_id, url)
    if any((str(x.get("source_id") or ""), str(x.get("url") or "")) == key for x in prov if isinstance(x, dict)):
        return
    prov.append({"source_id": source_id, "url": url, "official": official, "confidence": confidence, "observed_at": ts[:10]})
    prov.sort(key=lambda x: (1 if x.get("official") else 0, float(x.get("confidence") or 0)), reverse=True)
    p["provenance_sources"] = prov
    conn.execute("UPDATE discovery_candidates SET payload_json=? WHERE id=?", (_dumps(p), other_id))


def stage_candidate(conn: sqlite3.Connection, cand: dict[str, Any], source_id: str, run_id: int,
                    access_date: str, relevance: dict | None = None, dup: dict | None = None) -> tuple[int, str]:
    """Insert/update one candidate and its claims atomically; refresh claims on update."""
    et = cand["entity_type"]
    ext = str(cand.get("external_id") or "").strip()
    if not ext:
        ext = _derive_external_id(cand)
    cand["external_id"] = ext
    confidence = _validated_confidence(cand)
    country = canonical_country(cand.get("country"))
    rel = relevance or N.score_relevance(et, f"{cand.get('name','')} {cand.get('summary','')} {cand.get('university','')}",
                                         {"country": country, "degree_track": cand.get("degree_track")})
    track_bearing = et in ("programme", "scholarship", "funding", "internship", "research_position")
    raw_track = str(cand.get("degree_track") or (rel.get("degree_track") if track_bearing else "unknown") or "unknown").strip().lower()
    degree_track = raw_track if raw_track in VALID_DEGREE_TRACKS else "unknown"
    opp_status = str(rel.get("opportunity_status") or "undated").strip().lower()
    if opp_status not in VALID_OPPORTUNITY_STATUSES:
        opp_status = "undated"
    deadline_date = str(rel.get("deadline_date") or "").strip() or None
    raw_payload = dict(cand.get("payload") or {})
    src_row = get_source(conn, source_id)
    if "official_source" not in raw_payload and src_row is not None:
        raw_payload["official_source"] = bool(src_row.get("official"))
    app_url = str(raw_payload.get("application_url") or cand.get("application_url") or "").strip()[:1000] or None
    if app_url and not N.safe_href(app_url, allow_relative=False):
        app_url = None
        raw_payload.pop("application_url", None)

    dup = dup or resolve_duplicate(conn, {**cand, "country": country}, source_id)
    ts = now_iso()
    raw_cand_url = str(cand.get("url") or "").strip()[:1000]
    cand_url = N.safe_href(raw_cand_url, allow_relative=False) if raw_cand_url else ""
    existing = conn.execute(
        "SELECT * FROM discovery_candidates WHERE source_id=? AND entity_type=? AND external_id=?",
        (source_id, et, ext)).fetchone()
    existing_payload = _safe_load_dict(existing["payload_json"]) if existing else {}
    merged_payload = _merge_provenance(existing_payload, raw_payload, source_id, cand_url, confidence, ts)

    claims = N.build_claim_records({**cand, "country": country, "relevance": rel, "payload": merged_payload}, source_id,
                                   (cand_url or (cand.get("evidence") or [{}])[0].get("url") or ""), access_date)
    if existing:
        old_dl = str(existing["deadline_date"] or "").strip() if "deadline_date" in existing.keys() else ""
        if old_dl and deadline_date and old_dl != deadline_date:
            hist = list(merged_payload.get("deadline_history") or [])
            change_rec = {"old_date": old_dl, "new_date": deadline_date, "detected_at": ts[:10], "source_id": source_id}
            if not any(h.get("old_date") == old_dl and h.get("new_date") == deadline_date for h in hist if isinstance(h, dict)):
                hist.append(change_rec)
            merged_payload["deadline_history"] = hist
            claims.append({
                "field_name": "deadline_change",
                "claim_text": f"Deadline changed from {old_dl} to {deadline_date} (verify on official source)",
                "source_url": cand_url,
                "excerpt": f"Previous: {old_dl}; Observed: {deadline_date}",
                "access_date": access_date,
                "verification_status": "unverified",
            })
    payload_json = _dumps(merged_payload)
    evidence_json = _dumps(cand.get("evidence") or [])
    claims_json = _dumps(claims)
    rel_json = _dumps(rel)
    dedup_key = hashlib.sha1(f"{et}|{N.norm_name(cand.get('name'))}|{N.norm_name(cand.get('university') or cand.get('organization') or '')}".encode()).hexdigest()
    preserved_claims: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    if existing:
        # Preserve human verification provenance for claims whose content did not change.
        for old in conn.execute(
                "SELECT field_name, claim_text, source_url, excerpt, verification_status, reviewer, last_verified_date "
                "FROM discovery_claims WHERE candidate_id=?", (existing["id"],)):
            preserved_claims[_claim_key(old["field_name"], old["claim_text"], old["source_url"], old["excerpt"])] = {
                "verification_status": old["verification_status"],
                "reviewer": old["reviewer"],
                "last_verified_date": old["last_verified_date"],
            }
    try:
        if existing:
            old_track = (existing["degree_track"] if "degree_track" in existing.keys() else "unknown") or "unknown"
            edited_fields: set[str] = set()
            for hrow in conn.execute(
                "SELECT note FROM discovery_review_history WHERE candidate_id=? AND action='edit'",
                (existing["id"],),
            ):
                note_txt = str(hrow["note"] or "")
                if note_txt.startswith("Edited fields:"):
                    for tok in note_txt.split(":", 1)[1].split(","):
                        if tok.strip():
                            edited_fields.add(tok.strip())
            reviewer_edited_track = "degree_track" in edited_fields
            # Preserve reviewer-edited track on re-scans, or existing known track when re-scan comes back unknown.
            if reviewer_edited_track or (degree_track == "unknown" and old_track != "unknown"):
                kept_track = old_track
            else:
                kept_track = degree_track
            kept_name = existing["name"] if "name" in edited_fields else (cand.get("name") or "")[:500]
            kept_org = existing["organization"] if "organization" in edited_fields else (cand.get("organization") or "")[:300]
            kept_uni = existing["university"] if "university" in edited_fields else (cand.get("university") or "")[:300]
            kept_country = existing["country"] if "country" in edited_fields else country[:120]
            kept_url = existing["url"] if "url" in edited_fields else cand_url
            kept_summary = existing["summary"] if "summary" in edited_fields else (cand.get("summary") or "")[:4000]
            old_dup = existing["duplicate_of"] if "duplicate_of" in existing.keys() else None
            kept_dup = dup["duplicate_of"] if dup["duplicate_of"] is not None else old_dup
            old_first = (existing["first_seen_at"] if "first_seen_at" in existing.keys() else None) or existing["discovered_at"] or ts
            # Ignore observed_at timestamp drift inside provenance_sources when detecting unchanged content.
            def _strip_obs(p_json: str) -> str:
                obj = _safe_load_dict(p_json)
                if "provenance_sources" in obj and isinstance(obj["provenance_sources"], list):
                    obj = {**obj, "provenance_sources": [
                        {k: v for k, v in x.items() if k != "observed_at"} if isinstance(x, dict) else x
                        for x in obj["provenance_sources"]
                    ]}
                return _dumps(obj)
            unchanged = (existing["name"] == kept_name and existing["summary"] == kept_summary
                         and existing["url"] == kept_url
                         and _strip_obs(existing["payload_json"]) == _strip_obs(payload_json)
                         and existing["claims_json"] == claims_json and existing["relevance_json"] == rel_json
                         and old_track == kept_track
                         and (existing["opportunity_status"] if "opportunity_status" in existing.keys() else "undated") == opp_status
                         and (existing["deadline_date"] if "deadline_date" in existing.keys() else None) == deadline_date)
            old_status = existing["review_status"]
            new_status = old_status if old_status not in ("pending", "needs_review") else (
                "needs_review" if dup["match_confidence"] in ("confident", "possible") else old_status)
            conn.execute(
                """UPDATE discovery_candidates SET run_id=?, name=?, organization=?, university=?, country=?, url=?,
                   summary=?, payload_json=?, claims_json=?, evidence_json=?, confidence=?, relevance_json=?, dedup_key=?,
                   degree_track=?, application_url=?, deadline_date=?, opportunity_status=?, first_seen_at=?, last_seen_at=?,
                   matched_entity_type=?, matched_entity_id=?, match_confidence=?, match_reason=?, duplicate_of=?,
                   review_status=?, updated_at=? WHERE id=?""",
                (run_id, kept_name, kept_org, kept_uni, kept_country, kept_url,
                 kept_summary, payload_json, claims_json, evidence_json, confidence,
                 rel_json, dedup_key, kept_track, app_url, deadline_date, opp_status, old_first, ts,
                 dup["matched_entity_type"], dup["matched_entity_id"], dup["match_confidence"],
                 dup["match_reason"], kept_dup, new_status, ts, existing["id"]),
            )
            # Keep normalized claim rows in sync with claims_json, preserving unchanged claim verification.
            conn.execute("DELETE FROM discovery_claims WHERE candidate_id=?", (existing["id"],))
            _insert_claims(conn, int(existing["id"]), claims, preserved_claims)
            if dup.get("duplicate_of"):
                _record_cross_source_provenance(conn, int(dup["duplicate_of"]), source_id, cand_url,
                                                bool(raw_payload.get("official_source")), confidence, ts)
            conn.commit()
            return int(existing["id"]), ("unchanged" if unchanged else "updated")
        status = "needs_review" if dup["match_confidence"] in ("confident", "possible") else "pending"
        cur = conn.execute(
            """INSERT INTO discovery_candidates
               (source_id, run_id, entity_type, external_id, name, organization, university, country, url, summary,
                payload_json, claims_json, evidence_json, confidence, relevance_json, dedup_key, degree_track,
                application_url, deadline_date, opportunity_status, first_seen_at, last_seen_at,
                matched_entity_type, matched_entity_id, match_confidence, match_reason, review_status, duplicate_of,
                discovered_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source_id, run_id, et, ext, (cand.get("name") or "")[:500], (cand.get("organization") or "")[:300],
             (cand.get("university") or "")[:300], country[:120], cand_url,
             (cand.get("summary") or "")[:4000], payload_json, claims_json, evidence_json, confidence,
             rel_json, dedup_key, degree_track, app_url, deadline_date, opp_status, ts, ts,
             dup["matched_entity_type"], dup["matched_entity_id"], dup["match_confidence"],
             dup["match_reason"], status, dup["duplicate_of"], ts, ts),
        )
        cid = int(cur.lastrowid)
        _insert_claims(conn, cid, claims)
        if dup.get("duplicate_of"):
            _record_cross_source_provenance(conn, int(dup["duplicate_of"]), source_id, cand_url,
                                            bool(raw_payload.get("official_source")), confidence, ts)
        conn.commit()
        return cid, "inserted"
    except Exception:
        conn.rollback()
        raise


# --- queries ----------------------------------------------------------------

def _candidate_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    json_fields = (("payload", "payload_json", {}), ("relevance", "relevance_json", {}),
                   ("evidence", "evidence_json", []), ("claims", "claims_json", []))
    for key, src, default in json_fields:
        try:
            d[key] = json.loads(d.get(src) or ("{}" if isinstance(default, dict) else "[]"))
        except Exception:
            d[key] = default
    return d


def list_candidates(conn: sqlite3.Connection, filters: dict[str, str] | None = None, limit: int = 200) -> list[dict[str, Any]]:
    filters = filters or {}
    where, params = [], []
    for col in ("entity_type", "review_status", "source_id", "match_confidence", "country", "duplicate_of"):
        if filters.get(col):
            where.append(f"{col}=?"); params.append(filters[col])
    if filters.get("search"):
        esc = filters["search"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = f"%{esc}%"
        where.append(
            "(name LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR university LIKE ? ESCAPE '\\' "
            "OR organization LIKE ? ESCAPE '\\' OR country LIKE ? ESCAPE '\\')"
        )
        params += [q, q, q, q, q]
    if filters.get("duplicate_only") == "1":
        where.append("(duplicate_of IS NOT NULL OR match_confidence IN ('confident','possible'))")
    if filters.get("degree_track"):
        dt = filters["degree_track"].strip().lower()
        if dt == "masters":
            where.append("degree_track IN ('masters','both')")
        elif dt == "phd":
            where.append("degree_track IN ('phd','both')")
        elif dt in VALID_DEGREE_TRACKS:
            where.append("degree_track=?"); params.append(dt)
    if filters.get("research_only") == "1":
        where.append(
            "(json_valid(relevance_json) AND ("
            "COALESCE(json_array_length(relevance_json, '$.research_tags.primary'), 0) > 0 OR "
            "COALESCE(json_array_length(relevance_json, '$.research_tags.weak_primary'), 0) > 0 OR "
            "COALESCE(json_array_length(relevance_json, '$.research_tags.secondary'), 0) > 0))"
        )
    if filters.get("opportunity_status"):
        os_val = filters["opportunity_status"].strip().lower()
        if os_val == "active":
            where.append("opportunity_status IN ('open','upcoming','undated')")
        elif os_val in VALID_OPPORTUNITY_STATUSES:
            where.append("opportunity_status=?"); params.append(os_val)
    if filters.get("has_deadline") == "1":
        where.append("(deadline_date IS NOT NULL AND deadline_date != '')")
    elif filters.get("has_deadline") == "0":
        where.append("(deadline_date IS NULL OR deadline_date = '')")
    if filters.get("verification") == "needs_evidence":
        where.append("review_status='needs_evidence'")
    sql = "SELECT * FROM discovery_candidates"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sort_key = (filters.get("sort") or "").strip().lower()
    if sort_key == "deadline_asc":
        sql += " ORDER BY CASE WHEN deadline_date IS NULL OR deadline_date = '' THEN 1 ELSE 0 END, deadline_date ASC, id DESC LIMIT ?"
    elif sort_key == "deadline_desc":
        sql += " ORDER BY CASE WHEN deadline_date IS NULL OR deadline_date = '' THEN 1 ELSE 0 END, deadline_date DESC, id DESC LIMIT ?"
    elif sort_key == "recent":
        sql += " ORDER BY id DESC LIMIT ?"
    else:
        sql += " ORDER BY CASE review_status WHEN 'needs_review' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, id DESC LIMIT ?"
    params.append(limit)
    return [_candidate_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_candidate(conn: sqlite3.Connection, candidate_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM discovery_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not r:
        return None
    d = _candidate_dict(r)
    d["claim_rows"] = [dict(x) for x in conn.execute(
        "SELECT * FROM discovery_claims WHERE candidate_id=? ORDER BY id", (candidate_id,)).fetchall()]
    d["history"] = [dict(x) for x in conn.execute(
        "SELECT * FROM discovery_review_history WHERE candidate_id=? ORDER BY id DESC", (candidate_id,)).fetchall()]
    src = get_source(conn, d["source_id"])
    d["source"] = src
    return d


def candidate_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    statuses = ("pending", "needs_review", "approved", "rejected", "deferred", "needs_evidence", "duplicate")
    by_entity: dict[str, dict[str, int]] = {}
    for et in ENTITY_TYPES:
        by_entity[et] = {"total": 0, **{st: 0 for st in statuses}}
    for r in conn.execute("SELECT entity_type, review_status, COUNT(*) AS n FROM discovery_candidates GROUP BY entity_type, review_status"):
        d = by_entity.setdefault(r["entity_type"], {"total": 0, **{st: 0 for st in statuses}})
        d["total"] += r["n"]
        d[r["review_status"]] = d.get(r["review_status"], 0) + r["n"]
    totals = {"total": sum(v["total"] for v in by_entity.values())}
    for st in statuses:
        totals[st] = sum(v.get(st, 0) for v in by_entity.values())
    totals["by_entity"] = by_entity
    by_track = {t: 0 for t in VALID_DEGREE_TRACKS}
    for r in conn.execute("SELECT degree_track, COUNT(*) AS n FROM discovery_candidates GROUP BY degree_track"):
        key = r["degree_track"] if r["degree_track"] in by_track else "unknown"
        by_track[key] += r["n"]
    totals["by_track"] = by_track
    by_opp = {st: 0 for st in VALID_OPPORTUNITY_STATUSES}
    for r in conn.execute("SELECT opportunity_status, COUNT(*) AS n FROM discovery_candidates GROUP BY opportunity_status"):
        key = r["opportunity_status"] if r["opportunity_status"] in by_opp else "undated"
        by_opp[key] += r["n"]
    totals["by_opportunity_status"] = by_opp
    totals["needs_verification"] = conn.execute(
        "SELECT COUNT(*) FROM discovery_claims WHERE verification_status='unverified'").fetchone()[0]
    totals["needs_verification_active"] = conn.execute(
        """SELECT COUNT(*) FROM discovery_claims cl
           JOIN discovery_candidates c ON c.id = cl.candidate_id
           WHERE cl.verification_status='unverified'
             AND c.review_status NOT IN ('rejected', 'duplicate')"""
    ).fetchone()[0]
    totals["relevant"] = conn.execute(
        "SELECT COUNT(*) FROM discovery_candidates WHERE json_valid(relevance_json) AND ("
        "COALESCE(json_array_length(relevance_json, '$.research_tags.primary'), 0) > 0 OR "
        "COALESCE(json_array_length(relevance_json, '$.research_tags.weak_primary'), 0) > 0 OR "
        "COALESCE(json_array_length(relevance_json, '$.research_tags.secondary'), 0) > 0)"
    ).fetchone()[0]
    totals["sources_enabled"] = conn.execute("SELECT COUNT(*) FROM discovery_sources WHERE enabled=1").fetchone()[0]
    totals["sources_total"] = conn.execute("SELECT COUNT(*) FROM discovery_sources").fetchone()[0]
    totals["failed_runs"] = conn.execute("SELECT COUNT(*) FROM discovery_runs WHERE status='failed'").fetchone()[0]
    totals["recent_changed_sources"] = conn.execute(
        "SELECT COUNT(DISTINCT source_id) FROM discovery_source_documents WHERE changed=1 AND fetched_at >= datetime('now','-7 days')").fetchone()[0]
    return totals


def _next_id(conn: sqlite3.Connection, table: str, column: str, prefix: str) -> str:
    n = 1
    while True:
        candidate = f"{prefix}-{n:03d}"
        if not conn.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (candidate,)).fetchone():
            return candidate
        n += 1


def _payload(cand: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(cand.get("payload_json") or "{}")
    except Exception:
        return {}


def _candidate_orcid(cand: dict[str, Any]) -> str:
    payload = _payload(cand)
    orcid = N.normalize_orcid(payload.get("orcid") or payload.get("orcid_id") or payload.get("ORCID"))
    if not orcid and "orcid.org/" in (cand.get("url") or "").lower():
        orcid = N.normalize_orcid(cand.get("url"))
    return orcid


def _fill_missing_orcid(conn: sqlite3.Connection, target: str, orcid: str, ts: str) -> str:
    if not orcid:
        return ""
    cur = conn.execute(
        "UPDATE professors SET updated_at=?, orcid=? WHERE id=? AND (orcid IS NULL OR TRIM(orcid)='')",
        (ts, orcid, target),
    )
    return f" Added missing ORCID {orcid}." if cur.rowcount else ""


def _insert_unverified_deadlines(conn: sqlite3.Connection, program_id: str, url: str,
                                 rel: dict[str, Any], scholarship_id: str | None = None) -> int:
    added = 0
    for dl in rel.get("deadline_signals") or []:
        iso = str(dl.get("date") or "").strip()
        if not iso:
            continue
        exists = conn.execute(
            "SELECT 1 FROM program_deadlines WHERE university_program_id=? AND deadline_date=? "
            "AND COALESCE(scholarship_id,'')=COALESCE(?,'') LIMIT 1",
            (program_id, iso, scholarship_id),
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO program_deadlines(university_program_id, scholarship_id, deadline_type,
               deadline_date, deadline_date_confidence, deadline_time, deadline_timezone, description, source_url)
               VALUES (?,?,'application',?,'unconfirmed',?,?,?,?)""",
            (program_id, scholarship_id, iso, dl.get("time"), dl.get("timezone"),
             "Extracted by discovery (unconfirmed — verify on official page).", url),
        )
        added += 1
    return added


def _resolve_candidate_track(cand: dict[str, Any], rel: dict[str, Any]) -> str:
    t = str(cand.get("degree_track") or "").strip().lower()
    if t in VALID_DEGREE_TRACKS and t != "unknown":
        return t
    rt = str(rel.get("degree_track") or "").strip().lower()
    if rt in VALID_DEGREE_TRACKS and rt != "unknown":
        return rt
    return "unknown"


def _promote(conn: sqlite3.Connection, cand: dict[str, Any], merge_target: str | None) -> tuple[str, str]:
    """Create or link the operational record. Returns (promoted_entity_id, summary)."""
    et = cand["entity_type"]; ts = now_iso(); payload = _payload(cand)
    rel = _safe_load_dict(cand.get("relevance_json"))
    degree_track = _resolve_candidate_track(cand, rel)
    name = cand.get("name") or "Untitled discovery"
    url = cand.get("url") or ""
    summary = cand.get("summary") or ""
    country = canonical_country(cand.get("country"))
    note = f"Discovered from {cand['source_id']} ({cand['external_id']}); staged candidate #{cand['id']}. Unverified discovery record."

    def linked(target: str) -> tuple[str, str]:
        extra = _fill_missing_orcid(conn, target, _candidate_orcid(cand), ts) if et == "professor" else ""
        return target, (f"Linked to existing {cand.get('matched_entity_type') or et} record {target} "
                        f"(no existing fields overwritten).{extra}")

    if merge_target:
        return linked(merge_target)
    if cand.get("matched_entity_type") in ("university", "professor", "programme", "scholarship", "internship", "research_position") and cand.get("match_confidence") == "confident" and cand.get("matched_entity_id"):
        return linked(cand["matched_entity_id"])

    if et == "university":
        existing = conn.execute("SELECT id FROM university_programs WHERE LOWER(university)=LOWER(?) AND track='university_discovery' LIMIT 1", (name,)).fetchone()
        if existing:
            return linked(existing["id"])
        pid = f"uni-disc-{cand['id']}"
        conn.execute(
            """INSERT INTO university_programs(id, created_at, updated_at, university, location_country, department_url, track,
               program_name, source_urls, notes) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (pid, ts, ts, name, country, url, "university_discovery", name, url,
             f"{summary}\nROR/OpenAlex payload: {json.dumps(payload, ensure_ascii=False)[:800]}\n{note}"),
        )
        return pid, f"Created university discovery profile {pid} in university_programs."
    if et in ("programme", "research_group"):
        pid = f"prog-disc-{cand['id']}"
        if et == "research_group":
            track = "research_group"
        elif degree_track == "phd":
            track = "phd_discovery"
        elif degree_track == "masters":
            track = "masters_discovery"
        elif degree_track == "both":
            track = "graduate_discovery"
        else:
            track = "programme_discovery"
        label = cand.get("university") or cand.get("organization") or ""
        conn.execute(
            """INSERT INTO university_programs(id, created_at, updated_at, university, location_country, department_url, track,
               program_name, funding_info, admission_requirements, source_urls, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, ts, ts, label or "Unknown institution", country, url, track, name, "", "", url,
             f"{summary}\n{note}"),
        )
        dl_added = _insert_unverified_deadlines(conn, pid, url, rel)
        dl_note = f" Added {dl_added} unconfirmed deadline(s)." if dl_added else ""
        return pid, f"Created {et} record {pid} (track={track}) in university_programs.{dl_note}"
    if et == "professor":
        orcid = _candidate_orcid(cand)
        conflict = _conflicting_professor(conn, name, orcid)
        match = None if conflict is not None else _find_professor_match(conn, name, cand.get("university") or "", orcid, url)
        if match and match[0] == "confident":
            extra = _fill_missing_orcid(conn, match[1], orcid, ts)
            return match[1], f"Linked to existing professor {match[1]} ({match[2]}); no existing fields overwritten.{extra}"
        if conflict is None:
            uni_key = N.norm_name(cand.get("university") or "")
            for r in conn.execute("SELECT id, professor, university FROM professors"):
                if N.norm_name(r["professor"]) == N.norm_name(name) and N.norm_name(r["university"]) == uni_key:
                    extra = _fill_missing_orcid(conn, r["id"], orcid, ts)
                    return r["id"], (f"Same name and university already exists ({r['id']}); "
                                      f"linked without modifying assessment fields.{extra}")
        base = f"{N.slugify(name)}-{N.slugify(cand.get('university') or 'unknown')}"[:70]
        pid, n = base, 2
        while conn.execute("SELECT 1 FROM professors WHERE id=?", (pid,)).fetchone():
            pid = f"{base}-{n}"; n += 1
        conn.execute(
            """INSERT INTO professors(id, created_at, updated_at, professor, university, location_country, homepage, orcid,
               status, stage, notes) VALUES (?,?,?,?,?,?,?,?,'not_contacted','triaged',?)""",
            (pid, ts, ts, name, cand.get("university") or "", country, url, orcid,
             f"{note}\n{summary}\nSource: {url}"),
        )
        return pid, f"Created new professor {pid} with stage triaged and status not_contacted; review it before outreach."
    if et in ("scholarship", "funding"):
        sid = _next_id(conn, "scholarships", "id", "DISC")
        elig_root = rel.get("eligibility_signals") or {}
        elig = elig_root.get("citizenship_eligibility") or elig_root.get("iranian_eligibility") or {}
        checked_cit = str(elig.get("checked_citizenship") or "").strip()
        funding = rel.get("funding_signals") or {}
        uni = (cand.get("university") or cand.get("organization") or "").strip()
        deg_level = {"phd": "phd", "masters": "master", "both": "both", "undergrad": "bachelor"}.get(degree_track, "unknown")
        prog = None
        if uni:
            prog = conn.execute(
                "SELECT id FROM university_programs WHERE LOWER(university)=LOWER(?) AND track != 'university_discovery' ORDER BY id LIMIT 1",
                (uni,)).fetchone()
        prog_id = prog["id"] if prog else None
        valid_dls = [
            dl for dl in (rel.get("deadline_signals") or [])
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(dl.get("date") or "").strip())
        ]
        if prog_id is None and valid_dls:
            # Ensure a programme container exists only when at least one usable deadline date exists.
            prog_id = f"disc-prog-{sid.lower()}"
            conn.execute(
                """INSERT OR IGNORE INTO university_programs
                   (id, created_at, updated_at, university, location_country, department_url, track,
                    program_name, funding_info, admission_requirements, source_urls, notes)
                   VALUES (?,?,?,?,?,?,'scholarship',?,'','',?,?)""",
                (prog_id, ts, ts, uni or "Unknown institution", country, url, name[:300], url,
                 f"Placeholder created when promoting discovery scholarship {sid} with unconfirmed deadline(s)."),
            )
        paid_sig = funding.get("paid_signal")
        comp_parts = []
        for c in funding.get("components") or []:
            lbl = str(c.get("label") or "").strip()
            exc = " ".join(str(c.get("excerpt") or "").split())[:140]
            if lbl and exc:
                comp_parts.append(f"{lbl} (\"{exc}\")")
            elif lbl:
                comp_parts.append(lbl)
        summary_parts = []
        if paid_sig == "unpaid":
            summary_parts.append("UNPAID / unfunded signal; verify on official page")
        if comp_parts:
            summary_parts.append("Signals: " + "; ".join(comp_parts))
        funding_summary_text = " | ".join(summary_parts)[:1500]
        funding_level_val = funding.get("funding_level") or "unknown"
        if paid_sig == "unpaid" and funding_level_val in ("partial", "unknown"):
            funding_level_val = "unknown"
        elig_ev = " ".join(str(elig.get("evidence") or "").split())[:300]
        verify_target = f"{checked_cit} eligibility" if checked_cit else "citizenship/nationality eligibility"
        elig_notes = f"Unknown; unverified discovery signal: {elig.get('status','unknown')}. Verify {verify_target} on the official page."
        if elig_ev:
            elig_notes += f' Evidence: "{elig_ev}"'
        app_url_val = str(cand.get("application_url") or _payload(cand).get("application_url") or "").strip()
        extra_note = f"\nApplication URL: {app_url_val}" if app_url_val and app_url_val != url else ""
        conn.execute(
            """INSERT INTO scholarships(id, created_at, updated_at, manually_edited, archived, name, university, country,
               degree_level, description, official_url, scholarship_url, funding_category, funding_level, funding_summary,
               eligibility_status, eligibility_notes, verification_status, application_status, university_program_id,
               source_file, source_id, source_url, source_evidence, access_date, evidence_confidence, notes)
               VALUES (?,?,?,0,0,?,?,?,?,?,?,?,?,?,?,'unknown',?,'unverified','upcoming',?, 'discovery', ?,?,?,?,?,?)""",
            (sid, ts, ts, name[:300], uni[:300], country, deg_level, summary,
             url, app_url_val or url, "discovery", funding_level_val, funding_summary_text, elig_notes,
             prog_id, f"{cand['source_id']}:{cand['external_id']}", url, summary[:2000],
             ts[:10], "unverified_discovery",
             f"{note}\nDegree track: {degree_track}; opportunity status: {rel.get('opportunity_status') or 'undated'}; relevance priority: {rel.get('priority_score')}; research tags: {', '.join((rel.get('research_tags') or {}).get('primary') or []) or 'none'}.{extra_note}"),
        )
        # Keep funding signals in funding_summary only (do not populate structured scholarship_funding until verified).
        dl_added = _insert_unverified_deadlines(conn, prog_id, url, rel, scholarship_id=sid) if prog_id else 0
        extra_str = f" Added {dl_added} unconfirmed deadline(s)." if dl_added else ""
        return sid, f"Created scholarship {sid} (degree_level={deg_level}) with verification_status=unverified and eligibility_status=unknown.{extra_str}"
    if et == "research_position":
        pid = _next_id(conn, "positions", "id", "DISC-POS")
        funding = rel.get("funding_signals") or {}
        dls = rel.get("deadline_signals") or []
        earliest_dl = rel.get("deadline_date") or min((d["date"] for d in dls if d.get("date")), default="")
        funding_stated = ", ".join(c.get("label", "") for c in (funding.get("components") or [])) or (funding.get("paid_signal") or "")
        inst = cand.get("university") or cand.get("organization") or ""
        conn.execute(
            """INSERT INTO positions(id, created_at, updated_at, source_type, source_url, title, institution,
               location_country, track, deadline, funding_stated, status, digest_date, application_notes)
               VALUES (?,?,?,'discovery',?,?,?,?,?,?,?,'new',?,?)""",
            (pid, ts, ts, url, name[:300], inst[:300], country, degree_track, earliest_dl,
             funding_stated[:300], ts[:10], f"{note}\n{summary}\nSource: {url}"),
        )
        return pid, f"Created position {pid} (track={degree_track}) in positions; verify details before applying."
    if et == "internship":
        iid = _next_id(conn, "internships", "id", "DISC-INT")
        intern_meta = _payload(cand).get("internship_details") or {}
        paid_sig = (rel.get("funding_signals") or {}).get("paid_signal") or ""
        paid = "paid" if paid_sig == "paid_or_funded" else "unpaid" if paid_sig == "unpaid" else "unknown"
        mode = str(intern_meta.get("work_mode") or "").strip().lower()
        if mode == "onsite":
            mode = "on-site"
        if mode not in ("remote", "hybrid", "on-site"):
            mode = "remote" if "remote" in summary.lower() else "hybrid" if "hybrid" in summary.lower() else "on-site"
        pay_text = str(intern_meta.get("compensation") or "").strip() or (
            ((rel.get("funding_signals") or {}).get("components") or [{}])[0].get("label", "")
            if rel.get("funding_signals", {}).get("components") else ""
        )
        app_url_val = str(cand.get("application_url") or _payload(cand).get("application_url") or "").strip()
        extra_bits = []
        if intern_meta.get("duration"):
            extra_bits.append(f"Duration: {intern_meta['duration']}")
        if rel.get("deadline_date"):
            extra_bits.append(f"Deadline (unconfirmed): {rel['deadline_date']}")
        if app_url_val and app_url_val != url:
            extra_bits.append(f"Application URL: {app_url_val}")
        extra_note = ("\n" + " | ".join(extra_bits)) if extra_bits else ""
        conn.execute(
            """INSERT INTO internships(id, created_at, updated_at, manually_edited, archived, organization, position,
               field, country, mode, paid, pay_text, official_url, status, verification_status, notes,
               source_file, source_id, source_url, access_date)
               VALUES (?,?,?,0,0,?,?,?,?,?,?,?,?,'unknown','unverified',?,'discovery',?,?,?)""",
            (iid, ts, ts, cand.get("organization") or "", name[:300], "", country, mode, paid,
             pay_text[:300], url, f"{note}\n{summary}{extra_note}\nSource: {url}",
             f"{cand['source_id']}:{cand['external_id']}", url, ts[:10]),
        )
        return iid, f"Created internship record {iid} with verification_status=unverified; benefits not marked guaranteed."
    return (cand.get("url") or f"candidate-{cand['id']}",
            "Recorded as accepted research output/evidence; no operational table exists for this entity type.")


_ALLOWED_STATUSES = {
    "approve": {"pending", "needs_review", "deferred", "needs_evidence"},
    "reject": {"pending", "needs_review", "deferred", "needs_evidence"},
    "defer": {"pending", "needs_review", "deferred", "needs_evidence"},
    "request_evidence": {"pending", "needs_review", "deferred", "needs_evidence"},
    "mark_duplicate": {"pending", "needs_review", "deferred", "needs_evidence"},
    "merge": {"pending", "needs_review", "deferred", "needs_evidence"},
    "recheck": {"pending", "needs_review", "deferred", "needs_evidence", "rejected", "duplicate"},
    "edit": {"pending", "needs_review", "deferred", "needs_evidence", "rejected", "duplicate"},
}
_MERGE_TARGET_TYPE = {"funding": "scholarship", "research_position": "research_position"}
_MERGE_TABLES = {
    "professor": ("professors", "id"),
    "university": ("university_programs", "id"),
    "programme": ("university_programs", "id"),
    "research_group": ("university_programs", "id"),
    "scholarship": ("scholarships", "id"),
    "funding": ("scholarships", "id"),
    "internship": ("internships", "id"),
    "research_position": ("positions", "id"),
}


def _merge_target_exists(conn: sqlite3.Connection, entity_type: str, target: str) -> bool:
    spec = _MERGE_TABLES.get(entity_type)
    if not spec or not target:
        return False
    table, col = spec
    return conn.execute(f"SELECT 1 FROM {table} WHERE {col}=?", (target,)).fetchone() is not None


def review_action(db_path: str | Path, candidate_id: int, action: str, *, note: str = "", reviewer: str = "dashboard",
                  merge_target: str | None = None, duplicate_of: int | None = None,
                  edits: dict[str, Any] | None = None) -> dict[str, Any]:
    if action not in VALID_ACTIONS:
        return {"ok": False, "error": f"Unknown action: {action}"}
    conn = connect(db_path)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            return {"ok": False, "error": f"Action failed: {exc}"}
        cand = get_candidate(conn, candidate_id)
        if not cand:
            conn.rollback()
            return {"ok": False, "error": "Candidate not found."}
        old_status = cand["review_status"]; ts = now_iso()
        if old_status not in _ALLOWED_STATUSES.get(action, set()):
            conn.rollback()
            if action == "approve" and old_status == "approved":
                return {"ok": False, "error": "Candidate is already approved."}
            return {"ok": False,
                    "error": f"Action '{action}' is not allowed from status '{old_status}'."}
        new_status = old_status; summary = ""
        try:
            if action == "approve":
                if merge_target and not _merge_target_exists(conn, cand["entity_type"], merge_target.strip()):
                    conn.rollback()
                    return {"ok": False,
                            "error": f"Merge target not found for {cand['entity_type']}: {merge_target.strip()}"}
                # Re-resolve against live operational data at approval time (stale staging matches are not trusted).
                dup = resolve_duplicate(conn, cand, cand["source_id"])
                cand = {**cand, "matched_entity_type": dup["matched_entity_type"],
                        "matched_entity_id": dup["matched_entity_id"],
                        "match_confidence": dup["match_confidence"], "match_reason": dup["match_reason"],
                        "duplicate_of": dup["duplicate_of"] if dup["duplicate_of"] is not None else cand.get("duplicate_of")}
                promoted, summary = _promote(conn, cand, merge_target)
                cur = conn.execute(
                    """UPDATE discovery_candidates SET review_status='approved', reviewed_at=?, reviewer=?, notes=?,
                       promoted_entity_id=?, matched_entity_type=?, matched_entity_id=?, match_confidence=?,
                       match_reason=?, duplicate_of=COALESCE(?, duplicate_of), updated_at=? WHERE id=? AND review_status=?""",
                    (ts, reviewer, (note or cand.get("notes") or ""), promoted, dup["matched_entity_type"],
                     dup["matched_entity_id"], dup["match_confidence"], dup["match_reason"],
                     dup["duplicate_of"], ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute(
                    "INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                    (candidate_id, "approve", old_status, "approved", (note or summary)[:1000], reviewer, ts))
                new_status = "approved"
            elif action == "merge":
                target = (merge_target or "").strip()
                if not target:
                    conn.rollback()
                    return {"ok": False, "error": "Merge target is required."}
                if not _merge_target_exists(conn, cand["entity_type"], target):
                    conn.rollback()
                    return {"ok": False,
                            "error": f"Merge target not found for {cand['entity_type']}: {target}"}
                target_type = _MERGE_TARGET_TYPE.get(cand["entity_type"], cand["entity_type"])
                cur = conn.execute(
                    """UPDATE discovery_candidates SET review_status='approved', promoted_entity_id=?, matched_entity_type=?,
                       matched_entity_id=?, match_confidence='confident', match_reason='manual merge', reviewed_at=?,
                       reviewer=?, updated_at=? WHERE id=? AND review_status=?""",
                    (target, target_type, target, ts, reviewer, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute(
                    "INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                    (candidate_id, "merge", old_status, "approved", (f"merged into {target}. " + note)[:1000], reviewer, ts))
                new_status = "approved"; summary = f"Merged into existing record {target}; existing fields not modified."
            elif action == "reject":
                new_status = "rejected"
                cur = conn.execute("UPDATE discovery_candidates SET review_status=?, reviewed_at=?, reviewer=?, notes=?, updated_at=? WHERE id=? AND review_status=?",
                                   (new_status, ts, reviewer, note, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "reject", old_status, new_status, note[:1000], reviewer, ts))
            elif action == "request_evidence":
                new_status = "needs_evidence"
                cur = conn.execute("UPDATE discovery_candidates SET review_status=?, updated_at=? WHERE id=? AND review_status=?",
                                   (new_status, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "request_evidence", old_status, new_status, note[:1000], reviewer, ts))
            elif action == "defer":
                new_status = "deferred"
                cur = conn.execute("UPDATE discovery_candidates SET review_status=?, updated_at=? WHERE id=? AND review_status=?",
                                   (new_status, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "defer", old_status, new_status, note[:1000], reviewer, ts))
            elif action == "mark_duplicate":
                if duplicate_of is not None:
                    if duplicate_of == candidate_id:
                        conn.rollback()
                        return {"ok": False, "error": "A candidate cannot be marked duplicate of itself."}
                    if not conn.execute("SELECT 1 FROM discovery_candidates WHERE id=?", (duplicate_of,)).fetchone():
                        conn.rollback()
                        return {"ok": False, "error": f"Duplicate target candidate #{duplicate_of} not found."}
                new_status = "duplicate"
                cur = conn.execute("UPDATE discovery_candidates SET review_status=?, duplicate_of=COALESCE(?, duplicate_of), updated_at=? WHERE id=? AND review_status=?",
                                   (new_status, duplicate_of, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "mark_duplicate", old_status, new_status, note[:1000], reviewer, ts))
            elif action == "recheck":
                new_status = "pending"
                cur = conn.execute("UPDATE discovery_candidates SET review_status=?, updated_at=? WHERE id=? AND review_status=?",
                                   (new_status, ts, candidate_id, old_status))
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "recheck", old_status, new_status, note[:1000], reviewer, ts))
            elif action == "edit":
                allowed = ("name", "summary", "organization", "university", "country", "url", "notes", "degree_track")
                vals = {k: (v or "").strip() for k, v in (edits or {}).items() if k in allowed}
                if "url" in vals and vals["url"]:
                    safe_u = N.safe_href(vals["url"], allow_relative=False)
                    if not safe_u:
                        conn.rollback()
                        return {"ok": False, "error": "URL must start with http:// or https://"}
                    vals["url"] = safe_u
                if "degree_track" in vals:
                    dt = vals["degree_track"].lower()
                    if dt not in VALID_DEGREE_TRACKS:
                        conn.rollback()
                        return {"ok": False, "error": f"Invalid degree_track: {dt}"}
                    vals["degree_track"] = dt
                if not vals:
                    conn.rollback()
                    return {"ok": False, "error": "No editable fields supplied."}
                sets = ", ".join(f"{k}=?" for k in vals) + ", updated_at=?"
                cur = conn.execute(f"UPDATE discovery_candidates SET {sets} WHERE id=? AND review_status=?", list(vals.values()) + [ts, candidate_id, old_status])
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "error": "Candidate status changed concurrently; retry."}
                conn.execute("INSERT INTO discovery_review_history(candidate_id, action, old_status, new_status, note, reviewer, at) VALUES (?,?,?,?,?,?,?)",
                             (candidate_id, "edit", old_status, old_status, ("Edited fields: " + ", ".join(vals))[:1000], reviewer, ts))
                summary = "Saved extracted information."
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            prefix = "Approval failed" if action == "approve" else "Action failed"
            return {"ok": False, "error": f"{prefix}: {exc}"}
        return {"ok": True, "status": new_status, "summary": summary, "candidate": get_candidate(conn, candidate_id)}
    finally:
        conn.close()


def bulk_review_action(db_path: str | Path, candidate_ids: list[int], action: str, *,
                      note: str = "", reviewer: str = "dashboard") -> dict[str, Any]:
    """Apply one review action to unique candidates (per-item commits, explicit partial-success counts)."""
    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    skipped_duplicates = 0
    for raw_cid in candidate_ids:
        cid = int(raw_cid)
        if cid in seen_ids:
            skipped_duplicates += 1
            continue
        seen_ids.add(cid)
        unique_ids.append(cid)
    ok = 0
    failed = 0
    errors: list[str] = []
    for cid in unique_ids:
        res = review_action(db_path, cid, action, note=note, reviewer=reviewer)
        if res.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append(f"#{cid}: {res.get('error', 'failed')}")
    return {"ok": failed == 0, "action": action, "processed": len(unique_ids),
            "succeeded": ok, "failed": failed, "skipped_duplicates": skipped_duplicates,
            "errors": errors[:10]}


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    r = conn.execute("SELECT value FROM discovery_settings WHERE key=?", (key,)).fetchone()
    return (r["value"] if r and r["value"] is not None else default)


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO discovery_settings(key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now_iso()),
    )
    conn.commit()


def new_candidates_since_seen(conn: sqlite3.Connection) -> int:
    last = get_setting(conn, "last_seen_candidate_id", "0")
    try:
        last_id = int(last)
    except (TypeError, ValueError):
        last_id = 0
    return conn.execute(
        "SELECT COUNT(*) FROM discovery_candidates WHERE id > ?", (last_id,)
    ).fetchone()[0]


def mark_seen(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT MAX(id) AS m FROM discovery_candidates").fetchone()
    max_id = row["m"] if row and row["m"] is not None else 0
    set_setting(conn, "last_seen_candidate_id", str(max_id))


def dashboard_overview(db_path: str | Path) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        stats = candidate_stats(conn)
        recent = list_candidates(conn, {"review_status": "pending"}, limit=6)
        review = list_candidates(conn, {"review_status": "needs_review"}, limit=6)
        runs = recent_runs(conn, 8)
        failed = [r for r in runs if r["status"] == "failed"]
        sources = list_sources(conn)
        new_since = new_candidates_since_seen(conn)
        return {"stats": stats, "pending": recent, "needs_review": review, "runs": runs,
                "failed_runs": failed, "sources": sources, "new_since_seen": new_since}
    finally:
        conn.close()


def source_history(conn: sqlite3.Connection, source_id: str, limit: int = 15) -> list[dict[str, Any]]:
    return recent_runs(conn, limit, source_id)
