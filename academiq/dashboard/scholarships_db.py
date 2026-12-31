"""Database access for scholarships, funding, documents and internships.

SQLite is the single source of truth for this module. Dashboard routes read
and write these tables directly; Markdown/CSV/XLSX research files are only
import sources and export targets.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import uuid
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import db

# --- vocabularies -----------------------------------------------------------

VERIFICATION_STATUSES = ["verified", "conditional", "excluded", "source_checked", "unverified"]
VERIFICATION_LABELS = {
    "verified": "Verified",
    "conditional": "Conditional",
    "excluded": "Excluded",
    "source_checked": "Source-checked lead",
    "unverified": "Unverified lead",
}
VERIFICATION_COLORS = {
    "verified": "pd-badge-ok",
    "conditional": "pd-badge-warn",
    "excluded": "pd-badge-danger",
    "source_checked": "pd-badge-info",
    "unverified": "pd-badge-neutral",
}

APPLICATION_STATUSES = [
    "open", "in_progress", "blocked", "upcoming", "closed", "passed",
    "submitted", "offer", "rejected", "withdrawn", "excluded", "not_started",
]
APPLICATION_STATUS_LABELS = {
    "open": "Open",
    "in_progress": "In progress",
    "blocked": "Blocked",
    "upcoming": "Upcoming",
    "closed": "Closed",
    "passed": "Passed",
    "submitted": "Submitted",
    "offer": "Offer",
    "rejected": "Rejected",
    "withdrawn": "Withdrawn",
    "excluded": "Excluded",
    "not_started": "Not started",
}
APPLICATION_STATUS_COLORS = {
    "open": "pd-badge-ok",
    "in_progress": "pd-badge-info",
    "blocked": "pd-badge-warn",
    "upcoming": "pd-badge-info",
    "closed": "pd-badge-neutral",
    "passed": "pd-badge-neutral",
    "submitted": "pd-badge-info",
    "offer": "pd-badge-ok",
    "rejected": "pd-badge-danger",
    "withdrawn": "pd-badge-neutral",
    "excluded": "pd-badge-danger",
    "not_started": "pd-badge-neutral",
}

FUNDING_LEVELS = ["full", "partial", "tuition_only", "unknown"]
FUNDING_LEVEL_LABELS = {
    "full": "Full funding",
    "partial": "Partial funding",
    "tuition_only": "Tuition only",
    "unknown": "Unknown / unverified",
}
FUNDING_LEVEL_COLORS = {
    "full": "pd-badge-ok",
    "partial": "pd-badge-warn",
    "tuition_only": "pd-badge-info",
    "unknown": "pd-badge-neutral",
}

FUNDING_CATEGORIES = [
    "government", "institutional", "consortium", "tuition_waiver",
    "research_assistantship", "discovery", "other",
]
FUNDING_CATEGORY_LABELS = {
    "government": "Government",
    "institutional": "Institutional",
    "consortium": "Consortium / Erasmus Mundus",
    "tuition_waiver": "Tuition waiver",
    "research_assistantship": "Research / assistantship",
    "discovery": "Discovery lead (unverified)",
    "other": "Other",
}

ELIGIBILITY_STATUSES = ["confirmed", "likely", "unclear", "not_eligible", "unknown"]
ELIGIBILITY_LABELS = {
    "confirmed": "Eligibility: confirmed",
    "likely": "Eligibility: likely",
    "unclear": "Eligibility: unclear",
    "not_eligible": "Eligibility: not eligible",
    "unknown": "Eligibility: unknown",
}

ELIGIBILITY_COLORS = {
    "confirmed": "pd-badge-ok",
    "likely": "pd-badge-info",
    "unclear": "pd-badge-warn",
    "not_eligible": "pd-badge-danger",
    "unknown": "pd-badge-neutral",
}

SUPERVISION_COLORS = {
    "unconfirmed": "pd-badge-warn",
    "confirmed": "pd-badge-ok",
    "not_applicable": "pd-badge-neutral",
}

DEGREE_LEVELS = ["master", "phd", "both", "bachelor", "other", "unknown"]

FUNDING_COMPONENT_TYPES = [
    "tuition", "fees", "stipend", "accommodation", "insurance", "airfare",
    "visa", "relocation", "research", "other",
]
FREQUENCIES = ["monthly", "daily", "annual", "per_semester", "one_time", "total", "unknown"]

DEADLINE_TYPES = [
    "Scholarship application", "University admission", "Supervisor nomination",
    "English test", "Documents", "Internal deadline", "Other",
]
DEADLINE_CONFIDENCES = ["confirmed", "expected", "unconfirmed", "unknown"]

DOCUMENT_SUBMISSION_STATUSES = ["not_started", "in_progress", "ready", "submitted", "waived"]
DOCUMENT_SUBMISSION_LABELS = {
    "not_started": "Not started",
    "in_progress": "In progress",
    "ready": "Ready",
    "submitted": "Submitted",
    "waived": "Waived",
}

SUPERVISION_STATUSES = ["unconfirmed", "confirmed", "not_applicable"]
SUPERVISION_LABELS = {
    "unconfirmed": "Supervision unconfirmed",
    "confirmed": "Supervision confirmed",
    "not_applicable": "Not applicable",
}

INTERNSHIP_MODES = ["on-site", "hybrid", "remote"]
INTERNSHIP_PAID = ["paid", "unpaid", "unknown"]
INTERNSHIP_STATUSES = ["open", "upcoming", "rolling", "closed", "passed", "unknown"]
INTERNSHIP_STATUS_LABELS = {
    "open": "Open",
    "upcoming": "Upcoming",
    "rolling": "Rolling",
    "closed": "Closed",
    "passed": "Passed",
    "unknown": "Unknown",
}

SCHOLARSHIP_FIELDS = [
    "name", "university", "country", "faculty", "programme", "degree_level",
    "administrator", "description", "official_url", "programme_url",
    "application_portal", "scholarship_url", "funding_category", "funding_level",
    "funding_summary", "eligibility_status", "eligibility_notes",
    "verification_status", "application_status", "application_cycle",
    "opens_date", "next_cycle", "programme_start", "research_fit",
    "gpa_requirement", "english_requirement", "other_requirements",
    "application_fee", "costs_candidate_pays", "notes", "blockers",
    "supervisor_steps", "supervisor_research_areas", "readiness",
    "transcript_status", "source_url", "source_evidence", "access_date",
    "last_verified_date", "priority_rank", "evidence_confidence",
]

FUNDING_FIELDS = [
    "component_type", "description", "amount_text", "amount_value", "currency",
    "frequency", "conditions", "guaranteed",
]

INTERNSHIP_FIELDS = [
    "organization", "position", "field", "location", "country", "mode", "paid",
    "pay_text", "currency", "amount_value", "frequency", "travel_support",
    "accommodation", "visa_support", "eligibility", "enrollment_requirements",
    "start_date", "end_date", "duration", "deadline_text", "deadline_date",
    "deadline_time", "deadline_timezone", "official_url", "status",
    "verification_status", "notes", "source_url",
]

_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.I)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ValidationError(ValueError):
    """User-facing validation failure."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _s(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()


def _n(value: Any) -> str | None:
    text = _s(value)
    return text or None


def normalize_url(value: Any) -> str:
    url = _s(value)
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I) and " " not in url and "." in url:
        return "https://" + url
    return url


def valid_url(value: str) -> bool:
    return not value or bool(_URL_RE.match(value))


def valid_date(value: str) -> bool:
    if not value:
        return True
    if not _DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def valid_time(value: str) -> bool:
    return not value or bool(_TIME_RE.match(value))

