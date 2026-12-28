"""Strictly read-only SQLite preflight diagnostic report for Academiq.

Opens the target database via SQLite URI `mode=ro` plus `PRAGMA query_only=ON`.
Never modifies, creates, checkpoints, migrates, or repairs any database.
Never emits raw Gmail IDs, emails, professor names, or free-text funding notes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

# Allow running directly from scripts/ without editable install on sys.path.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from academiq import migrations, schema
from academiq.dashboard import db as dashboard_db
from academiq.dashboard import scholarships_db as sdb

_PROTECTED_EXTENSION_TABLES: tuple[str, ...] = (
    "change_log",
    "opportunity_claims",
    "quality_findings",
    "record_workflow",
    "source_checks",
    "operational_checks",
    "quality_runs",
)

_LOGICAL_FKS: list[tuple[str, str, str, str]] = [
    ("status_history", "professor_id", "professors", "id"),
    ("evidence", "professor_id", "professors", "id"),
    ("sources", "professor_id", "professors", "id"),
    ("agent_tasks", "professor_id", "professors", "id"),
    ("paper_recommendations", "professor_id", "professors", "id"),
    ("positions", "professor_id", "professors", "id"),
    ("applications", "program_id", "university_programs", "id"),
    ("applications", "scholarship_id", "scholarships", "id"),
    ("application_professors", "application_id", "applications", "id"),
    ("application_professors", "professor_id", "professors", "id"),
    ("application_events", "application_id", "applications", "id"),
    ("scholarships", "university_program_id", "university_programs", "id"),
    ("scholarships", "import_run_id", "funding_imports", "id"),
    ("scholarship_funding", "scholarship_id", "scholarships", "id"),
    ("scholarship_documents", "scholarship_id", "scholarships", "id"),
    ("scholarship_professors", "scholarship_id", "scholarships", "id"),
    ("scholarship_professors", "professor_id", "professors", "id"),
    ("internships", "import_run_id", "funding_imports", "id"),
    ("program_deadlines", "university_program_id", "university_programs", "id"),
    ("program_deadlines", "scholarship_id", "scholarships", "id"),
    ("discovery_runs", "source_id", "discovery_sources", "id"),
    ("discovery_candidates", "source_id", "discovery_sources", "id"),
    ("discovery_candidates", "run_id", "discovery_runs", "id"),
    ("discovery_candidates", "duplicate_of", "discovery_candidates", "id"),
    ("discovery_claims", "candidate_id", "discovery_candidates", "id"),
    ("discovery_source_documents", "source_id", "discovery_sources", "id"),
    ("discovery_review_history", "candidate_id", "discovery_candidates", "id"),
]

_ENUM_CHECKS: list[tuple[str, str, set[str]]] = [
    ("professors", "status", set(schema._PROFESSOR_STATUSES)),
    ("professors", "stage", {"triaged", "deep_reviewed"}),
    ("applications", "status", set(dashboard_db.APPLICATION_STATUS_TAXONOMY)),
    ("discovery_candidates", "review_status", {"pending", "needs_review", "needs_evidence", "approved", "rejected", "deferred", "duplicate"}),
    ("discovery_candidates", "match_confidence", {"new", "possible", "confident"}),
    ("discovery_candidates", "degree_track", {"masters", "phd", "both", "postdoc", "undergrad", "unknown"}),
    ("discovery_runs", "status", {"running", "completed", "completed_with_errors", "failed"}),
    ("discovery_runs", "track_filter", {"masters", "phd", "both"}),
    ("scholarships", "verification_status", set(sdb.VERIFICATION_STATUSES)),
    ("scholarships", "application_status", set(sdb.APPLICATION_STATUSES)),
    ("scholarships", "funding_level", set(sdb.FUNDING_LEVELS)),
    ("scholarships", "funding_category", set(sdb.FUNDING_CATEGORIES)),
    ("scholarships", "eligibility_status", set(sdb.ELIGIBILITY_STATUSES)),
    ("scholarship_documents", "submission_status", set(sdb.DOCUMENT_SUBMISSION_STATUSES)),
    ("internships", "status", set(sdb.INTERNSHIP_STATUSES)),
    ("internships", "mode", set(sdb.INTERNSHIP_MODES)),
    ("internships", "paid", set(sdb.INTERNSHIP_PAID)),
]


def _hash_token(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8", errors="replace")).hexdigest()[:12]


def _norm_sql(sql: str | None) -> str:
    if not sql:
        return ""
    return re.sub(r"\s+", " ", sql).strip().rstrip(";").lower()


def _sqlite_ro_uri(resolved: Path) -> str:
    """Build a read-only SQLite URI preserving Windows drive letters, UNC paths, and reserved chars."""
    posix = resolved.as_posix()
    encoded = quote(posix, safe="/:")
    if posix.startswith("//"):
        # UNC path //server/share/dir/db.sqlite -> file:////server/share/dir/db.sqlite?mode=ro
        return f"file://{encoded}?mode=ro"
    if not encoded.startswith("/"):
        encoded = "/" + encoded
    return f"file:{encoded}?mode=ro"


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Database file not found: {resolved}")
    uri = _sqlite_ro_uri(resolved)
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        qo = int(conn.execute("PRAGMA query_only").fetchone()[0])
        if qo != 1:
            raise sqlite3.OperationalError("PRAGMA query_only could not be enforced")
    except Exception:
        conn.close()
        raise
    return conn


def _canonical_columns_map() -> dict[str, set[str]]:
    mem = sqlite3.connect(":memory:")
    try:
        schema.create_all(mem)
        tables = [
            r[0] for r in mem.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        return {
            t: {r[1] for r in mem.execute(f'PRAGMA table_info("{t}")').fetchall()}
            for t in tables
        }
    finally:
        mem.close()


def _canonical_objects_sql() -> tuple[dict[str, str], dict[str, str]]:
    idx_sql: dict[str, str] = {}
    trg_sql: dict[str, str] = {}
    for stmt in schema.INDEXES:
        m = re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", stmt, re.I)
        if m:
            # SQLite omits IF NOT EXISTS when persisting DDL in sqlite_master.
            canonical = re.sub(r"(\bINDEX)\s+IF\s+NOT\s+EXISTS\b", r"\1", stmt, count=1, flags=re.I)
            idx_sql[m.group(1)] = _norm_sql(canonical)
    for stmt in schema.CONSTRAINTS:
        m = re.search(r"CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", stmt, re.I)
        if m:
            canonical = re.sub(r"(\bTRIGGER)\s+IF\s+NOT\s+EXISTS\b", r"\1", stmt, count=1, flags=re.I)
            trg_sql[m.group(1)] = _norm_sql(canonical)
    return idx_sql, trg_sql


def _classify_un_guaranteed(text: str, source_field: str) -> str:
    low = (text or "").lower().strip()
    if source_field in ("glorno_funding_summary", "excluded_reason") or not low:
        return "likely_unknown"
    if any(k in low for k in ("not stated", "not specified", "not explicitly", "not confirmed", "tbd", "unclear", "verify")):
        return "likely_unknown"
    if low.startswith(("none", "not covered", "not included", "not provided", "not available")) or any(
        k in low for k in ("not covered", "not included", "not provided", "not available")
    ):
        return "likely_not_covered"
    if any(k in low for k in ("conditional", "not guaranteed", "may vary", "selective", "subject to", "upon admission", "if selected", "contingent")):
        return "likely_conditional"
    return "likely_unknown"


def _compute_migrations_diff(mig_rows: list[dict[str, Any]]) -> dict[str, Any]:
    expected = {name: ver for name, _fn, ver in migrations.STEPS}
    actual = {str(r["name"]): r.get("version") for r in mig_rows}
    missing = sorted(name for name in expected if name not in actual)
    outdated: list[dict[str, Any]] = []
    ahead: list[dict[str, Any]] = []
    invalid_versions: list[dict[str, Any]] = []
    for name in sorted(expected):
        if name not in actual:
            continue
        raw_v = actual[name]
        if raw_v is None:
            outdated.append({"name": name, "actual_version": None, "expected_version": expected[name]})
            continue
        try:
            int_v = int(raw_v)
        except (TypeError, ValueError):
            invalid_versions.append({"name": name, "actual_version": raw_v, "expected_version": expected[name]})
            continue
        if int_v < expected[name]:
            outdated.append({"name": name, "actual_version": int_v, "expected_version": expected[name]})
        elif int_v > expected[name]:
            ahead.append({"name": name, "actual_version": int_v, "expected_version": expected[name]})
    extra = [
        {"name": name, "version": actual[name]}
        for name in sorted(actual)
        if name not in expected
    ]
    return {
        "missing_steps": missing,
        "outdated_steps": outdated,
        "ahead_steps": ahead,
        "invalid_versions": invalid_versions,
        "extra_steps": extra,
    }


def run_preflight(db_path: str | Path) -> dict[str, Any]:
    path = Path(db_path)
    conn = _ro_connect(path)
    try:
        query_only = int(conn.execute("PRAGMA query_only").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        integrity_check = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
        fk_violations_raw = conn.execute("PRAGMA foreign_key_check").fetchall()
        fk_violations_summary: dict[str, int] = {}
        for v in fk_violations_raw:
            key = f"{v[0]}->{v[2]}"
            fk_violations_summary[key] = fk_violations_summary.get(key, 0) + 1

        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        views = sorted(
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            ).fetchall()
        )
        col_map = {
            t: {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()}
            for t in tables
        }

        canon_cols = _canonical_columns_map()
        canon_set = set(canon_cols)
        ext_set = set(_PROTECTED_EXTENSION_TABLES)
        table_classification = {
            "canonical": sorted(tables & canon_set),
            "protected_extension": sorted(tables & ext_set),
            "unexpected": sorted(tables - canon_set - ext_set),
            "missing_canonical": sorted(canon_set - tables),
        }

        # Protected extension inventory (metadata & counts only — zero row payloads)
        protected_extensions: dict[str, Any] = {}
        for t in sorted(tables & ext_set):
            row_count = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
            fk_list = [
                {"table": fk[2], "from": fk[3], "to": fk[4], "on_delete": fk[6]}
                for fk in conn.execute(f'PRAGMA foreign_key_list("{t}")').fetchall()
            ]
            idx_list = sorted(
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL AND LOWER(tbl_name)=LOWER(?)",
                    (t,),
                ).fetchall()
            )
            trg_list = sorted(
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL AND LOWER(tbl_name)=LOWER(?)",
                    (t,),
                ).fetchall()
            )
            protected_extensions[t] = {
                "rows": row_count,
                "columns": [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()],
                "foreign_keys": fk_list,
                "indexes": idx_list,
                "triggers": trg_list,
            }
        attached_ext_triggers: dict[str, list[str]] = {}
        for name, tbl in conn.execute(
            r"SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL AND name LIKE 'trg\_cl\_%' ESCAPE '\' ORDER BY tbl_name, name"
        ).fetchall():
            attached_ext_triggers.setdefault(tbl, []).append(name)

        # 1. Duplicate Gmail message IDs & Gmail hygiene audit (hashed IDs only — no raw Gmail IDs)
        dup_per_prof: list[dict[str, Any]] = []
        dup_global: list[dict[str, Any]] = []
        gmail_audit = {
            "total": 0,
            "null_gmail_id": 0,
            "non_null_gmail_id": 0,
            "whitespace_or_empty_gmail_id": 0,
            "duplicate_global_groups": 0,
            "duplicate_per_prof_groups": 0,
        }
        _ws_trim = "TRIM(gmail_message_id, ' ' || char(9, 10, 13, 160))"
        if "status_history" in tables and "gmail_message_id" in col_map["status_history"]:
            sh_cols = col_map["status_history"]
            gmail_audit["total"] = int(conn.execute("SELECT COUNT(*) FROM status_history").fetchone()[0])
            gmail_audit["null_gmail_id"] = int(conn.execute("SELECT COUNT(*) FROM status_history WHERE gmail_message_id IS NULL").fetchone()[0])
            gmail_audit["non_null_gmail_id"] = gmail_audit["total"] - gmail_audit["null_gmail_id"]
            gmail_audit["whitespace_or_empty_gmail_id"] = int(
                conn.execute(f"SELECT COUNT(*) FROM status_history WHERE gmail_message_id IS NOT NULL AND {_ws_trim} = ''").fetchone()[0]
            )
            has_prof_id = "professor_id" in sh_cols
            has_status = "status" in sh_cols
            has_confirmed = "confirmed" in sh_cols
            has_rejected = "rejected" in sh_cols
            if has_prof_id:
                conflict_terms = []
                if has_confirmed:
                    conflict_terms.append("COUNT(DISTINCT COALESCE(confirmed, '__NULL__')) > 1")
                if has_rejected:
                    conflict_terms.append("COUNT(DISTINCT COALESCE(rejected, '__NULL__')) > 1")
                if has_status:
                    conflict_terms.append("COUNT(DISTINCT COALESCE(status, '__NULL__')) > 1")
                flag_expr = (
                    f"CASE WHEN {' OR '.join(conflict_terms)} THEN 1 ELSE 0 END AS has_flag_conflict"
                    if conflict_terms else "0 AS has_flag_conflict"
                )
                st_sel = "COUNT(DISTINCT COALESCE(status, '__NULL__')) AS distinct_statuses, GROUP_CONCAT(COALESCE(status, '<NULL>')) AS statuses," if has_status else "0 AS distinct_statuses, NULL AS statuses,"
                for r in conn.execute(
                    f"""SELECT professor_id, gmail_message_id, COUNT(*) AS count,
                               {st_sel}
                               {flag_expr}
                        FROM status_history
                        WHERE gmail_message_id IS NOT NULL AND {_ws_trim} != ''
                        GROUP BY professor_id, gmail_message_id
                        HAVING COUNT(*) > 1"""
                ).fetchall():
                    dup_per_prof.append({
                        "professor_id_hash": _hash_token(r["professor_id"]),
                        "gmail_id_hash": _hash_token(r["gmail_message_id"]),
                        "count": int(r["count"]),
                        "distinct_statuses": int(r["distinct_statuses"]),
                        "statuses": r["statuses"],
                        "has_flag_conflict": bool(r["has_flag_conflict"]),
                    })
                for r in conn.execute(
                    f"""SELECT gmail_message_id, COUNT(*) AS count,
                               COUNT(DISTINCT professor_id) AS distinct_professors
                        FROM status_history
                        WHERE gmail_message_id IS NOT NULL AND {_ws_trim} != ''
                        GROUP BY gmail_message_id
                        HAVING COUNT(*) > 1"""
                ).fetchall():
                    dup_global.append({
                        "gmail_id_hash": _hash_token(r["gmail_message_id"]),
                        "count": int(r["count"]),
                        "distinct_professors": int(r["distinct_professors"]),
                    })
                gmail_audit["duplicate_global_groups"] = len(dup_global)
                gmail_audit["duplicate_per_prof_groups"] = len(dup_per_prof)

        # 2. Orphaned logical relationships
        orphans: dict[str, int] = {}
        for child, fk_col, parent, pk_col in _LOGICAL_FKS:
            if child not in tables or parent not in tables:
                continue
            if fk_col not in col_map[child] or pk_col not in col_map[parent]:
                continue
            cnt = int(conn.execute(
                f"""SELECT COUNT(*) FROM "{child}" c
                    WHERE c."{fk_col}" IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM "{parent}" p WHERE p."{pk_col}" = c."{fk_col}")"""
            ).fetchone()[0])
            if cnt:
                orphans[f"{child}.{fk_col}->{parent}.{pk_col}"] = cnt

        # 3. Schema migrations version distribution & diff vs migrations.STEPS
        mig_info: dict[str, Any] = {"table_exists": "schema_migrations" in tables, "has_version_col": False, "rows": []}
        if "schema_migrations" in tables:
            mig_info["has_version_col"] = "version" in col_map["schema_migrations"]
            sel = (
                "SELECT name, applied_at, version FROM schema_migrations ORDER BY name"
                if mig_info["has_version_col"]
                else "SELECT name, applied_at, NULL AS version FROM schema_migrations ORDER BY name"
            )
            mig_info["rows"] = [dict(r) for r in conn.execute(sel).fetchall()]
        migrations_diff = _compute_migrations_diff(mig_info["rows"])

        # 4. Invalid enum values
        invalid_enums: dict[str, dict[str, int]] = {}
        for tbl, col, allowed in _ENUM_CHECKS:
            if tbl not in tables or col not in col_map[tbl]:
                continue
            bad: dict[str, int] = {}
            for val, cnt in conn.execute(
                f'SELECT "{col}", COUNT(*) FROM "{tbl}" WHERE "{col}" IS NOT NULL GROUP BY "{col}"'
            ).fetchall():
                if val not in allowed:
                    k = str(val)
                    bad[k] = bad.get(k, 0) + int(cnt)
            if bad:
                invalid_enums[f"{tbl}.{col}"] = bad

        # 5. Funding ambiguity (guarded for partial legacy schemas)
        funding_amb: dict[str, Any] = {"guaranteed_1": 0, "likely_not_covered": 0, "likely_conditional": 0, "likely_unknown": 0}
        if "scholarship_funding" in tables:
            sf_cols = col_map["scholarship_funding"]
            req_cols = {"guaranteed", "description", "amount_text", "source_field"}
            if req_cols <= sf_cols:
                for row in conn.execute(
                    "SELECT guaranteed, description, amount_text, source_field FROM scholarship_funding"
                ).fetchall():
                    if row["guaranteed"] == 1:
                        funding_amb["guaranteed_1"] += 1
                    else:
                        bucket = _classify_un_guaranteed(
                            f"{row['description'] or ''} {row['amount_text'] or ''}",
                            row["source_field"] or "",
                        )
                        funding_amb[bucket] += 1
            else:
                funding_amb["skipped_missing_columns"] = sorted(req_cols - sf_cols)

        # 6. Deadline references
        deadlines = {"total": 0, "programme_only": 0, "scholarship_linked": 0, "missing_program_parent": 0, "missing_scholarship_parent": 0}
        if "program_deadlines" in tables:
            deadlines["total"] = int(conn.execute("SELECT COUNT(*) FROM program_deadlines").fetchone()[0])
            if "scholarship_id" in col_map["program_deadlines"]:
                deadlines["programme_only"] = int(conn.execute("SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id IS NULL").fetchone()[0])
                deadlines["scholarship_linked"] = int(conn.execute("SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id IS NOT NULL").fetchone()[0])
            deadlines["missing_program_parent"] = orphans.get("program_deadlines.university_program_id->university_programs.id", 0)
            deadlines["missing_scholarship_parent"] = orphans.get("program_deadlines.scholarship_id->scholarships.id", 0)

        # 7. Trigger and index presence + DDL drift vs canonical schema
        exp_idx_sql, exp_trg_sql = _canonical_objects_sql()
        cur_idx_map = {
            r[0]: _norm_sql(r[1])
            for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL").fetchall()
        }
        cur_trg_map = {
            r[0]: _norm_sql(r[1])
            for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL").fetchall()
        }
        exp_idx, exp_trg = set(exp_idx_sql), set(exp_trg_sql)
        cur_idx, cur_trg = set(cur_idx_map), set(cur_trg_map)
        index_sql_drift = sorted(
            name for name in (exp_idx & cur_idx)
            if exp_idx_sql[name] != cur_idx_map[name]
        )
        trigger_sql_drift = sorted(
            name for name in (exp_trg & cur_trg)
            if exp_trg_sql[name] != cur_trg_map[name]
        )
        objects = {
            "missing_indexes": sorted(exp_idx - cur_idx),
            "extra_indexes": sorted(cur_idx - exp_idx),
            "missing_triggers": sorted(exp_trg - cur_trg),
            "extra_triggers": sorted(cur_trg - exp_trg),
            "index_sql_drift": index_sql_drift,
            "trigger_sql_drift": trigger_sql_drift,
        }

        # 8. AUTOINCREMENT sequence vs MAX(id)
        sequences: list[dict[str, Any]] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
            for name, seq in conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall():
                max_id = None
                if name in tables and "id" in col_map[name]:
                    max_id = conn.execute(f'SELECT MAX(id) FROM "{name}"').fetchone()[0]
                sequences.append({"table": name, "seq": seq, "max_id": max_id})

        # 9. Column drift vs canonical schema (extra legacy + missing canonical)
        legacy_cols: dict[str, list[str]] = {}
        missing_canonical_cols: dict[str, list[str]] = {}
        for t in sorted(tables):
            if t not in canon_cols:
                continue
            extra = sorted(col_map[t] - canon_cols[t])
            if extra:
                legacy_cols[t] = extra
            missing = sorted(canon_cols[t] - col_map[t])
            if missing:
                missing_canonical_cols[t] = missing

        # 10. Discovery confidence anomalies
        confidence_anomalies = 0
        if "discovery_candidates" in tables and "confidence" in col_map["discovery_candidates"]:
            confidence_anomalies = int(conn.execute(
                """SELECT COUNT(*) FROM discovery_candidates
                   WHERE confidence IS NOT NULL
                     AND (typeof(confidence) NOT IN ('integer', 'real') OR confidence < 0 OR confidence > 1)"""
            ).fetchone()[0])

        return {
            "database": str(path.resolve()),
            "read_only": query_only == 1,
            "query_only": query_only,
            "journal_mode": journal_mode,
            "integrity_check": integrity_check,
            "foreign_key_check": {"violation_count": len(fk_violations_raw), "by_table": fk_violations_summary},
            "table_classification": table_classification,
            "protected_extensions": protected_extensions,
            "attached_ext_triggers": attached_ext_triggers,
            "views": views,
            "gmail_audit": gmail_audit,
            "duplicate_gmail_per_professor": dup_per_prof,
            "duplicate_gmail_global": dup_global,
            "orphans": orphans,
            "schema_migrations": mig_info,
            "migrations_diff": migrations_diff,
            "invalid_enums": invalid_enums,
            "funding_ambiguity": funding_amb,
            "deadlines": deadlines,
            "objects": objects,
            "sequences": sequences,
            "legacy_extra_columns": legacy_cols,
            "missing_canonical_columns": missing_canonical_cols,
            "confidence_anomalies": confidence_anomalies,
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only Academiq SQLite preflight diagnostic")
    ap.add_argument("db_path", help="Path to a SQLite database or disposable copy")
    args = ap.parse_args(argv)
    try:
        report = run_preflight(args.db_path)
    except (FileNotFoundError, sqlite3.DatabaseError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
