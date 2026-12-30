"""Read-only database quality report."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote


def _sqlite_ro_uri(path: Path) -> str:
    posix = path.resolve().as_posix()
    encoded = quote(posix, safe="/:")
    if posix.startswith("//"):
        return f"file://{encoded}?mode=ro"
    if not encoded.startswith("/"):
        encoded = "/" + encoded
    return f"file:{encoded}?mode=ro"


def audit(db_path) -> list[str]:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found at {path}")
    conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=10.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        lines: list[str] = []

        def q1(sql):
            return conn.execute(sql).fetchone()[0]

        chk = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        lines.append(f"integrity_check: {'ok' if chk == ['ok'] else '; '.join(chk[:5])}")
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        lines.append(f"foreign_key_violations: {len(fk_rows)}")

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "professors" not in tables:
            lines.append("(missing professors table — run `academiq init` or `academiq migrate`)")
            return lines

        total = q1("SELECT COUNT(*) FROM professors")
        lines.append(f"professors: {total}")
        if not total:
            lines.append("(empty professors table — run `academiq import csrankings` or `academiq demo`)")
        else:
            lines.append("")
            lines.append("by stage:")
            for stage, n in conn.execute(
                    "SELECT COALESCE(stage,'(null)'), COUNT(*) FROM professors GROUP BY 1 ORDER BY 2 DESC"):
                lines.append(f"  {stage:<16} {n}")

            lines.append("")
            lines.append("by outreach status:")
            for status, n in conn.execute(
                    "SELECT COALESCE(status,'(null)'), COUNT(*) FROM professors GROUP BY 1 ORDER BY 2 DESC"):
                lines.append(f"  {status:<22} {n}")

            unscored = q1("SELECT COUNT(*) FROM professors WHERE stage='triaged'")
            scored = q1("SELECT COUNT(*) FROM professors WHERE stage='deep_reviewed'")
            lines.append("")
            lines.append(f"scoring backlog (stage=triaged): {unscored}")
            lines.append(f"deep reviewed:                    {scored}")

            if "evidence" in tables:
                no_evidence = conn.execute("""
                    SELECT COUNT(*) FROM professors p
                    WHERE p.stage='deep_reviewed'
                      AND (SELECT COUNT(*) FROM evidence e WHERE e.professor_id=p.id) < 2""").fetchone()[0]
                if no_evidence:
                    lines.append(f"  !! deep_reviewed rows with <2 evidence: {no_evidence}")

            missing_contact = q1(
                "SELECT COUNT(*) FROM professors WHERE status IN ('contacted','no_response') "
                "AND (last_contacted_at IS NULL OR last_contacted_at='')")
            if missing_contact:
                lines.append(f"contacted-but-no-timestamp rows: {missing_contact}")

            dupes = conn.execute("""
                SELECT lower(professor), COUNT(*) c FROM professors
                GROUP BY lower(professor) HAVING c > 1 LIMIT 5""").fetchall()
            if dupes:
                lines.append("")
                lines.append("possible duplicate persons:")
                for name, c in dupes:
                    lines.append(f"  {name}: {c} rows")

        extra_tables = [
            "university_programs", "program_deadlines", "scholarships",
            "internships", "applications", "discovery_sources", "discovery_candidates",
        ]
        present_counts = [f"{t}={q1(f'SELECT COUNT(*) FROM {t}')}" for t in extra_tables if t in tables]
        if present_counts:
            lines.append("")
            lines.append("tables: " + ", ".join(present_counts))

        orphan_checks: list[tuple[str, str]] = []
        if "status_history" in tables:
            orphan_checks.append((
                "status_history without professor",
                "SELECT COUNT(*) FROM status_history sh LEFT JOIN professors p ON p.id=sh.professor_id WHERE p.id IS NULL",
            ))
        if "program_deadlines" in tables and "scholarship_id" in {
            r[1] for r in conn.execute("PRAGMA table_info(program_deadlines)").fetchall()
        }:
            orphan_checks.append((
                "program_deadlines without program or scholarship",
                "SELECT COUNT(*) FROM program_deadlines WHERE university_program_id IS NULL AND scholarship_id IS NULL",
            ))
        if "scholarship_documents" in tables and "scholarships" in tables:
            orphan_checks.append((
                "scholarship_documents without scholarship",
                "SELECT COUNT(*) FROM scholarship_documents d LEFT JOIN scholarships s ON s.id=d.scholarship_id WHERE s.id IS NULL",
            ))
        for label, sql in orphan_checks:
            n = q1(sql)
            if n:
                lines.append(f"  !! orphan {label}: {n}")

        if "config" in tables:
            config_rows = conn.execute("SELECT key, value FROM config").fetchall()
            if config_rows:
                lines.append("")
                lines.append("config keys:")
                for k, v in config_rows:
                    shown = v if len(str(v)) <= 60 else str(v)[:57] + "..."
                    lines.append(f"  {k} = {shown}")

        return lines
    finally:
        conn.close()
