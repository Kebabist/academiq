"""Idempotent, additive migrations for existing academiq databases.

Fresh databases get everything from schema.create_all(); these steps only
matter for databases created by earlier academiq versions (or imported
from other layouts). Each step checks whether it is needed before writing.
Applied step names are stored in schema_migrations so reruns skip them.
"""
from __future__ import annotations

import re
import sqlite3

from . import schema
import contextlib


class MigrationError(RuntimeError):
    """Raised when a migration step cannot be applied safely."""


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return column in cols


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _require_tables(conn: sqlite3.Connection, *tables: str) -> None:
    missing = [t for t in tables if not _table_exists(conn, t)]
    if missing:
        raise MigrationError(
            "Database is missing required legacy table(s): " + ", ".join(missing)
        )


def _legacy_status_rename(conn: sqlite3.Connection) -> None:
    """'new' was renamed to 'not_contacted'; keep both readable."""
    _require_tables(conn, "professors")
    row = conn.execute(
        "SELECT COUNT(*) FROM professors WHERE status = 'new'").fetchone()
    if row[0]:
        conn.execute("UPDATE professors SET status = 'not_contacted' WHERE status = 'new'")


def _normalize_rec_dashes(conn: sqlite3.Connection) -> None:
    """Recommendation vocabulary uses ' -- ' suffix separators; some rows
    ended up with em/en dashes. Normalize so badge rendering splits right."""
    for col in ("phd_recommendation", "masters_recommendation", "recommendation"):
        if not _column_exists(conn, "professors" if col != "recommendation" else "positions", col):
            continue
        table = "professors" if col != "recommendation" else "positions"
        conn.execute(
            f"""UPDATE {table} SET {col} = REPLACE(REPLACE(REPLACE({col},
                '\u2014', ' -- '), '\u2013', ' -- '), '  ', ' ')
                WHERE {col} LIKE '%\u2014%' OR {col} LIKE '%\u2013%'"""
        )


def _scholarships_schema(conn: sqlite3.Connection) -> None:
    """Add scholarship/funding/internship tables and deadline columns (additive)."""
    _require_tables(conn, "program_deadlines")
    for stmt in schema.SCHOLARSHIP_DDL:
        conn.execute(stmt)
    for col in ("deadline_time", "deadline_timezone", "scholarship_id"):
        if not _column_exists(conn, "program_deadlines", col):
            conn.execute(f"ALTER TABLE program_deadlines ADD COLUMN {col} TEXT")
    for stmt in schema.SCHOLARSHIP_INDEXES:
        conn.execute(stmt)


def _applications_scholarship_link(conn: sqlite3.Connection) -> None:
    """Link applications to scholarships (additive)."""
    if not _table_exists(conn, "applications"):
        return
    if not _column_exists(conn, "applications", "scholarship_id"):
        conn.execute("ALTER TABLE applications ADD COLUMN scholarship_id TEXT")