_NO_TZ_TOKEN_RE = re.compile(r"^(?:UTC|GMT)(?:[+-](?:0?\d|1[0-4])(?::?[0-5]\d)?)?$", re.I)
_LEGACY_TZ_TOKENS = {
    "UTC", "GMT", "CET", "CEST", "MEZ", "MESZ", "SGT", "JST", "KST", "IST",
    "BST", "EET", "WET", "PKT", "EST", "EDT", "PST", "PDT", "HKT", "CST",
    "UK", "HELSINKI", "TAIWAN",
}


def valid_timezone(value: str) -> bool:
    tz = _s(value)
    if not tz:
        return True
    try:
        ZoneInfo(tz)
        return True
    except Exception:
        pass
    return tz.upper() in _LEGACY_TZ_TOKENS or bool(_NO_TZ_TOKEN_RE.match(tz))



def _row_version(row: dict[str, Any]) -> str:
    payload = json.dumps({str(k): _s(v) for k, v in sorted(row.items())}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@contextmanager
def _conn():
    """Open a connection, commit/rollback on exit, and always close it (Windows file locks)."""
    conn = db.connect()
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def _log(conn, entity_type: str, entity_id: str, action: str, *,
         field_name: str | None = None, old: Any = None, new: Any = None,
         summary: str | None = None, changed_by: str = "dashboard") -> None:
    conn.execute(
        """INSERT INTO funding_history
           (entity_type, entity_id, action, field_name, old_value, new_value,
            summary, changed_by, changed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (entity_type, str(entity_id), action, field_name,
         None if old is None else str(old), None if new is None else str(new),
         summary, changed_by, _now()),
    )
    # Unified change log for important field changes (the DB triggers also record row snapshots).
    if field_name:
        with suppress(sqlite3.OperationalError):
            conn.execute(
                """INSERT INTO change_log(entity_type, entity_id, field_name, old_value, new_value,
                   operation, changed_by, change_reason, changed_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (entity_type, str(entity_id), field_name, None if old is None else str(old),
                 None if new is None else str(new), action, changed_by, summary or "", _now()),
            )


def _validate_choice(value: str, allowed: list[str], label: str, *, required: bool = True) -> str:
    value = _s(value).lower() if label not in ("Application status", "Verification status") else _s(value)
    if not value:
        if required:
            raise ValidationError(f"{label} is required.")
        return ""
    if value not in allowed:
        raise ValidationError(f"Invalid {label.lower()}: {value!r}.")
    return value


def _clean_scholarship_data(data: dict[str, Any], *, creating: bool = False,
                            existing: dict[str, Any] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for field in SCHOLARSHIP_FIELDS:
        if field not in data:
            continue
        out[field] = _s(data.get(field))

    for field in ("official_url", "programme_url", "application_portal", "scholarship_url", "source_url"):
        if field in out:
            out[field] = normalize_url(out[field])
            if out[field] and not valid_url(out[field]):
                raise ValidationError(f"{field.replace('_', ' ').title()} is not a valid URL.")
    for field in ("opens_date", "access_date", "last_verified_date"):
        if field in out and not valid_date(out[field]):
            raise ValidationError(f"{field.replace('_', ' ').title()} must be YYYY-MM-DD.")

    if "name" in out and not out["name"]:
        raise ValidationError("Name is required.")
    if "degree_level" in out:
        out["degree_level"] = _validate_choice(out["degree_level"] or "master", DEGREE_LEVELS, "Degree level")
    if "verification_status" in out:
        out["verification_status"] = _validate_choice(
            out["verification_status"] or "unverified", VERIFICATION_STATUSES, "Verification status")
    if "application_status" in out:
        out["application_status"] = _validate_choice(
            out["application_status"] or "not_started", APPLICATION_STATUSES, "Application status")
    if "funding_level" in out:
        out["funding_level"] = _validate_choice(
            out["funding_level"] or "unknown", FUNDING_LEVELS, "Funding level")
    if "funding_category" in out:
        out["funding_category"] = _validate_choice(
            out["funding_category"] or "other", FUNDING_CATEGORIES, "Funding category")
    if "eligibility_status" in out:
        out["eligibility_status"] = _validate_choice(
            out["eligibility_status"] or "unknown", ELIGIBILITY_STATUSES, "Eligibility status")
    old = existing or {}
    effective_status = (out["verification_status"] if "verification_status" in out
                        else _s(old.get("verification_status")))
    if effective_status == "verified":
        source_url = (out["source_url"] if "source_url" in out
                      else _s(old.get("source_url")))
        source_evidence = (out["source_evidence"] if "source_evidence" in out
                           else _s(old.get("source_evidence")))
        if not source_url and not source_evidence:
            raise ValidationError(
                "To mark a record Verified, record its official source URL or source evidence first.")
    return out


def _clean_funding_data(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "component_type" in data:
        out["component_type"] = _validate_choice(
            data.get("component_type") or "", FUNDING_COMPONENT_TYPES, "Funding component type")
    for field in ("description", "amount_text", "currency", "frequency", "conditions"):
        if field in data:
            out[field] = _s(data.get(field)).lower() if field in ("currency", "frequency") else _s(data.get(field))
    if "frequency" in out and out["frequency"]:
        out["frequency"] = _validate_choice(out["frequency"], FREQUENCIES, "Frequency")
    if "currency" in out and out["currency"]:
        out["currency"] = out["currency"].upper()
    if "amount_value" in data:
        raw = _s(data.get("amount_value"))
        if raw:
            try:
                val = float(raw.replace(",", ""))
            except ValueError:
                raise ValidationError("Amount value must be a number.") from None
            if not math.isfinite(val) or val < 0:
                raise ValidationError("Amount value must be a finite non-negative number.")
            out["amount_value"] = val
        else:
            out["amount_value"] = None
    if "guaranteed" in data:
        raw = data.get("guaranteed")
        out["guaranteed"] = 1 if str(raw).lower() in ("1", "true", "on", "yes") else 0
    return out


def _clean_internship_data(data: dict[str, Any], *,
                           existing: dict[str, Any] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for field in INTERNSHIP_FIELDS:
        if field in data:
            out[field] = _s(data.get(field))
    for field in ("official_url", "source_url"):
        if field in out:
            out[field] = normalize_url(out[field])
            if out[field] and not valid_url(out[field]):
                raise ValidationError(f"{field.replace('_', ' ').title()} is not a valid URL.")
    for field in ("start_date", "end_date", "deadline_date"):
        if field in out and not valid_date(out[field]):
            raise ValidationError(f"{field.replace('_', ' ').title()} must be YYYY-MM-DD.")
    if "deadline_time" in out and not valid_time(out["deadline_time"]):
        raise ValidationError("Deadline time must be HH:MM.")
    if "deadline_timezone" in out and not valid_timezone(out["deadline_timezone"]):
        raise ValidationError(
            f"Invalid deadline timezone: {out['deadline_timezone']!r}. Use an IANA timezone such as Europe/Berlin or America/New_York.")
    if "mode" in out:
        out["mode"] = _validate_choice(out["mode"] or "on-site", INTERNSHIP_MODES, "Mode", required=False)
    if "paid" in out:
        out["paid"] = _validate_choice(out["paid"] or "unknown", INTERNSHIP_PAID, "Paid status", required=False)
    if "status" in out:
        out["status"] = _validate_choice(
            out["status"] or "open", INTERNSHIP_STATUSES, "Internship status", required=False)
    if "verification_status" in out:
        out["verification_status"] = _validate_choice(
            out["verification_status"] or "unverified", VERIFICATION_STATUSES, "Verification status", required=False)
    old = existing or {}
    effective_status = (out["verification_status"] if "verification_status" in out
                        else _s(old.get("verification_status")))
    if effective_status == "verified":
        source_url = (out["source_url"] if "source_url" in out
                      else _s(old.get("source_url")))
        if not source_url:
            raise ValidationError(
                "To mark a record Verified, record its official source URL first.")
    if "amount_value" in out:
        raw = out["amount_value"]
        if raw:
            try:
                val = float(raw.replace(",", ""))
            except ValueError:
                raise ValidationError("Amount value must be a number.") from None
            if not math.isfinite(val) or val < 0:
                raise ValidationError("Amount value must be a finite non-negative number.")
            out["amount_value"] = str(val)
    return out


# --- scholarships -----------------------------------------------------------

def _next_manual_id(conn) -> str:
    rows = conn.execute("SELECT id FROM scholarships WHERE id LIKE 'SCH-%'").fetchall()
    nums = []
    for (value,) in rows:
        m = re.match(r"^SCH-(\d+)$", value or "")
        if m:
            nums.append(int(m.group(1)))
    return f"SCH-{max(nums, default=0) + 1:03d}"


def stats() -> dict[str, int]:
    with _conn() as conn:
        one = lambda sql: conn.execute(sql).fetchone()[0]
        return {
            "total": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0"),
            "verified": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND verification_status = 'verified'"),
            "conditional": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND verification_status = 'conditional'"),
            "excluded": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND verification_status = 'excluded'"),
            "source_checked": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND verification_status = 'source_checked'"),
            "unverified": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND verification_status = 'unverified'"),
            "open": one("SELECT COUNT(*) FROM scholarships WHERE archived = 0 AND application_status IN ('open','in_progress')"),
            "archived": one("SELECT COUNT(*) FROM scholarships WHERE archived = 1"),
            "docs_done": one("SELECT COUNT(*) FROM scholarship_documents d JOIN scholarships s ON s.id = d.scholarship_id WHERE d.completed = 1 AND s.archived = 0"),
            "docs_total": one("SELECT COUNT(*) FROM scholarship_documents d JOIN scholarships s ON s.id = d.scholarship_id WHERE s.archived = 0"),
            "professor_links": one("SELECT COUNT(*) FROM scholarship_professors sp JOIN scholarships s ON s.id = sp.scholarship_id WHERE s.archived = 0"),
            "deadlines": one("SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id IS NOT NULL"),
            "internships": one("SELECT COUNT(*) FROM internships WHERE archived = 0"),
            "internships_open": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND status IN ('open','rolling')"),
        }


_SORT_MAP = {
    "id": "s.id",
    "name": "s.name COLLATE NOCASE",
    "country": "s.country COLLATE NOCASE",
    "university": "s.university COLLATE NOCASE",
    "verification": "s.verification_status",
    "status": "s.application_status",
    "funding": "s.funding_level",
    "deadline": "next_deadline",
    "priority": "CAST(NULLIF(s.priority_rank, '') AS INTEGER), s.priority_rank",
    "updated": "s.updated_at",
}
_ACTION_ORDER = (
    "CASE s.application_status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 "
    "WHEN 'blocked' THEN 2 WHEN 'upcoming' THEN 3 WHEN 'closed' THEN 4 "
    "WHEN 'passed' THEN 5 ELSE 6 END"
)


def list_scholarships(*, search: str = "", filters: dict[str, str] | None = None,
                      sort: str = "", direction: str = "asc",
                      include_archived: bool = False) -> list[dict[str, Any]]:
    filters = filters or {}
    where = []
    params: list[Any] = []
    if not include_archived and filters.get("archived") != "1":
        where.append("s.archived = 0")
    if filters.get("archived") == "1":
        where.append("s.archived = 1")
    if search:
        like = f"%{db._escape_like(search)}%"
        where.append(
            "(s.id LIKE ? ESCAPE '\\' OR s.name LIKE ? ESCAPE '\\' OR s.university LIKE ? ESCAPE '\\' "
            "OR s.programme LIKE ? ESCAPE '\\' OR s.country LIKE ? ESCAPE '\\' OR s.notes LIKE ? ESCAPE '\\')"
        )
        params.extend([like] * 6)
    for key, col in (
        ("country", "s.country"), ("verification", "s.verification_status"),
        ("status", "s.application_status"), ("funding", "s.funding_level"),
        ("eligibility", "s.eligibility_status"), ("degree", "s.degree_level"),
        ("category", "s.funding_category"),
    ):
        if filters.get(key):
            where.append(f"{col} = ?")
            params.append(filters[key])
    if filters.get("actionable") == "1":
        where.append("s.application_status IN ('open','in_progress','blocked')")
    if filters.get("has_docs") == "1":
        where.append("EXISTS (SELECT 1 FROM scholarship_documents d WHERE d.scholarship_id = s.id AND d.completed = 0)")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sort_key = _SORT_MAP.get(sort or "", "")
    dir_sql = "DESC" if direction == "desc" else "ASC"
    if sort == "priority":
        order = (
            f"CASE WHEN s.priority_rank IS NOT NULL AND s.priority_rank GLOB '[0-9]*' "
            f"AND s.priority_rank NOT GLOB '*[^0-9]*' THEN 0 ELSE 1 END ASC, "
            f"CAST(s.priority_rank AS INTEGER) {dir_sql}, s.priority_rank {dir_sql}, s.id ASC"
        )
    elif sort_key:
        order = f"{sort_key} {dir_sql}, s.id ASC"
    else:
        order = (
            f"{_ACTION_ORDER}, "
            "CASE WHEN s.priority_rank IS NOT NULL AND s.priority_rank GLOB '[0-9]*' "
            "AND s.priority_rank NOT GLOB '*[^0-9]*' THEN 0 ELSE 1 END ASC, "
            "CAST(s.priority_rank AS INTEGER) ASC, s.id ASC"
        )
    sql = f"""
        SELECT s.*,
          (SELECT MIN(pd.deadline_date) FROM program_deadlines pd
             WHERE pd.scholarship_id = s.id AND pd.deadline_date >= date('now')) AS next_deadline,
          (SELECT COUNT(*) FROM scholarship_documents d WHERE d.scholarship_id = s.id) AS docs_total,
          (SELECT COUNT(*) FROM scholarship_documents d WHERE d.scholarship_id = s.id AND d.completed = 1) AS docs_done,
          (SELECT COUNT(*) FROM scholarship_professors sp WHERE sp.scholarship_id = s.id) AS professor_count,
          (SELECT COUNT(*) FROM scholarship_funding f WHERE f.scholarship_id = s.id) AS funding_count
        FROM scholarships s
        {where_sql}
        ORDER BY {order}
    """
    with _conn() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def filter_options() -> dict[str, list[str]]:
    with _conn() as conn:
        def col(sql: str) -> list[str]:
            return [r[0] for r in conn.execute(sql).fetchall() if r[0]]
        return {
            "country": col("SELECT DISTINCT country FROM scholarships WHERE country IS NOT NULL AND country <> '' ORDER BY country COLLATE NOCASE"),
            "university": col("SELECT DISTINCT university FROM scholarships WHERE university IS NOT NULL AND university <> '' ORDER BY university COLLATE NOCASE"),
            "verification_status": VERIFICATION_STATUSES,
            "application_status": APPLICATION_STATUSES,
            "funding_level": FUNDING_LEVELS,
            "funding_category": FUNDING_CATEGORIES,
            "eligibility_status": ELIGIBILITY_STATUSES,
            "degree_level": DEGREE_LEVELS,
        }


def get_scholarship(scholarship_id: str) -> dict[str, Any] | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone()
        if not row:
            return None
        sch = dict(row)
        sch["version"] = _row_version(sch)
        nd = conn.execute(
            """SELECT MIN(deadline_date) FROM program_deadlines
               WHERE scholarship_id = ? AND deadline_date >= date('now')""",
            (scholarship_id,)).fetchone()[0]
        sch["next_deadline"] = nd
        sch["funding"] = [dict(r) for r in conn.execute(
            "SELECT * FROM scholarship_funding WHERE scholarship_id = ? ORDER BY id", (scholarship_id,)).fetchall()]
        sch["deadlines"] = [dict(r) for r in conn.execute(
            """SELECT * FROM program_deadlines WHERE scholarship_id = ?
               ORDER BY deadline_date IS NULL, deadline_date, deadline_time, id""",
            (scholarship_id,)).fetchall()]
        sch["documents"] = [dict(r) for r in conn.execute(
            """SELECT * FROM scholarship_documents WHERE scholarship_id = ?
               ORDER BY sort_order, id""", (scholarship_id,)).fetchall()]
        sch["professors"] = [dict(r) for r in conn.execute(
            """SELECT sp.*, p.professor AS professor_name,
                      p.university AS professor_university,
                      p.location_country AS professor_country,
                      p.status AS professor_outreach_status,
                      p.masters_recommendation, p.final_score_masters,
                      p.homepage AS professor_homepage
               FROM scholarship_professors sp
               JOIN professors p ON p.id = sp.professor_id
               WHERE sp.scholarship_id = ?
               ORDER BY sp.match_confidence, p.professor COLLATE NOCASE""",
            (scholarship_id,)).fetchall()]
        sch["history"] = history_for("scholarship", scholarship_id, conn=conn)
        return sch


def history_for(entity_type: str, entity_id: str, *, conn=None,
                limit: int = 60) -> list[dict[str, Any]]:
    own = conn is None
    if own:
        conn = db.connect()
        conn.execute("PRAGMA foreign_keys=ON")
    try:
        rows = conn.execute(
            """SELECT * FROM funding_history WHERE entity_type = ? AND entity_id = ?
               ORDER BY id DESC LIMIT ?""",
            (entity_type, str(entity_id), limit)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            conn.close()


def create_scholarship(data: dict[str, Any], *, changed_by: str = "dashboard") -> str:
    clean = _clean_scholarship_data(data, creating=True)
    if not clean.get("name"):
        raise ValidationError("Name is required.")
    clean.setdefault("degree_level", "master")
    clean.setdefault("verification_status", "unverified")
    clean.setdefault("application_status", "not_started")
    clean.setdefault("funding_level", "unknown")
    clean.setdefault("funding_category", "other")
    clean.setdefault("eligibility_status", "unknown")
    clean.setdefault("access_date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    now = _now()
    with _conn() as conn:
        new_id = _s(data.get("id")).upper() or _next_manual_id(conn)
        if not re.match(r"^[A-Z0-9][A-Z0-9_-]{1,39}$", new_id):
            raise ValidationError("ID must be 2-40 characters: letters, digits, dash or underscore.")
        if conn.execute("SELECT 1 FROM scholarships WHERE id = ?", (new_id,)).fetchone():
            raise ValidationError(f"Scholarship ID {new_id} already exists.")
        clean["id"] = new_id
        clean["created_at"] = now
        clean["updated_at"] = now
        clean["manually_edited"] = 1
        cols = list(clean.keys())
        placeholders = ", ".join("?" for _ in cols)
        with db.transaction(conn) as t:
            t.execute(f"INSERT INTO scholarships ({', '.join(cols)}) VALUES ({placeholders})",
                      [clean[c] for c in cols])
            _ensure_program(t, {"id": new_id, "university_program_id": None,
                                "name": clean.get("name", ""),
                                "university": clean.get("university", ""),
                                "country": clean.get("country", ""),
                                "programme": clean.get("programme", ""),
                                "official_url": clean.get("official_url", ""),
                                "funding_summary": clean.get("funding_summary", ""),
                                "verification_status": clean.get("verification_status", ""),
                                "opportunity_type": "scholarship"})
            _log(t, "scholarship", new_id, "create", summary="Created from dashboard", changed_by=changed_by)
    return new_id


def update_scholarship(scholarship_id: str, data: dict[str, Any], *,
                       expected_version: str | None = None,
                       changed_by: str = "dashboard") -> list[str]:
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute("SELECT * FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone()
        if not old:
            raise ValidationError("Scholarship not found.")
        old = dict(old)
        if (expected_version and _row_version(old) != _s(expected_version)):
            raise ValidationError(
                "This scholarship changed since you opened the form. Reload the page and re-apply your edits.")
        clean = _clean_scholarship_data(data, existing=old)
        changes: dict[str, Any] = {}
        for field, new_value in clean.items():
            if field not in SCHOLARSHIP_FIELDS:
                continue
            old_value = _s(old.get(field))
            if new_value != old_value:
                changes[field] = new_value
        if not changes:
            return []
        if ("verification_status" in changes and changes["verification_status"] == "verified"
                and old.get("verification_status") != "verified"):
            evidence = changes.get("source_evidence", old.get("source_evidence") or "")
            source = changes.get("source_url", old.get("source_url") or "")
            if not (_s(evidence) or _s(source)):
                raise ValidationError(
                    "To mark a record Verified, record its official source URL or source evidence first.")
        changes["updated_at"] = _now()
        changes["manually_edited"] = 1
        cols = list(changes.keys())
        t.execute(f"UPDATE scholarships SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                  [changes[c] for c in cols] + [scholarship_id])
        for field in clean:
            if field in changes:
                _log(t, "scholarship", scholarship_id, "update", field_name=field,
                     old=old.get(field), new=changes[field], changed_by=changed_by)
        row = dict(t.execute("SELECT * FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone())
        if any(k in changes for k in ("university", "country", "programme", "official_url", "funding_summary", "verification_status")):
            _ensure_program(t, row)
    return sorted(k for k in changes if k not in ("updated_at", "manually_edited"))


def set_archived(scholarship_id: str, archived: bool = True) -> bool:
    now = _now()
    with _conn() as conn, db.transaction(conn) as t:
        row = t.execute("SELECT archived FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone()
        if not row:
            return False
        t.execute("UPDATE scholarships SET archived = ?, updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (1 if archived else 0, now, scholarship_id))
        _log(t, "scholarship", scholarship_id, "archive" if archived else "unarchive",
             field_name="archived", old=row[0], new=1 if archived else 0)
    return True


def _is_synthetic_scholarship_program(row: sqlite3.Row | dict[str, Any]) -> bool:
    pid = str(row["id"] or "")
    track = str(row["track"] or "")
    notes = str(row["notes"] or "")
    return track == "scholarship" and (
        pid.startswith(("prog-", "disc-prog-"))
        or notes.startswith("Linked scholarship record ")
        or notes.startswith("Placeholder created when promoting discovery scholarship ")
    )


def _ensure_program(conn, sch: dict[str, Any]) -> str:
    """Keep a synthetic linked university_programs row for /deadlines without overwriting real programs."""
    pid = sch.get("university_program_id") or f"prog-{str(sch['id']).lower()}"
    existing = conn.execute(
        "SELECT id, track, notes FROM university_programs WHERE id = ?", (pid,)
    ).fetchone()
    if existing is not None:
        if _is_synthetic_scholarship_program(existing):
            now = _now()
            conn.execute(
                """UPDATE university_programs SET updated_at = ?, university = ?, location_country = ?,
                          department_url = ?, program_name = ?, funding_info = ?, funding_confidence = ?
                   WHERE id = ?""",
                (now, sch.get("university") or "", sch.get("country") or "",
                 sch.get("official_url") or "", sch.get("programme") or sch.get("name") or "",
                 sch.get("funding_summary") or "", sch.get("verification_status") or "", pid),
            )
        conn.execute("UPDATE scholarships SET university_program_id = ? WHERE id = ?", (pid, sch["id"]))
        return pid
    now = _now()
    conn.execute(
        """INSERT OR IGNORE INTO university_programs
           (id, created_at, updated_at, university, location_country, department_url,
            track, program_name, funding_info, funding_confidence, notes)
           VALUES (?, ?, ?, ?, ?, ?, 'scholarship', ?, ?, ?, ?)""",
        (pid, now, now, sch.get("university") or "", sch.get("country") or "",
         sch.get("official_url") or "", sch.get("programme") or sch.get("name") or "",
         sch.get("funding_summary") or "", sch.get("verification_status") or "",
         f"Linked scholarship record {sch['id']}"),
    )
    conn.execute("UPDATE scholarships SET university_program_id = ? WHERE id = ?", (pid, sch["id"]))
    return pid


# --- funding components -----------------------------------------------------

def add_funding(scholarship_id: str, data: dict[str, Any]) -> int:
    clean = _clean_funding_data(data)
    if not clean.get("component_type"):
        raise ValidationError("Funding component type is required.")
    if not clean.get("description") and not clean.get("amount_text"):
        raise ValidationError("Enter a description or an amount for the funding component.")
    now = _now()
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        if not t.execute("SELECT 1 FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone():
            raise ValidationError("Scholarship not found.")
        fields = ["scholarship_id", "created_at", "updated_at", "source_field"]
        values = [scholarship_id, now, now, f"manual:{uuid.uuid4().hex[:12]}"]
        for key in FUNDING_FIELDS:
            fields.append(key)
            values.append(clean.get(key, None) if key in ("amount_value",) else clean.get(key, ""))
        try:
            cur = t.execute(
                f"INSERT INTO scholarship_funding ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})",
                values)
        except sqlite3.IntegrityError:
            raise ValidationError("A funding component with those details already exists.") from None
        new_id = cur.lastrowid
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (now, scholarship_id))
        _log(t, "scholarship", scholarship_id, "funding_add", new=clean.get("component_type"),
             summary=f"Added funding component #{new_id}")
    return int(new_id)


def update_funding(funding_id: int, data: dict[str, Any]) -> bool:
    clean = _clean_funding_data(data)
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute("SELECT * FROM scholarship_funding WHERE id = ?", (funding_id,)).fetchone()
        if not old:
            return False
        old = dict(old)
        changes = {k: v for k, v in clean.items() if k in FUNDING_FIELDS and _s(old.get(k)) != _s(v)}
        if not changes:
            return True
        changes["updated_at"] = _now()
        cols = list(changes.keys())
        t.execute(f"UPDATE scholarship_funding SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                  [changes[c] for c in cols] + [funding_id])
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (_now(), old["scholarship_id"]))
        for field in clean:
            if field in changes:
                _log(t, "scholarship", old["scholarship_id"], "funding_update",
                     field_name=f"funding:{funding_id}:{field}", old=old.get(field),
                     new=changes[field], summary=f"Updated funding component #{funding_id}")
    return True


def delete_funding(funding_id: int) -> bool:
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute("SELECT * FROM scholarship_funding WHERE id = ?", (funding_id,)).fetchone()
        if not old:
            return False
        old = dict(old)
        t.execute("DELETE FROM scholarship_funding WHERE id = ?", (funding_id,))
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (_now(), old["scholarship_id"]))
        _log(t, "scholarship", old["scholarship_id"], "funding_delete",
             old=old.get("component_type"), summary=f"Deleted funding component #{funding_id}")
    return True


# --- deadlines (stored in program_deadlines) --------------------------------

def _clean_deadline_data(data: dict[str, Any]) -> dict[str, str]:
    out = {
        "deadline_type": _s(data.get("deadline_type")) or "Scholarship application",
        "deadline_date": _s(data.get("deadline_date")),
        "deadline_time": _s(data.get("deadline_time")),
        "deadline_timezone": _s(data.get("deadline_timezone")),
        "cycle_label": _s(data.get("cycle_label")),
        "description": _s(data.get("description")),
        "source_url": normalize_url(data.get("source_url")),
        "deadline_date_confidence": _s(data.get("deadline_date_confidence")) or "confirmed",
    }
    if not out["deadline_date"]:
        raise ValidationError("Deadline date is required.")
    if not valid_date(out["deadline_date"]):
        raise ValidationError("Deadline date must be YYYY-MM-DD.")
    if not valid_time(out["deadline_time"]):
        raise ValidationError("Deadline time must be HH:MM (24h).")
    if not valid_timezone(out["deadline_timezone"]):
        raise ValidationError(
            f"Invalid timezone: {out['deadline_timezone']!r}. Use an IANA timezone such as Europe/Berlin or America/New_York.")
    if out["deadline_date_confidence"] not in DEADLINE_CONFIDENCES:
        raise ValidationError("Invalid deadline confidence.")
    if out["source_url"] and not valid_url(out["source_url"]):
        raise ValidationError("Source URL is not valid.")
    return out


def add_deadline(scholarship_id: str, data: dict[str, Any]) -> int:
    clean = _clean_deadline_data(data)
    with _conn() as conn:
        with db.transaction(conn) as t:
            row = t.execute("SELECT * FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone()
            if not row:
                raise ValidationError("Scholarship not found.")
            dup = t.execute(
                """SELECT 1 FROM program_deadlines
                   WHERE scholarship_id = ? AND deadline_date = ? AND deadline_type = ?
                     AND COALESCE(deadline_time, '') = ? AND COALESCE(deadline_timezone, '') = ?""",
                (scholarship_id, clean["deadline_date"], clean["deadline_type"],
                 clean["deadline_time"], clean["deadline_timezone"])).fetchone()
            if dup:
                raise ValidationError("An identical deadline already exists for this scholarship.")
            pid = _ensure_program(t, dict(row))
            cur = t.execute(
                """INSERT INTO program_deadlines
                   (university_program_id, deadline_type, deadline_date,
                    deadline_date_confidence, cycle_label, description, source_url,
                    deadline_time, deadline_timezone, scholarship_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (pid, clean["deadline_type"], clean["deadline_date"],
                 clean["deadline_date_confidence"], clean["cycle_label"],
                 clean["description"], clean["source_url"], clean["deadline_time"],
                 clean["deadline_timezone"], scholarship_id))
            new_id = cur.lastrowid
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (_now(), scholarship_id))
            _log(t, "scholarship", scholarship_id, "deadline_add",
                 new=f"{clean['deadline_date']} {clean['deadline_time']}".strip(),
                 summary=f"Added deadline #{new_id} ({clean['deadline_type']})")
    return int(new_id)


def update_deadline(deadline_id: int, data: dict[str, Any], *, scholarship_id: str | None = None) -> bool:
    clean = _clean_deadline_data(data)
    with _conn() as conn:
        with db.transaction(conn) as t:
            old = t.execute("SELECT * FROM program_deadlines WHERE id = ?", (deadline_id,)).fetchone()
            if not old:
                return False
            old = dict(old)
            if old.get("scholarship_id") is None:
                raise ValidationError("Only scholarship deadlines can be edited here.")
            if scholarship_id and old["scholarship_id"] != scholarship_id:
                raise ValidationError("Deadline does not belong to this scholarship.")
            dup = t.execute(
                """SELECT 1 FROM program_deadlines
                   WHERE id != ? AND scholarship_id = ? AND deadline_date = ? AND deadline_type = ?
                     AND COALESCE(deadline_time, '') = ? AND COALESCE(deadline_timezone, '') = ?""",
                (deadline_id, old["scholarship_id"], clean["deadline_date"], clean["deadline_type"],
                 clean["deadline_time"], clean["deadline_timezone"]),
            ).fetchone()
            if dup:
                raise ValidationError("An identical deadline already exists for this scholarship.")
            changes = {k: v for k, v in clean.items() if _s(old.get(k)) != _s(v)}
            if not changes:
                return True
            cols = list(changes.keys())
            t.execute(f"UPDATE program_deadlines SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                      [changes[c] for c in cols] + [deadline_id])
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (_now(), old["scholarship_id"]))
            for field in clean:
                if field in changes:
                    _log(t, "scholarship", old["scholarship_id"], "deadline_update",
                         field_name=f"deadline:{deadline_id}:{field}", old=old.get(field),
                         new=changes[field], summary=f"Updated deadline #{deadline_id}")
    return True


def delete_deadline(deadline_id: int) -> bool:
    with _conn() as conn:
        with db.transaction(conn) as t:
            old = t.execute("SELECT * FROM program_deadlines WHERE id = ?", (deadline_id,)).fetchone()
            if not old:
                return False
            old = dict(old)
            if not old.get("scholarship_id"):
                raise ValidationError("Only scholarship deadlines can be deleted here.")
            t.execute("DELETE FROM program_deadlines WHERE id = ?", (deadline_id,))
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (_now(), old["scholarship_id"]))
            _log(t, "scholarship", old["scholarship_id"], "deadline_delete",
                 old=f"{old.get('deadline_date')} {old.get('deadline_type')}",
                 summary=f"Deleted deadline #{deadline_id}")
    return True


# --- documents ---------------------------------------------------------------

def add_document(scholarship_id: str, data: dict[str, Any]) -> int:
    name = _s(data.get("name"))
    if not name:
        raise ValidationError("Document name is required.")
    sub_status = _s(data.get("submission_status")) or "not_started"
    if sub_status not in DOCUMENT_SUBMISSION_STATUSES:
        raise ValidationError(f"Invalid submission status: {sub_status!r}.")
    now = _now()
    with _conn() as conn:
        with db.transaction(conn) as t:
            if not t.execute("SELECT 1 FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone():
                raise ValidationError("Scholarship not found.")
            exists = t.execute(
                "SELECT 1 FROM scholarship_documents WHERE scholarship_id = ? AND lower(name) = lower(?)",
                (scholarship_id, name)).fetchone()
            if exists:
                raise ValidationError(f"Document {name!r} already exists for this scholarship.")
            order = t.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM scholarship_documents WHERE scholarship_id = ?",
                (scholarship_id,)).fetchone()[0]
            cur = t.execute(
                """INSERT INTO scholarship_documents
                   (scholarship_id, name, doc_type, notes, completed, submission_status,
                    sort_order, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)""",
                (scholarship_id, name, _s(data.get("doc_type")),
                 _s(data.get("notes")), sub_status,
                 order, now, now))
            new_id = cur.lastrowid
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (now, scholarship_id))
            _log(t, "scholarship", scholarship_id, "document_add",
                 new=name, summary=f"Added required document #{new_id}")
    return int(new_id)


def toggle_document(doc_id: int) -> dict[str, Any] | None:
    now = _now()
    with _conn() as conn:
        old = conn.execute("SELECT * FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        if not old:
            return None
        old = dict(old)
        new_done = 0 if old["completed"] else 1
        completed_at = now if new_done else None
        with db.transaction(conn) as t:
            t.execute(
                """UPDATE scholarship_documents
                   SET completed = ?, completed_at = ?, updated_at = ? WHERE id = ?""",
                (new_done, completed_at, now, doc_id))
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (now, old["scholarship_id"]))
            _log(t, "scholarship", old["scholarship_id"], "document_toggle",
                 field_name=f"document:{doc_id}", old=old["completed"], new=new_done,
                 summary=f"Document {old['name']}: {'completed' if new_done else 'marked incomplete'}")
        row = conn.execute("SELECT * FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None


def get_document(doc_id: int) -> dict[str, Any] | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None


def document_scholarship_id(doc_id: int) -> str | None:
    with _conn() as conn:
        row = conn.execute("SELECT scholarship_id FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        return row[0] if row else None


def deadline_scholarship_id(deadline_id: int) -> str | None:
    with _conn() as conn:
        row = conn.execute("SELECT scholarship_id FROM program_deadlines WHERE id = ?", (deadline_id,)).fetchone()
        return row[0] if row else None


def funding_scholarship_id(funding_id: int) -> str | None:
    with _conn() as conn:
        row = conn.execute("SELECT scholarship_id FROM scholarship_funding WHERE id = ?", (funding_id,)).fetchone()
        return row[0] if row else None


def update_document(doc_id: int, data: dict[str, Any]) -> bool:
    with _conn() as conn:
        old = conn.execute("SELECT * FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        if not old:
            return False
        old = dict(old)
        updates: dict[str, Any] = {}
        if "name" in data:
            name = _s(data.get("name"))
            if not name:
                raise ValidationError("Document name is required.")
            if name != old["name"]:
                dup = conn.execute(
                    "SELECT 1 FROM scholarship_documents WHERE scholarship_id = ? AND lower(name) = lower(?) AND id <> ?",
                    (old["scholarship_id"], name, doc_id)).fetchone()
                if dup:
                    raise ValidationError(f"Document {name!r} already exists for this scholarship.")
            updates["name"] = name
        if "notes" in data:
            updates["notes"] = _s(data.get("notes"))
        if "doc_type" in data:
            updates["doc_type"] = _s(data.get("doc_type"))
        if "submission_status" in data:
            status = _s(data.get("submission_status")) or "not_started"
            if status not in DOCUMENT_SUBMISSION_STATUSES:
                raise ValidationError("Invalid document submission status.")
            updates["submission_status"] = status
        if data.get("completed") is not None:
            done = 1 if str(data.get("completed")).lower() in ("1", "true", "on", "yes") else 0
            if done != old["completed"]:
                updates["completed"] = done
                updates["completed_at"] = _now() if done else None
        changes = {k: v for k, v in updates.items() if _s(old.get(k)) != _s(v)}
        if not changes:
            return True
        changes["updated_at"] = _now()
        cols = list(changes.keys())
        with db.transaction(conn) as t:
            t.execute(f"UPDATE scholarship_documents SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                      [changes[c] for c in cols] + [doc_id])
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (_now(), old["scholarship_id"]))
            for field in changes:
                if field in old and _s(old.get(field)) != _s(changes[field]):
                    _log(t, "scholarship", old["scholarship_id"], "document_update",
                         field_name=f"document:{doc_id}:{field}", old=old.get(field),
                         new=changes[field], summary=f"Updated document {old['name']!r}")
    return True


def delete_document(doc_id: int) -> bool:
    with _conn() as conn:
        old = conn.execute("SELECT * FROM scholarship_documents WHERE id = ?", (doc_id,)).fetchone()
        if not old:
            return False
        old = dict(old)
        with db.transaction(conn) as t:
            t.execute("DELETE FROM scholarship_documents WHERE id = ?", (doc_id,))
            t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                      (_now(), old["scholarship_id"]))
            _log(t, "scholarship", old["scholarship_id"], "document_delete",
                 old=old["name"], summary=f"Deleted document #{doc_id}")
    return True


# --- professor matches -------------------------------------------------------

def professor_options(search: str = "") -> list[dict[str, Any]]:
    with _conn() as conn:
        params: list[Any] = []
        where = ""
        if search:
            where = "WHERE p.professor LIKE ? ESCAPE '\\' OR p.university LIKE ? ESCAPE '\\' OR p.id LIKE ? ESCAPE '\\'"
            params = [f"%{db._escape_like(search)}%"] * 3
        rows = conn.execute(
            f"""SELECT p.id, p.professor, p.university, p.location_country, p.status,
                       p.masters_recommendation, p.final_score_masters
                FROM professors p {where}
                ORDER BY p.professor COLLATE NOCASE LIMIT 300""", params).fetchall()
        return [dict(r) for r in rows]


def _clean_link(data: dict[str, Any]) -> dict[str, str]:
    supervision = _s(data.get("supervision_status")) or "unconfirmed"
    if supervision not in SUPERVISION_STATUSES:
        raise ValidationError("Invalid supervision status.")
    evidence = _s(data.get("evidence"))
    if supervision == "confirmed" and len(evidence) < 8:
        raise ValidationError(
            "Confirmed supervision needs evidence text (for example the official page or email date). "
            "A research match alone is not confirmed supervision.")
    confidence = _s(data.get("match_confidence")) or "research_match"
    if confidence not in ("scored_plan", "institution_match", "manual", "research_match"):
        raise ValidationError("Invalid match confidence.")
    return {
        "fit_explanation": _s(data.get("fit_explanation")),
        "research_areas": _s(data.get("research_areas")),
        "evidence": evidence,
        "match_confidence": confidence,
        "match_status": "research_match",
        "supervision_status": supervision,
    }


def add_scholarship_professor(scholarship_id: str, data: dict[str, Any]) -> bool:
    professor_id = _s(data.get("professor_id"))
    if not professor_id:
        raise ValidationError("Select a professor.")
    clean = _clean_link(data)
    now = _now()
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        if not t.execute("SELECT 1 FROM scholarships WHERE id = ?", (scholarship_id,)).fetchone():
            raise ValidationError("Scholarship not found.")
        if not t.execute("SELECT 1 FROM professors WHERE id = ?", (professor_id,)).fetchone():
            raise ValidationError("Professor not found in the database.")
        if t.execute("SELECT 1 FROM scholarship_professors WHERE scholarship_id = ? AND professor_id = ?",
                     (scholarship_id, professor_id)).fetchone():
            raise ValidationError("This professor is already linked to the scholarship.")
        t.execute(
            """INSERT INTO scholarship_professors
               (scholarship_id, professor_id, fit_explanation, research_areas, evidence,
                match_confidence, match_status, supervision_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (scholarship_id, professor_id, clean["fit_explanation"], clean["research_areas"],
             clean["evidence"], clean["match_confidence"], clean["match_status"],
             clean["supervision_status"], now, now))
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (now, scholarship_id))
        _log(t, "scholarship", scholarship_id, "professor_add", new=professor_id,
             summary=f"Linked professor {professor_id}")
    return True


def update_scholarship_professor(scholarship_id: str, professor_id: str, data: dict[str, Any]) -> bool:
    clean = _clean_link(data)
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute(
            "SELECT * FROM scholarship_professors WHERE scholarship_id = ? AND professor_id = ?",
            (scholarship_id, professor_id)).fetchone()
        if not old:
            return False
        old = dict(old)
        changes = {k: v for k, v in clean.items() if _s(old.get(k)) != _s(v)}
        if not changes:
            return True
        now = _now()
        changes["updated_at"] = now
        cols = list(changes.keys())
        t.execute(
            f"""UPDATE scholarship_professors SET {', '.join(f'{c} = ?' for c in cols)}
                WHERE scholarship_id = ? AND professor_id = ?""",
            [changes[c] for c in cols] + [scholarship_id, professor_id])
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (now, scholarship_id))
        for field in clean:
            if field in changes:
                _log(t, "scholarship", scholarship_id, "professor_update",
                     field_name=f"professor:{professor_id}:{field}", old=old.get(field),
                     new=changes[field], summary=f"Updated professor link {professor_id}")
    return True


def remove_scholarship_professor(scholarship_id: str, professor_id: str) -> bool:
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute(
            "SELECT 1 FROM scholarship_professors WHERE scholarship_id = ? AND professor_id = ?",
            (scholarship_id, professor_id)).fetchone()
        if not old:
            return False
        t.execute("DELETE FROM scholarship_professors WHERE scholarship_id = ? AND professor_id = ?",
                  (scholarship_id, professor_id))
        t.execute("UPDATE scholarships SET updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (_now(), scholarship_id))
        _log(t, "scholarship", scholarship_id, "professor_remove", old=professor_id,
                 summary=f"Removed professor link {professor_id}")
    return True


def links_for_professor(professor_id: str) -> list[dict[str, Any]]:
    """Scholarship links for one professor, read with a live SQL join."""
    try:
        with _conn() as conn:
            rows = conn.execute(
                """SELECT sp.scholarship_id, sp.fit_explanation, sp.research_areas,
                          sp.match_confidence, sp.match_status, sp.supervision_status,
                          s.name AS scholarship_name, s.university, s.country,
                          s.verification_status, s.application_status, s.funding_level,
                          (SELECT MIN(pd.deadline_date) FROM program_deadlines pd
                             WHERE pd.scholarship_id = s.id AND pd.deadline_date >= date('now')) AS next_deadline
                   FROM scholarship_professors sp
                   JOIN scholarships s ON s.id = sp.scholarship_id
                   WHERE sp.professor_id = ? AND s.archived = 0
                   ORDER BY s.id""", (professor_id,)).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def list_links_grouped() -> dict[str, dict[str, Any]]:
    """All professor-scholarship links for /scholarship-links (DB joins, no CSV)."""
    try:
        with _conn() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT sp.scholarship_id, sp.professor_id, sp.fit_explanation,
                          sp.research_areas, sp.evidence, sp.match_confidence,
                          sp.match_status, sp.supervision_status,
                          p.professor AS professor_name, p.university AS professor_university,
                          p.location_country AS professor_country, p.status AS outreach_status,
                          s.name AS scholarship_name, s.university AS programme_university,
                          s.country, s.verification_status, s.application_status,
                          s.funding_level,
                          (SELECT MIN(pd.deadline_date) FROM program_deadlines pd
                             WHERE pd.scholarship_id = s.id AND pd.deadline_date >= date('now')) AS next_deadline
                   FROM scholarship_professors sp
                   JOIN professors p ON p.id = sp.professor_id
                   JOIN scholarships s ON s.id = sp.scholarship_id
                   WHERE s.archived = 0
                   ORDER BY p.professor COLLATE NOCASE, sp.scholarship_id""").fetchall()]
    except sqlite3.OperationalError:
        return {}
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        grp = grouped.setdefault(row["professor_id"], {
            "professor_id": row["professor_id"],
            "professor_name": row["professor_name"],
            "university": row["professor_university"],
            "country": row["professor_country"],
            "outreach_status": row["outreach_status"],
            "links": [],
        })
        grp["links"].append(row)
    return grouped


# --- internships -------------------------------------------------------------

def _clean_internship_payload(data: dict[str, Any], *,
                              existing: dict[str, Any] | None = None) -> dict[str, Any]:
    clean = _clean_internship_data(data, existing=existing)
    if "amount_value" in clean:
        raw = _s(clean.get("amount_value"))
        if raw:
            try:
                clean["amount_value"] = float(raw.replace(",", ""))
            except ValueError:
                raise ValidationError("Amount value must be a number.") from None
        else:
            clean["amount_value"] = None
    for f in ("currency",):
        if f in clean and clean[f]:
            clean[f] = clean[f].upper()
    if "currency" in clean and clean["currency"]:
        clean["currency"] = clean["currency"].upper()
    if "frequency" in clean and clean["frequency"]:
        clean["frequency"] = clean["frequency"].lower()
    if "mode" in clean and clean["mode"]:
        low = clean["mode"].lower()
        clean["mode"] = "on-site" if "on-site" in low or "onsite" in low else ("remote" if "remote" in low else ("hybrid" if "hybrid" in low else low))
    return clean


def internship_stats() -> dict[str, int]:
    with _conn() as conn:
        one = lambda sql: conn.execute(sql).fetchone()[0]
        return {
            "total": one("SELECT COUNT(*) FROM internships WHERE archived = 0"),
            "enrollment_required": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND enrollment_requirements IS NOT NULL AND enrollment_requirements <> ''"),
            "open": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND status = 'open'"),
            "rolling": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND status = 'rolling'"),
            "closed": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND status IN ('closed','passed')"),
            "paid": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND paid = 'paid'"),
            "travel": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND travel_support IS NOT NULL AND travel_support <> '' AND lower(travel_support) NOT LIKE 'none%'"),
            "remote": one("SELECT COUNT(*) FROM internships WHERE archived = 0 AND mode = 'remote'"),
            "archived": one("SELECT COUNT(*) FROM internships WHERE archived = 1"),
        }


def list_internships(*, search: str = "", filters: dict[str, str] | None = None,
                     sort: str = "", direction: str = "asc") -> list[dict[str, Any]]:
    filters = filters or {}
    where = []
    params: list[Any] = []
    if filters.get("archived") == "1":
        where.append("archived = 1")
    else:
        where.append("archived = 0")
    if search:
        like = f"%{db._escape_like(search)}%"
        where.append(
            "(id LIKE ? ESCAPE '\\' OR position LIKE ? ESCAPE '\\' OR organization LIKE ? ESCAPE '\\' "
            "OR country LIKE ? ESCAPE '\\' OR field LIKE ? ESCAPE '\\' OR notes LIKE ? ESCAPE '\\')"
        )
        params.extend([like] * 6)
    for key, col in (("mode", "mode"), ("status", "status"), ("paid", "paid"),
                     ("verification", "verification_status"), ("country", "country")):
        if filters.get(key):
            where.append(f"{col} = ?")
            params.append(filters[key])
    sort_map = {
        "id": "id", "organization": "organization COLLATE NOCASE",
        "position": "position COLLATE NOCASE", "country": "country COLLATE NOCASE",
        "deadline": "deadline_date", "status": "status", "mode": "mode",
    }
    key = sort_map.get(sort or "")
    if key:
        order = f"{key} {'DESC' if direction == 'desc' else 'ASC'}, id"
    else:
        order = ("CASE status WHEN 'open' THEN 0 WHEN 'rolling' THEN 1 WHEN 'upcoming' THEN 2 "
                 "WHEN 'closed' THEN 3 ELSE 4 END, deadline_date IS NULL, deadline_date, id")
    sql = f"SELECT * FROM internships WHERE {' AND '.join(where)} ORDER BY {order}"
    with _conn() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def internship_filter_options() -> dict[str, list[str]]:
    with _conn() as conn:
        col = lambda sql: [r[0] for r in conn.execute(sql).fetchall() if r[0]]
        return {
            "mode": INTERNSHIP_MODES,
            "status": INTERNSHIP_STATUSES,
            "paid": INTERNSHIP_PAID,
            "verification_status": VERIFICATION_STATUSES,
            "country": col("SELECT DISTINCT country FROM internships WHERE country IS NOT NULL AND country <> '' ORDER BY country COLLATE NOCASE"),
        }


def get_internship(internship_id: str) -> dict[str, Any] | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM internships WHERE id = ?", (internship_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["version"] = _row_version(data)
        data["history"] = history_for("internship", internship_id, conn=conn)
        return data


def create_internship(data: dict[str, Any], *, changed_by: str = "dashboard") -> str:
    if not _s(data.get("position")):
        raise ValidationError("Position title is required.")
    clean = _clean_internship_payload(data)
    clean.pop("id", None)
    now = _now()
    with _conn() as conn:
        new_id = _s(data.get("id")).upper()
        if not new_id:
            rows = conn.execute("SELECT id FROM internships WHERE id LIKE 'INT-%'").fetchall()
            nums = [int(m.group(1)) for (v,) in rows if (m := re.match(r"^INT-(\d+)$", v or ""))]
            new_id = f"INT-{max(nums, default=0) + 1:03d}"
        if not re.match(r"^[A-Z0-9][A-Z0-9_-]{1,39}$", new_id):
            raise ValidationError("ID must be 2-40 characters: letters, digits, dash or underscore.")
        if conn.execute("SELECT 1 FROM internships WHERE id = ?", (new_id,)).fetchone():
            raise ValidationError(f"Internship ID {new_id} already exists.")
        clean["id"] = new_id
        clean["created_at"] = now
        clean["updated_at"] = now
        clean["manually_edited"] = 1
        clean.setdefault("mode", "on-site")
        clean.setdefault("paid", "unknown")
        clean.setdefault("status", "open")
        clean.setdefault("verification_status", "unverified")
        cols = list(clean.keys())
        with db.transaction(conn) as t:
            t.execute(f"INSERT INTO internships ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                      [clean[c] for c in cols])
            _log(t, "internship", new_id, "create", summary="Created from dashboard", changed_by=changed_by)
    return new_id


def update_internship(internship_id: str, data: dict[str, Any], *,
                      expected_version: str | None = None,
                      changed_by: str = "dashboard") -> list[str]:
    with _conn() as conn, db.transaction(conn, immediate=True) as t:
        old = t.execute("SELECT * FROM internships WHERE id = ?", (internship_id,)).fetchone()
        if not old:
            raise ValidationError("Internship not found.")
        old = dict(old)
        if (expected_version and _row_version(old) != _s(expected_version)):
            raise ValidationError(
                "This internship changed since you opened the form. Reload the page and re-apply your edits.")
        clean = _clean_internship_payload(data, existing=old)
        changes = {k: v for k, v in clean.items()
                   if k in INTERNSHIP_FIELDS and _s(old.get(k)) != _s(v)}
        if not changes:
            return []
        changes["updated_at"] = _now()
        changes["manually_edited"] = 1
        cols = list(changes.keys())
        t.execute(f"UPDATE internships SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                  [changes[c] for c in cols] + [internship_id])
        for field in clean:
            if field in changes:
                _log(t, "internship", internship_id, "update", field_name=field,
                     old=old.get(field), new=changes[field], changed_by=changed_by)
    return sorted(k for k in changes if k not in ("updated_at", "manually_edited"))


def set_internship_archived(internship_id: str, archived: bool = True) -> bool:
    now = _now()
    with _conn() as conn, db.transaction(conn) as t:
        row = t.execute("SELECT archived FROM internships WHERE id = ?", (internship_id,)).fetchone()
        if not row:
            return False
        t.execute("UPDATE internships SET archived = ?, updated_at = ?, manually_edited = 1 WHERE id = ?",
                  (1 if archived else 0, now, internship_id))
        _log(t, "internship", internship_id, "archive" if archived else "unarchive",
             field_name="archived", old=row[0], new=1 if archived else 0)
    return True