def _discovery_schema(conn: sqlite3.Connection) -> None:
    """Add academic-intelligence discovery staging tables, degree-track, and opportunity metadata columns."""
    for stmt in schema.DISCOVERY_DDL:
        conn.execute(stmt)
    if _table_exists(conn, "discovery_sources"):
        if not _column_exists(conn, "discovery_sources", "allowed_hosts"):
            conn.execute("ALTER TABLE discovery_sources ADD COLUMN allowed_hosts TEXT NOT NULL DEFAULT ''")
        if not _column_exists(conn, "discovery_sources", "is_custom"):
            conn.execute("ALTER TABLE discovery_sources ADD COLUMN is_custom INTEGER NOT NULL DEFAULT 0")
    if _table_exists(conn, "discovery_candidates"):
        if not _column_exists(conn, "discovery_candidates", "degree_track"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN degree_track TEXT NOT NULL DEFAULT 'unknown'")
            _backfill_discovery_tracks(conn)
        if not _column_exists(conn, "discovery_candidates", "application_url"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN application_url TEXT")
        if not _column_exists(conn, "discovery_candidates", "deadline_date"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN deadline_date TEXT")
        if not _column_exists(conn, "discovery_candidates", "opportunity_status"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN opportunity_status TEXT NOT NULL DEFAULT 'undated'")
        if not _column_exists(conn, "discovery_candidates", "first_seen_at"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN first_seen_at TEXT")
        if not _column_exists(conn, "discovery_candidates", "last_seen_at"):
            conn.execute("ALTER TABLE discovery_candidates ADD COLUMN last_seen_at TEXT")
        _backfill_discovery_opportunity_metadata(conn)
    if _table_exists(conn, "discovery_runs") and not _column_exists(conn, "discovery_runs", "track_filter"):
        conn.execute("ALTER TABLE discovery_runs ADD COLUMN track_filter TEXT DEFAULT 'both'")
    for stmt in schema.DISCOVERY_INDEXES:
        conn.execute(stmt)


def _backfill_discovery_opportunity_metadata(conn: sqlite3.Connection) -> None:
    """Conservatively backfill first_seen_at, last_seen_at, deadline_date, and opportunity_status.

    Only fills blank/default fields from already-stored columns and relevance_json;
    never fabricates historical observations or overwrites existing values.
    """
    import json
    from .discovery import normalize as N

    conn.execute(
        "UPDATE discovery_candidates SET first_seen_at = discovered_at "
        "WHERE (first_seen_at IS NULL OR first_seen_at = '') AND discovered_at IS NOT NULL AND discovered_at != ''"
    )
    conn.execute(
        "UPDATE discovery_candidates SET last_seen_at = COALESCE(NULLIF(updated_at, ''), discovered_at) "
        "WHERE (last_seen_at IS NULL OR last_seen_at = '') AND (updated_at IS NOT NULL OR discovered_at IS NOT NULL)"
    )
    rows = conn.execute(
        "SELECT id, entity_type, summary, relevance_json, payload_json, application_url, deadline_date, opportunity_status "
        "FROM discovery_candidates"
    ).fetchall()
    valid_statuses = {"open", "upcoming", "expired", "undated"}
    for r in rows:
        cid, et, summary, rel_raw, payload_raw, cur_app, cur_dl, cur_status = r
        try:
            rel = json.loads(rel_raw or "{}")
            if not isinstance(rel, dict):
                rel = {}
        except Exception:
            rel = {}
        try:
            payload = json.loads(payload_raw or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        dls = rel.get("deadline_signals") or []
        opp = (
            N.classify_opportunity_status(dls, str(summary or ""))
            if (et in ("scholarship", "funding", "internship", "research_position", "programme") and (dls or summary))
            else {"status": "undated", "deadline_date": None}
        )
        new_dl = cur_dl or opp.get("deadline_date")
        new_status = cur_status if cur_status in valid_statuses else "undated"
        if new_status == "undated":
            stored_status = str(rel.get("opportunity_status") or "").strip().lower()
            if stored_status in valid_statuses and stored_status != "undated":
                new_status = stored_status
            elif opp["status"] in valid_statuses:
                new_status = opp["status"]
        updates = []
        params = []
        if new_dl and not cur_dl:
            updates.append("deadline_date=?")
            params.append(new_dl)
        if new_status != (cur_status or "undated"):
            updates.append("opportunity_status=?")
            params.append(new_status)
        app_u = str(payload.get("application_url") or "").strip()[:1000]
        if app_u and not N.safe_href(app_u, allow_relative=False):
            app_u = ""
        if app_u and not cur_app:
            updates.append("application_url=?")
            params.append(app_u)
        if updates:
            params.append(cid)
            conn.execute(f"UPDATE discovery_candidates SET {', '.join(updates)} WHERE id=?", params)


def _backfill_discovery_tracks(conn: sqlite3.Connection) -> None:
    """Populate degree_track for pre-existing discovery_candidates from stored signals."""
    import json
    from .discovery import normalize as N

    valid = {"masters", "phd", "both", "postdoc", "undergrad", "unknown"}
    rows = conn.execute(
        "SELECT id, entity_type, name, summary, payload_json, relevance_json FROM discovery_candidates"
    ).fetchall()
    for r in rows:
        track = "unknown"
        try:
            rel = json.loads(r[5] or "{}")
            if isinstance(rel, dict):
                rt = str(rel.get("degree_track") or "").strip().lower()
                if rt in valid and rt != "unknown":
                    track = rt
                else:
                    old_status = ((rel.get("eligibility_signals") or {}).get("degree_level") or {}).get("status")
                    if old_status == "mentions_masters":
                        track = "masters"
                    elif old_status == "may_require_phd_or_doctoral":
                        track = "phd"
        except Exception:
            pass
        if track == "unknown":
            try:
                payload = json.loads(r[4] or "{}")
                pt = str(payload.get("degree_track") or payload.get("degree_level") or "").strip().lower() if isinstance(payload, dict) else ""
                if pt in valid and pt != "unknown":
                    track = pt
            except Exception:
                pass
        if track == "unknown" and r[1] in ("programme", "scholarship", "funding", "internship", "research_position"):
            detected = N.extract_degree_levels(f"{r[2] or ''} {r[3] or ''}")["track"]
            if detected in valid:
                track = detected
        conn.execute("UPDATE discovery_candidates SET degree_track=? WHERE id=?", (track, r[0]))


def _has_fk(conn: sqlite3.Connection, table: str, column: str,
            ref_table: str, on_delete: str) -> bool:
    for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall():
        if (row[2] == ref_table and row[3] == column
                and str(row[6] or "").upper() == on_delete.upper()):
            return True
    return False


def _canonical_create_sql(table: str, new_name: str) -> str:
    pattern = re.compile(rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{re.escape(table)}\b", re.I)
    for stmt in schema.DDL:
        if pattern.search(stmt):
            return pattern.sub(f"CREATE TABLE {new_name}", stmt, count=1)
    raise MigrationError(f"No canonical schema definition found for table {table}")


def _strip_sql_comments_and_strings(sql: str) -> str:
    """Single-pass SQL lexer replacing comments with spaces and '...' literals with ''."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] not in ("\r", "\n"):
                i += 1
            out.append(" ")
        elif ch == "/" and nxt == "*":
            i += 2
            while i < n and not (sql[i] == "*" and i + 1 < n and sql[i + 1] == "/"):
                i += 1
            i += 2 if i < n else 0
            out.append(" ")
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''")
        elif ch == '"':
            # Preserve double-quoted identifiers verbatim (handling doubled "").
            start = i
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(sql[start:i])
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_sql_ident_list(raw: str) -> list[str]:
    """Split a comma-separated SQL identifier list respecting quotes/brackets."""
    parts: list[str] = []
    buf: list[str] = []
    quote_ch: str | None = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote_ch:
            buf.append(ch)
            if quote_ch == "[" and ch == "]":
                quote_ch = None
            elif ch == quote_ch:
                if i + 1 < n and raw[i + 1] == quote_ch:
                    buf.append(raw[i + 1])
                    i += 1
                else:
                    quote_ch = None
        elif ch in ('"', "'", "`", "["):
            quote_ch = ch
            buf.append(ch)
        elif ch == ",":
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
        i += 1
    item = "".join(buf).strip()
    if item:
        parts.append(item)
    cleaned: list[str] = []
    for p in parts:
        if len(p) >= 2 and p[0] == '"' and p[-1] == '"':
            cleaned.append(p[1:-1].replace('""', '"'))
        elif len(p) >= 2 and p[0] == "`" and p[-1] == "`":
            cleaned.append(p[1:-1].replace("``", "`"))
        elif len(p) >= 2 and p[0] == "[" and p[-1] == "]":
            cleaned.append(p[1:-1])
        elif len(p) >= 2 and p[0] == "'" and p[-1] == "'":
            cleaned.append(p[1:-1].replace("''", "'"))
        else:
            cleaned.append(p)
    return cleaned


def _rebuild_table(
    conn: sqlite3.Connection,
    table: str,
    *,
    drop_columns: set[str] | frozenset[str] = frozenset(),
    preserve_extra_columns: bool = True,
) -> None:
    """Safely rebuild `table` from canonical `schema.DDL` inside a savepoint.

    Preserves row data, AUTOINCREMENT `sqlite_sequence`, custom indexes, custom
    triggers (case-insensitively matched), and compatible extra legacy columns.
    Refuses to run with `PRAGMA foreign_keys=ON`, refuses to silently break
    dependent views or external triggers, and refuses unsupported legacy columns.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise MigrationError(f"Invalid table identifier: {table!r}")
    fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
    if fk_row and fk_row[0]:
        raise MigrationError(
            f"Refusing to rebuild table '{table}' while PRAGMA foreign_keys=ON; "
            "disable foreign_keys outside the transaction before calling _rebuild_table()."
        )

    sp_name = f"academiq_rebuild_{table}"
    new_name = f"{table}__migration_new"
    drop_set = {c.lower() for c in drop_columns}
    conn.execute(f"SAVEPOINT {sp_name}")
    try:
        old_info = conn.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
        if not old_info:
            raise MigrationError(f"Table '{table}' does not exist or has no columns")

        # Abort if views or external triggers reference this table (RENAME TO may fail or leave stale refs).
        tbl_ref_re = re.compile(rf'(?i)(?<!\w)(?:["`\[])?{re.escape(table)}(?:["`\]])?(?!\w)')
        dep_views = []
        for v_name, v_sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='view' AND sql IS NOT NULL ORDER BY name"
        ).fetchall():
            if tbl_ref_re.search(_strip_sql_comments_and_strings(v_sql)):
                dep_views.append(v_name)
        if dep_views:
            raise MigrationError(
                f"Cannot safely rebuild '{table}': dependent view(s) exist ({', '.join(dep_views)})."
            )
        ext_triggers = []
        for t_name, t_tbl, t_sql in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL AND LOWER(tbl_name) != LOWER(?) ORDER BY name",
            (table,),
        ).fetchall():
            if tbl_ref_re.search(_strip_sql_comments_and_strings(t_sql)):
                ext_triggers.append(t_name)
        if ext_triggers:
            raise MigrationError(
                f"Cannot safely rebuild '{table}': external trigger(s) reference it ({', '.join(ext_triggers)})."
            )

        # Capture AUTOINCREMENT sequence state before DROP TABLE removes it.
        captured_seq: int | None = None
        if _table_exists(conn, "sqlite_sequence"):
            seq_row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE LOWER(name)=LOWER(?)", (table,)
            ).fetchone()
            if seq_row is not None and seq_row[0] is not None:
                captured_seq = int(seq_row[0])

        # Capture explicit index and trigger DDL case-insensitively (autoindexes have sql IS NULL).
        saved_indexes = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND LOWER(tbl_name)=LOWER(?) AND sql IS NOT NULL ORDER BY name",
            (table,),
        ).fetchall()
        saved_triggers = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND LOWER(tbl_name)=LOWER(?) AND sql IS NOT NULL ORDER BY name",
            (table,),
        ).fetchall()

        conn.execute(f'DROP TABLE IF EXISTS "{new_name}"')
        canon_sql = _canonical_create_sql(table, new_name)
        target_has_autoinc = bool(re.search(r"\bAUTOINCREMENT\b", _strip_sql_comments_and_strings(canon_sql), re.I))
        conn.execute(canon_sql)
        new_info = conn.execute(f'PRAGMA table_xinfo("{new_name}")').fetchall()
        new_col_names = [r[1] for r in new_info if int(r[6] or 0) == 0]
        new_col_lower = {c.lower() for c in new_col_names}
        old_regular_names = [r[1] for r in old_info if int(r[6] or 0) == 0]
        old_regular_lower = {c.lower(): c for c in old_regular_names}

        common = [c for c in new_col_names if c.lower() in old_regular_lower]

        # Handle columns present in the legacy table (incl. generated/hidden via table_xinfo).
        for r in old_info:
            col_name, col_type, notnull, dflt_val, pk, hidden = (
                r[1], (r[2] or ""), int(r[3] or 0), r[4], int(r[5] or 0), int(r[6] or 0)
            )
            if hidden != 0 and col_name.lower() not in drop_set:
                raise MigrationError(
                    f"Legacy generated/hidden column '{table}.{col_name}' (hidden={hidden}) cannot be rebuilt automatically."
                )
            if col_name.lower() in new_col_lower:
                continue
            if col_name.lower() in drop_set:
                continue
            if not preserve_extra_columns:
                non_null = conn.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE "{col_name.replace(chr(34), chr(34)*2)}" IS NOT NULL'
                ).fetchone()[0]
                raise MigrationError(
                    f"Legacy column '{table}.{col_name}' is not in canonical schema "
                    f"({non_null} non-null row(s)); refusing to discard data without explicit drop_columns."
                )
            if '"' in col_name:
                raise MigrationError(
                    f"Legacy column '{table}.{col_name}' contains a double quote and cannot be preserved safely."
                )
            if pk != 0:
                raise MigrationError(
                    f"Legacy column '{table}.{col_name}' is part of PRIMARY KEY and absent from target schema; cannot preserve safely."
                )
            if dflt_val is not None:
                d_str = str(dflt_val).strip()
                if d_str.startswith("(") or ("(" in d_str and not (d_str.startswith("'") and d_str.endswith("'"))):
                    raise MigrationError(
                        f"Legacy column '{table}.{col_name}' uses an expression default ({dflt_val}); cannot preserve via ALTER TABLE ADD COLUMN."
                    )
            col_ddl = f'"{col_name}" {col_type}'.strip()
            if dflt_val is not None:
                col_ddl += f" DEFAULT {dflt_val}"
            if notnull:
                if dflt_val is None:
                    raise MigrationError(
                        f"Legacy column '{table}.{col_name}' is NOT NULL without default and absent from target schema; cannot preserve safely."
                    )
                col_ddl += " NOT NULL"
            try:
                conn.execute(f'ALTER TABLE "{new_name}" ADD COLUMN {col_ddl}')
            except sqlite3.Error as exc:
                raise MigrationError(
                    f"Cannot preserve legacy column '{table}.{col_name}': {exc}"
                ) from exc
            common.append(col_name)

        if common:
            src_cols_sql = ", ".join(f'"{old_regular_lower.get(c.lower(), c)}"' for c in common)
            dst_cols_sql = ", ".join(f'"{c}"' for c in common)
            try:
                conn.execute(f'INSERT INTO "{new_name}" ({dst_cols_sql}) SELECT {src_cols_sql} FROM "{table}"')
            except sqlite3.Error as exc:
                raise MigrationError(f"Failed copying rows while rebuilding '{table}': {exc}") from exc

        conn.execute(f'DROP TABLE "{table}"')
        conn.execute(f'ALTER TABLE "{new_name}" RENAME TO "{table}"')

        # Restore or remove AUTOINCREMENT sequence according to target DDL.
        if _table_exists(conn, "sqlite_sequence"):
            if not target_has_autoinc:
                conn.execute("DELETE FROM sqlite_sequence WHERE LOWER(name)=LOWER(?)", (table,))
            elif captured_seq is not None:
                cur_row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE LOWER(name)=LOWER(?)", (table,)
                ).fetchone()
                if cur_row is None:
                    conn.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                        (table, captured_seq),
                    )
                elif int(cur_row[0] or 0) < captured_seq:
                    conn.execute(
                        "UPDATE sqlite_sequence SET seq=? WHERE LOWER(name)=LOWER(?)",
                        (captured_seq, table),
                    )

        final_cols_lower = {r[1].lower() for r in conn.execute(f'PRAGMA table_xinfo("{table}")').fetchall()}

        # Restore indexes (SQLite validates referenced columns on CREATE INDEX).
        for idx_name, idx_sql in saved_indexes:
            try:
                conn.execute(idx_sql)
            except sqlite3.Error as exc:
                raise MigrationError(
                    f"Cannot restore index '{idx_name}' on table '{table}': {exc}"
                ) from exc

        # Restore triggers after verifying NEW/OLD/UPDATE OF column references case-insensitively on stripped SQL.
        ident_pat = r'(?:"(?:""|[^"])+"|`(?:``|[^`])+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)'
        tbl_pat = rf'(?:{ident_pat}\.)?(?:["`\[])?{re.escape(table)}(?:["`\]])?'
        for trg_name, trg_sql in saved_triggers:
            stripped = _strip_sql_comments_and_strings(trg_sql)
            refs: set[str] = set()
            for m in re.finditer(r'\b(?:NEW|OLD)\.(?:"((?:""|[^"])+)"|`((?:``|[^`])+)`|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_]*))', stripped, re.I):
                ref_col = next((g for g in m.groups() if g is not None), "")
                if ref_col:
                    refs.add(ref_col.replace('""', '"').replace("``", "`"))
            upd_match = re.search(rf"\bUPDATE\s+OF\s+(.+?)\s+ON\s+{tbl_pat}(?!\w)", stripped, re.I | re.S)
            if upd_match:
                for cleaned in _split_sql_ident_list(upd_match.group(1)):
                    refs.add(cleaned)
            missing_refs = sorted(c for c in refs if c.lower() not in final_cols_lower)
            if missing_refs:
                raise MigrationError(
                    f"Cannot restore trigger '{trg_name}' on table '{table}': missing column(s) {', '.join(missing_refs)}"
                )
            try:
                conn.execute(trg_sql)
            except sqlite3.Error as exc:
                raise MigrationError(
                    f"Cannot restore trigger '{trg_name}' on table '{table}': {exc}"
                ) from exc

        chk = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        if chk != ["ok"]:
            raise MigrationError(f"Integrity check failed after rebuilding '{table}': {chk[:5]}")
        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
    except MigrationError:
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        raise
    except Exception as exc:
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        raise MigrationError(f"Failed rebuilding table '{table}': {exc}") from exc


def _safe_create_index(conn: sqlite3.Connection, stmt: str) -> None:
    """Create an index only if its target table and all simple indexed columns exist."""
    match = re.search(r"\bON\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)", stmt, re.I)
    if match:
        tbl, cols_raw = match.group(1), match.group(2)
        if not _table_exists(conn, tbl):
            return
        existing = {r[1].lower() for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        for part in cols_raw.split(","):
            token = part.strip().split()[0].strip('"`[]').lower()
            if token and re.fullmatch(r"[a-z_][a-z0-9_]*", token) and token not in existing:
                return
    conn.execute(stmt)


def _foreign_keys_schema(conn: sqlite3.Connection) -> None:
    """Add missing foreign keys with cascades/set-null by rebuilding tables."""
    _require_tables(conn, "scholarships", "program_deadlines", "university_programs")
    rebuilt = False
    if not _has_fk(conn, "scholarships", "university_program_id",
                   "university_programs", "SET NULL"):
        _rebuild_table(conn, "scholarships")
        rebuilt = True
    deadline_fks = (
        ("university_program_id", "university_programs", "SET NULL"),
        ("scholarship_id", "scholarships", "CASCADE"),
    )
    prog_col_notnull = any(
        r[1] == "university_program_id" and r[3] == 1
        for r in conn.execute("PRAGMA table_info(program_deadlines)").fetchall()
    )
    if prog_col_notnull or any(not _has_fk(conn, "program_deadlines", col, ref, action)
                               for col, ref, action in deadline_fks):
        _rebuild_table(conn, "program_deadlines")
        rebuilt = True
    if rebuilt:
        for stmt in schema.INDEXES:
            _safe_create_index(conn, stmt)


_RELIABLE_DISCOVERY_SOURCES = (
    "ror", "openalex_institutions", "openalex_authors", "openalex_works",
    "orcid", "crossref", "euraxess",
)


def _enable_discovery_sources(conn: sqlite3.Connection) -> None:
    """Historical migration kept as a no-op safety step.

    Re-enabling disabled rows would override a user's explicit choice (there is no
    reliable way to tell an old default from a deliberate disable). Fresh databases
    already seed the intended defaults; users enable sources explicitly in the UI/CLI.
    """
    return


def _discovery_constraints(conn: sqlite3.Connection) -> None:
    """Install database-boundary validation triggers (single source: schema.CONSTRAINTS)."""
    from . import schema
    for stmt in schema.CONSTRAINTS:
        match = re.search(r"CREATE\s+TRIGGER\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", stmt, re.I)
        if match:
            conn.execute(f"DROP TRIGGER IF EXISTS {match.group(1)}")
        conn.execute(stmt)


def _performance_indexes(conn: sqlite3.Connection) -> None:
    """Create missing query-path indexes idempotently when target tables exist."""
    for stmt in (
        "CREATE INDEX IF NOT EXISTS idx_professors_country ON professors(location_country)",
        "CREATE INDEX IF NOT EXISTS idx_program_deadlines_date ON program_deadlines(deadline_date)",
        "CREATE INDEX IF NOT EXISTS idx_scholarships_archived_prog ON scholarships(archived, university_program_id)",
        "CREATE INDEX IF NOT EXISTS idx_applications_prog_sch ON applications(program_id, scholarship_id)",
        "CREATE INDEX IF NOT EXISTS idx_disc_candidates_country ON discovery_candidates(country)",
        "CREATE INDEX IF NOT EXISTS idx_disc_candidates_dup_of ON discovery_candidates(duplicate_of)",
        "CREATE INDEX IF NOT EXISTS idx_disc_candidates_run_id ON discovery_candidates(run_id)",
    ):
        match = re.search(r"\bON\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", stmt, re.I)
        if match and not _table_exists(conn, match.group(1)):
            continue
        conn.execute(stmt)


# Each step has a version number. A step reruns when the database records
# a lower version for that step name, so partial or older states self-heal.
STEPS = [
    ("legacy-status-rename", _legacy_status_rename, 1),
    ("normalize-rec-dashes", _normalize_rec_dashes, 1),
    ("scholarships-funding-schema", _scholarships_schema, 1),
    ("academic-intelligence-discovery", _discovery_schema, 5),
    ("enable-discovery-sources", _enable_discovery_sources, 2),
    ("discovery-and-professor-constraints", _discovery_constraints, 4),
    ("p0-foreign-keys", _foreign_keys_schema, 2),
    ("applications-scholarship-link", _applications_scholarship_link, 1),
    ("performance-indexes", _performance_indexes, 1),
]


def run_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply all pending steps in one transaction and return applied names.

    Migration history lives in schema_migrations. Any failure rolls back all
    schema/data changes and raises MigrationError with the failing step name.
    """
    if conn.in_transaction:
        raise MigrationError(
            "run_migrations() cannot run inside an active transaction; commit or roll back first."
        )
    fk_on = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys=OFF")
    applied: list[str] = []
    current = "schema-migrations-table"
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name TEXT PRIMARY KEY, applied_at TEXT, version INTEGER NOT NULL DEFAULT 0)"
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(schema_migrations)").fetchall()}
        if "version" not in cols:
            conn.execute("ALTER TABLE schema_migrations ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
        recorded = {r[0]: (r[2] if r[2] is not None else 0)
                    for r in conn.execute("SELECT name, applied_at, version FROM schema_migrations").fetchall()}
        for name, fn, version in STEPS:
            if recorded.get(name, 0) >= version:
                continue
            current = name
            fn(conn)
            conn.execute(
                "INSERT INTO schema_migrations(name, applied_at, version) "
                "VALUES (?, datetime('now'), ?) "
                "ON CONFLICT(name) DO UPDATE SET applied_at=excluded.applied_at, version=excluded.version",
                (name, version),
            )
            applied.append(name)
        current = "foreign-key-check"
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            sample = ", ".join(str(tuple(v)) for v in violations[:5])
            raise MigrationError(f"Foreign key check failed: {sample}")
        current = "commit"
        conn.execute("COMMIT")
    except Exception as exc:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        if isinstance(exc, MigrationError):
            raise MigrationError(f"Migration step '{current}' failed: {exc}") from exc
        raise MigrationError(f"Migration step '{current}' failed: {exc}") from exc
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"PRAGMA foreign_keys={1 if fk_on else 0}")
    return applied
