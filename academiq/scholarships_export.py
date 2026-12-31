"""Reproducible exports generated from the SQLite funding database."""
from __future__ import annotations

import csv
import errno
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX uses fcntl
    msvcrt = None  # type: ignore[assignment]

SNAPSHOT_FLAG = "generated_snapshot_from_sqlite"
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_LOG = logging.getLogger(__name__)
_EXPORT_LOCKS_GUARD = threading.Lock()
_EXPORT_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_DEFAULT_LOCK_TIMEOUT_S = 15.0


def _xml_clean(text: str) -> str:
    return _XML_CTRL_RE.sub("", text)


def _md_cell(value: Any) -> str:
    return _xml_clean(str("" if value is None else value)).replace("|", "/").replace("\r", " ").replace("\n", " ")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path)
    if not p.is_file():
        raise FileNotFoundError(f"Database not found: {p}")
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def gather(db_path: str | Path, generated_at: str | None = None) -> dict[str, Any]:
    generated_at = generated_at or _now()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN")
        scholarships = [dict(r) for r in conn.execute("SELECT * FROM scholarships ORDER BY id").fetchall()]
        funding = [dict(r) for r in conn.execute("SELECT * FROM scholarship_funding ORDER BY scholarship_id, id").fetchall()]
        deadlines = [dict(r) for r in conn.execute(
            """SELECT * FROM program_deadlines WHERE scholarship_id IS NOT NULL
               ORDER BY scholarship_id, deadline_date IS NULL, deadline_date, deadline_time, id""").fetchall()]
        documents = [dict(r) for r in conn.execute(
            "SELECT * FROM scholarship_documents ORDER BY scholarship_id, sort_order, id").fetchall()]
        links = [dict(r) for r in conn.execute(
            """SELECT sp.*, p.professor AS professor_name, p.university AS professor_university,
                      p.status AS professor_outreach_status
               FROM scholarship_professors sp
               LEFT JOIN professors p ON p.id = sp.professor_id
               ORDER BY sp.scholarship_id, p.professor COLLATE NOCASE""").fetchall()]
        internships = [dict(r) for r in conn.execute("SELECT * FROM internships ORDER BY id").fetchall()]
        history = [dict(r) for r in conn.execute("SELECT * FROM funding_history ORDER BY id").fetchall()]
        imports = [dict(r) for r in conn.execute(
            "SELECT id, started_at, finished_at, source_dir, stats_json FROM funding_imports ORDER BY id").fetchall()]
        conn.commit()
    finally:
        conn.close()

    funding_by_sid: dict[str, list[dict[str, Any]]] = {}
    for f in funding:
        funding_by_sid.setdefault(f["scholarship_id"], []).append(f)
    deadlines_by_sid: dict[str, list[dict[str, Any]]] = {}
    for d in deadlines:
        deadlines_by_sid.setdefault(d["scholarship_id"], []).append(d)
    docs_by_sid: dict[str, list[dict[str, Any]]] = {}
    for d in documents:
        docs_by_sid.setdefault(d["scholarship_id"], []).append(d)
    links_by_sid: dict[str, list[dict[str, Any]]] = {}
    for l in links:
        links_by_sid.setdefault(l["scholarship_id"], []).append(l)
    sch_history: dict[str, list[dict[str, Any]]] = {}
    int_history: dict[str, list[dict[str, Any]]] = {}
    for h in history:
        et = h["entity_type"]
        eid = str(h["entity_id"])
        if et == "scholarship":
            sch_history.setdefault(eid, []).append(h)
        elif et == "internship":
            int_history.setdefault(eid, []).append(h)

    by_sid: dict[str, dict[str, Any]] = {}
    for sch in scholarships:
        sid = sch["id"]
        by_sid[sid] = sch
        sch["funding"] = funding_by_sid.get(sid, [])
        sch["deadlines"] = deadlines_by_sid.get(sid, [])
        sch["documents"] = docs_by_sid.get(sid, [])
        sch["professors"] = links_by_sid.get(sid, [])
        sch["history"] = sch_history.get(sid, [])
    for it in internships:
        it["history"] = int_history.get(str(it["id"]), [])

    return {
        "metadata": {
            "generated_at": generated_at,
            "snapshot": SNAPSHOT_FLAG,
            "source_database": str(Path(db_path).resolve()),
            "note": "Generated snapshot from the SQLite funding database. SQLite is the live source of truth.",
            "counts": {
                "scholarships": len(scholarships),
                "funding_components": len(funding),
                "deadlines": len(deadlines),
                "documents": len(documents),
                "professor_links": len(links),
                "internships": len(internships),
                "history_rows": len(history),
            },
        },
        "scholarships": scholarships,
        "internships": internships,
        "history": history,
        "imports": imports,
    }


# --- CSV ---------------------------------------------------------------------

def _csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula leading characters (CSV injection) without changing text content."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for row in rows:
            w.writerow([_csv_cell("" if v is None else v) for v in row])


def _csv_headers(base: list[str]) -> list[str]:
    return base + ["generated_at", "snapshot_type"]


def write_csvs(data: dict[str, Any], out: Path) -> dict[str, str]:
    gen = data["metadata"]["generated_at"]
    files: dict[str, str] = {}

    sch_headers = [
        "id", "name", "university", "country", "faculty", "programme", "degree_level",
        "administrator", "description", "official_url", "programme_url",
        "application_portal", "scholarship_url", "funding_category", "funding_level",
        "funding_summary", "eligibility_status", "eligibility_notes",
        "verification_status", "application_status", "application_cycle",
        "opens_date", "next_cycle", "programme_start", "research_fit",
        "gpa_requirement", "english_requirement", "other_requirements",
        "application_fee", "costs_candidate_pays", "notes", "blockers",
        "supervisor_steps", "supervisor_research_areas", "readiness",
        "transcript_status", "source_file", "source_id", "source_url",
        "source_evidence", "access_date", "last_verified_date", "priority_rank",
        "evidence_confidence", "archived", "created_at", "updated_at",
    ]
    rows = []
    for s in data["scholarships"]:
        row = [s.get(h) for h in sch_headers]
        row += [gen, SNAPSHOT_FLAG]
        rows.append(row)
    path = out / "scholarships.csv"
    _write_csv(path, _csv_headers(sch_headers), rows)
    files["scholarships_csv"] = str(path)

    fund_headers = ["id", "scholarship_id", "scholarship_name", "component_type", "description",
                    "amount_text", "amount_value", "currency", "frequency", "conditions",
                    "guaranteed", "source_field", "created_at", "updated_at"]
    names = {s["id"]: s.get("name", "") for s in data["scholarships"]}
    rows = []
    for s in data["scholarships"]:
        for f in s["funding"]:
            row = [f.get("id"), f.get("scholarship_id"), names.get(f.get("scholarship_id"), "")]
            row += [f.get(h) for h in fund_headers[3:]]
            row += [gen, SNAPSHOT_FLAG]
            rows.append(row)
    path = out / "funding_components.csv"
    _write_csv(path, _csv_headers(fund_headers), rows)
    files["funding_components_csv"] = str(path)

    dl_headers = ["id", "scholarship_id", "scholarship_name", "deadline_type", "deadline_date",
                  "deadline_time", "deadline_timezone", "deadline_date_confidence",
                  "cycle_label", "description", "source_url"]
    rows = []
    for s in data["scholarships"]:
        for d in s["deadlines"]:
            rows.append([d.get("id"), d.get("scholarship_id"), names.get(d.get("scholarship_id"), ""),
                         d.get("deadline_type"), d.get("deadline_date"), d.get("deadline_time"),
                         d.get("deadline_timezone"), d.get("deadline_date_confidence"),
                         d.get("cycle_label"), d.get("description"), d.get("source_url"),
                         gen, SNAPSHOT_FLAG])
    path = out / "deadlines.csv"
    _write_csv(path, _csv_headers(dl_headers), rows)
    files["deadlines_csv"] = str(path)

    doc_headers = ["id", "scholarship_id", "scholarship_name", "name", "doc_type", "notes",
                   "completed", "completed_at", "submission_status", "sort_order"]
    rows = []
    for s in data["scholarships"]:
        for d in s["documents"]:
            rows.append([d.get("id"), d.get("scholarship_id"), names.get(d.get("scholarship_id"), ""),
                         d.get("name"), d.get("doc_type"), d.get("notes"), d.get("completed"),
                         d.get("completed_at"), d.get("submission_status"), d.get("sort_order"),
                         gen, SNAPSHOT_FLAG])
    path = out / "documents.csv"
    _write_csv(path, _csv_headers(doc_headers), rows)
    files["documents_csv"] = str(path)

    pm_headers = ["scholarship_id", "scholarship_name", "professor_id", "professor_name",
                  "professor_university", "fit_explanation", "research_areas", "evidence",
                  "match_confidence", "match_status", "supervision_status",
                  "professor_outreach_status", "updated_at"]
    rows = []
    for s in data["scholarships"]:
        for l in s["professors"]:
            rows.append([l.get("scholarship_id"), names.get(l.get("scholarship_id"), ""),
                         l.get("professor_id"), l.get("professor_name"),
                         l.get("professor_university"), l.get("fit_explanation"),
                         l.get("research_areas"), l.get("evidence"), l.get("match_confidence"),
                         l.get("match_status"), l.get("supervision_status"),
                         l.get("professor_outreach_status"), l.get("updated_at"),
                         gen, SNAPSHOT_FLAG])
    path = out / "professor_matches.csv"
    _write_csv(path, _csv_headers(pm_headers), rows)
    files["professor_matches_csv"] = str(path)

    int_headers = [
        "id", "organization", "position", "field", "location", "country", "mode", "paid",
        "pay_text", "currency", "amount_value", "frequency", "travel_support",
        "accommodation", "visa_support", "eligibility", "enrollment_requirements",
        "start_date", "end_date", "duration", "deadline_text", "deadline_date",
        "deadline_time", "deadline_timezone", "official_url", "status",
        "verification_status", "notes", "source_file", "source_id", "source_url",
        "access_date", "archived", "created_at", "updated_at",
    ]
    rows = []
    for it in data["internships"]:
        rows.append([it.get(h) for h in int_headers] + [gen, SNAPSHOT_FLAG])
    path = out / "internships.csv"
    _write_csv(path, _csv_headers(int_headers), rows)
    files["internships_csv"] = str(path)
    return files


# --- XLSX (minimal OOXML writer, stdlib only) --------------------------------

def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _cell(ref: str, value: Any, style: int) -> str:
    if value is None:
        value = ""
    text = _xml_clean(str(value))
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _sheet_xml(headers: list[str], rows: list[list[Any]], widths: list[int]) -> str:
    all_rows = [headers] + rows
    ncols = len(headers)
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews>',
        '<sheetFormatPr defaultRowHeight="15"/>',
        '<cols>' + "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths, start=1)) + '</cols>',
        '<sheetData>',
    ]
    for ridx, rowvals in enumerate(all_rows, start=1):
        style = 1 if ridx == 1 else 2
        parts.append(f'<row r="{ridx}">')
        for cidx, val in enumerate(rowvals, start=1):
            parts.append(_cell(f"{_col_letter(cidx)}{ridx}", val, style))
        parts.append('</row>')
    parts.append('</sheetData>')
    if ncols:
        parts.append(f'<autoFilter ref="A1:{_col_letter(ncols)}{max(1, len(all_rows))}"/>')
    parts.append('<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>')
    parts.append('</worksheet>')
    return "".join(parts)


_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
    '<alignment vertical="top" wrapText="1"/></xf></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


def write_xlsx(data: dict[str, Any], path: Path) -> None:
    gen = data["metadata"]["generated_at"]
    names = {s["id"]: s.get("name", "") for s in data["scholarships"]}
    sheets: list[tuple[str, list[str], list[list[Any]], list[int]]] = []

    sch_headers = [
        "id", "name", "university", "country", "faculty", "programme", "degree_level",
        "administrator", "description", "official_url", "programme_url",
        "application_portal", "scholarship_url", "funding_category", "funding_level",
        "funding_summary", "eligibility_status", "eligibility_notes",
        "verification_status", "application_status", "application_cycle",
        "opens_date", "next_cycle", "programme_start", "research_fit",
        "gpa_requirement", "english_requirement", "other_requirements",
        "application_fee", "costs_candidate_pays", "notes", "blockers",
        "supervisor_steps", "supervisor_research_areas", "readiness",
        "transcript_status", "source_file", "source_id", "source_url",
        "source_evidence", "access_date", "last_verified_date", "priority_rank",
        "evidence_confidence", "archived", "created_at", "updated_at",
        "generated_at",
    ]
    rows = []
    for s in data["scholarships"]:
        row = []
        for h in sch_headers:
            row.append(gen if h == "generated_at" else s.get(h))
        rows.append(row)
    sheets.append(("Scholarships", sch_headers, rows, [22] * len(sch_headers)))

    headers = ["id", "scholarship_id", "scholarship_name", "component_type", "description",
               "amount_text", "amount_value", "currency", "frequency", "conditions",
               "guaranteed", "source_field", "generated_at"]
    rows = []
    for s in data["scholarships"]:
        for f in s["funding"]:
            rows.append([f.get("id"), f.get("scholarship_id"), names.get(f.get("scholarship_id"), ""),
                         f.get("component_type"), f.get("description"), f.get("amount_text"),
                         f.get("amount_value"), f.get("currency"), f.get("frequency"),
                         f.get("conditions"), f.get("guaranteed"), f.get("source_field"), gen])
    sheets.append(("Funding_Components", headers, rows, [8, 12, 36, 14, 60, 40, 12, 10, 12, 40, 11, 16, 20]))

    headers = ["id", "scholarship_id", "scholarship_name", "deadline_type", "deadline_date",
               "deadline_time", "deadline_timezone", "deadline_date_confidence",
               "cycle_label", "description", "source_url", "generated_at"]
    rows = []
    for s in data["scholarships"]:
        for d in s["deadlines"]:
            rows.append([d.get("id"), d.get("scholarship_id"), names.get(d.get("scholarship_id"), ""),
                         d.get("deadline_type"), d.get("deadline_date"), d.get("deadline_time"),
                         d.get("deadline_timezone"), d.get("deadline_date_confidence"),
                         d.get("cycle_label"), d.get("description"), d.get("source_url"), gen])
    sheets.append(("Deadlines", headers, rows, [8, 12, 36, 22, 12, 9, 18, 14, 24, 60, 40, 20]))

    headers = ["id", "scholarship_id", "scholarship_name", "name", "doc_type", "notes",
               "completed", "completed_at", "submission_status", "generated_at"]
    rows = []
    for s in data["scholarships"]:
        for d in s["documents"]:
            rows.append([d.get("id"), d.get("scholarship_id"), names.get(d.get("scholarship_id"), ""),
                         d.get("name"), d.get("doc_type"), d.get("notes"), d.get("completed"),
                         d.get("completed_at"), d.get("submission_status"), gen])
    sheets.append(("Documents", headers, rows, [8, 12, 36, 46, 12, 36, 10, 22, 18, 20]))

    headers = ["scholarship_id", "scholarship_name", "professor_id", "professor_name",
               "professor_university", "fit_explanation", "research_areas", "evidence",
               "match_confidence", "match_status", "supervision_status",
               "professor_outreach_status", "generated_at"]
    rows = []
    for s in data["scholarships"]:
        for l in s["professors"]:
            rows.append([l.get("scholarship_id"), names.get(l.get("scholarship_id"), ""),
                         l.get("professor_id"), l.get("professor_name"),
                         l.get("professor_university"), l.get("fit_explanation"),
                         l.get("research_areas"), l.get("evidence"), l.get("match_confidence"),
                         l.get("match_status"), l.get("supervision_status"),
                         l.get("professor_outreach_status"), gen])
    sheets.append(("Professor_Matches", headers, rows, [12, 36, 34, 22, 28, 60, 40, 46, 18, 16, 20, 18, 20]))

    int_headers = ["id", "organization", "position", "field", "location", "country", "mode",
                   "paid", "pay_text", "currency", "amount_value", "frequency",
                   "travel_support", "accommodation", "visa_support", "eligibility",
                   "enrollment_requirements", "start_date", "end_date", "duration",
                   "deadline_text", "deadline_date", "deadline_time", "deadline_timezone",
                   "official_url", "status", "verification_status", "notes", "source_file",
                   "source_url", "access_date", "archived", "generated_at"]
    rows = []
    for it in data["internships"]:
        rows.append([gen if h == "generated_at" else it.get(h) for h in int_headers])
    sheets.append(("Internships", int_headers, rows,
                   [8, 30, 36, 14, 26, 16, 11, 9, 36, 10, 12, 11, 40, 24, 20, 46, 36, 12, 12, 12, 30, 12, 9, 16, 40, 11, 14, 46, 30, 40, 12, 9, 20]))

    hist_headers = ["id", "entity_type", "entity_id", "action", "field_name", "old_value", "new_value", "summary", "changed_by", "changed_at"]
    hist_rows = [[h.get(k) for k in hist_headers] for h in data.get("history", [])]
    sheets.append(("History", hist_headers, hist_rows, [8, 14, 14, 16, 20, 30, 30, 40, 16, 22]))

    imp_headers = ["id", "started_at", "finished_at", "source_dir", "stats_json"]
    imp_rows = [[im.get(k) for k in imp_headers] for im in data.get("imports", [])]
    sheets.append(("Imports", imp_headers, imp_rows, [8, 22, 22, 40, 60]))

    meta_rows = [
        ["generated_at", gen],
        ["snapshot", SNAPSHOT_FLAG],
        ["source_database", data["metadata"]["source_database"]],
        ["note", data["metadata"]["note"]],
    ] + [[f"count:{k}", v] for k, v in data["metadata"]["counts"].items()]
    sheets.append(("Export_Info", ["key", "value"], meta_rows, [24, 80]))

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        n = len(sheets)
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, n + 1))
        z.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + overrides + '</Types>'))
        z.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'))
        sheet_tags = "".join(
            f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _, _, _) in enumerate(sheets, start=1))
        z.writestr("xl/workbook.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{sheet_tags}</sheets></workbook>'))
        rel_tags = "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, n + 1))
        rel_tags += (f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>')
        z.writestr("xl/_rels/workbook.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + rel_tags + '</Relationships>'))
        z.writestr("xl/styles.xml", _STYLES)
        for i, (_name, headers, rows, widths) in enumerate(sheets, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(headers, rows, widths))


# --- Markdown ----------------------------------------------------------------

def write_markdowns(data: dict[str, Any], out: Path) -> dict[str, str]:
    gen = data["metadata"]["generated_at"]
    files: dict[str, str] = {}
    header = (f"<!-- {SNAPSHOT_FLAG} | generated_at: {gen} | source: SQLite -->\n"
              f"> Generated snapshot from the SQLite funding database at {gen}. "
              "SQLite is the live source of truth.\n\n")

    lines = ["# Funding database snapshot", "", f"Generated: {gen}", ""]
    for k, v in data["metadata"]["counts"].items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## Scholarships", "",
              "| ID | Name | University | Country | Verification | Status | Funding | Next deadline | Docs | Professors |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    today_str = gen[:10]
    for s in data["scholarships"]:
        next_dl = min(
            (d["deadline_date"] for d in s["deadlines"] if d.get("deadline_date") and str(d["deadline_date"]) >= today_str),
            default="-",
        )
        docs_done = sum(1 for d in s["documents"] if d.get("completed"))
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {}/{} | {} |".format(
            _md_cell(s["id"]), _md_cell(s.get("name")), _md_cell(s.get("university")),
            _md_cell(s.get("country")), _md_cell(s.get("verification_status")), _md_cell(s.get("application_status")),
            _md_cell(s.get("funding_level")), _md_cell(next_dl), docs_done, len(s["documents"]), len(s["professors"])))
    path = out / "funding_database_report.md"
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    files["funding_report_md"] = str(path)

    lines = ["# Deadlines snapshot", "", f"Generated: {gen}", "",
             "| Date | Time | Timezone | Scholarship | Type | Confidence | Description |",
             "|---|---|---|---|---|---|---|"]
    all_dl = []
    for s in data["scholarships"]:
        for d in s["deadlines"]:
            all_dl.append((d, s))
    all_dl.sort(key=lambda x: (x[0].get("deadline_date") or "9999", x[0].get("deadline_time") or ""))
    for d, s in all_dl:
        lines.append("| {} | {} | {} | {} {} | {} | {} | {} |".format(
            _md_cell(d.get("deadline_date")), _md_cell(d.get("deadline_time")), _md_cell(d.get("deadline_timezone")),
            _md_cell(s["id"]), _md_cell(s.get("name")), _md_cell(d.get("deadline_type")),
            _md_cell(d.get("deadline_date_confidence")), _md_cell(d.get("description"))))
    path = out / "deadlines_report.md"
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    files["deadlines_md"] = str(path)

    lines = ["# Document tracker snapshot", "", f"Generated: {gen}", ""]
    for s in data["scholarships"]:
        if not s["documents"]:
            continue
        done = sum(1 for d in s["documents"] if d.get("completed"))
        lines += [f"## {s['id']} {s.get('name', '')} ({done}/{len(s['documents'])})", ""]
        for d in s["documents"]:
            box = "x" if d.get("completed") else " "
            note = f" — {d['notes']}" if d.get("notes") else ""
            lines.append(f"- [{box}] {d['name']} [{d.get('submission_status') or 'not_started'}]{note}")
        lines.append("")
    path = out / "document_tracker_report.md"
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    files["documents_md"] = str(path)

    lines = ["# Professor matches snapshot", "", f"Generated: {gen}", ""]
    by_prof: dict[str, list[tuple[dict, dict]]] = {}
    for s in data["scholarships"]:
        for l in s["professors"]:
            by_prof.setdefault(l["professor_id"], []).append((l, s))
    for pid, items in sorted(by_prof.items(), key=lambda kv: (kv[1][0][0].get("professor_name") or "").lower()):
        first = items[0][0]
        lines.append(f"## {first.get('professor_name')} ({first.get('professor_university') or ''})")
        lines.append("")
        for l, s in items:
            lines.append(f"- **{s['id']} {s.get('name', '')}** — {l.get('supervision_status')} "
                         f"({l.get('match_confidence')}); outreach: {l.get('professor_outreach_status') or 'not_contacted'}")
            if l.get("fit_explanation"):
                lines.append(f"  - Fit: {l['fit_explanation']}")
            if l.get("research_areas"):
                lines.append(f"  - Research areas: {l['research_areas']}")
        lines.append("")
    path = out / "professor_matches_report.md"
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    files["professors_md"] = str(path)

    lines = ["# Internships snapshot", "", f"Generated: {gen}", "",
             "| ID | Organization | Position | Location | Mode | Paid | Pay | Deadline | Status | Verification |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for it in data["internships"]:
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            it["id"], (it.get("organization") or "").replace("|", "/"),
            (it.get("position") or "").replace("|", "/"), (it.get("location") or "").replace("|", "/"),
            it.get("mode") or "", it.get("paid") or "", (it.get("pay_text") or "").replace("|", "/"),
            it.get("deadline_date") or it.get("deadline_text") or "—", it.get("status") or "",
            it.get("verification_status") or ""))
    path = out / "internships_report.md"
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    files["internships_md"] = str(path)
    return files


def _is_lock_contention(exc: OSError) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
        return True
    return getattr(exc, "winerror", None) in (32, 33)


def _open_lockfile(digest: str) -> int:
    """Open a per-target lockfile safely, refusing symlinks and foreign owners."""
    base = Path(tempfile.gettempdir())
    if hasattr(os, "getuid"):
        uid = os.getuid()
        lock_dir = base / f"academiq-export-locks-{uid}"
        lock_dir.mkdir(mode=0o700, exist_ok=True)
        dst_st = os.lstat(lock_dir)
        if not stat.S_ISDIR(dst_st.st_mode) or dst_st.st_uid != uid:
            raise PermissionError(f"Unsafe export lock directory: {lock_dir}")
    else:
        lock_dir = base
    lock_path = lock_dir / f"academiq-export-{digest}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Export lock path is not a regular file: {lock_path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise PermissionError(f"Export lock file is not owned by current user: {lock_path}")
        if st.st_size == 0:
            os.write(fd, b"0")
    except Exception:
        os.close(fd)
        raise
    return fd


@contextmanager
def _export_target_lock(target_key: str, timeout: float = _DEFAULT_LOCK_TIMEOUT_S):
    """Serialize concurrent exports targeting the same canonical directory.

    Combines a bounded reference-counted in-process lock with a cross-process
    OS advisory lock file placed in a private per-user temp directory (POSIX)
    or system temp directory (Windows) so the export parent folder stays clean
    and crashed processes release automatically.
    """
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("lock_timeout must be a finite non-negative number")
    norm_key = os.path.normcase(target_key)
    deadline = time.monotonic() + timeout
    with _EXPORT_LOCKS_GUARD:
        entry = _EXPORT_LOCKS.get(norm_key)
        if entry is None:
            tlock = threading.Lock()
            _EXPORT_LOCKS[norm_key] = (tlock, 1)
        else:
            tlock, count = entry
            _EXPORT_LOCKS[norm_key] = (tlock, count + 1)
    acquired_thread = False
    fd: int | None = None
    try:
        remaining = max(0.0, deadline - time.monotonic())
        acquired_thread = tlock.acquire(timeout=remaining)
        if not acquired_thread:
            raise TimeoutError(f"Timed out waiting for export lock on {target_key}")

        digest = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()[:24]
        fd = _open_lockfile(digest)
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if not _is_lock_contention(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for cross-process export lock on {target_key}") from exc
                time.sleep(0.05)
        yield
    finally:
        if fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        if acquired_thread:
            tlock.release()
        with _EXPORT_LOCKS_GUARD:
            cur = _EXPORT_LOCKS.get(norm_key)
            if cur is not None:
                lock_obj, count = cur
                if count <= 1:
                    _EXPORT_LOCKS.pop(norm_key, None)
                else:
                    _EXPORT_LOCKS[norm_key] = (lock_obj, count - 1)


def _validate_and_resolve_target(out: Path) -> tuple[Path, Path]:
    """Validate target path type and return (target_dir, stage_parent).

    Refuses regular files, dangling symlinks, and symlinks to non-directories.
    For symlinks pointing to an existing directory, stages beside the resolved
    target directory to stay on the same filesystem and avoid EXDEV failures.
    """
    if out.is_symlink():
        if not out.exists():
            raise FileExistsError(f"Export target is a dangling symlink: {out}")
        if not out.is_dir():
            raise NotADirectoryError(f"Export target is not a directory: {out}")
        resolved = out.resolve()
        return resolved, resolved.parent
    if out.exists() and not out.is_dir():
        raise NotADirectoryError(f"Export target is not a directory: {out}")
    resolved = out.resolve(strict=False)
    parent = resolved.parent
    parent.mkdir(parents=True, exist_ok=True)
    parent_resolved = parent.resolve()
    return parent_resolved / resolved.name, parent_resolved


def export_all(db_path: str | Path, out_dir: str | Path, *, lock_timeout: float = _DEFAULT_LOCK_TIMEOUT_S) -> dict[str, Any]:
    """Export funding data from SQLite to ``out_dir``.

    Concurrency & atomicity contract:
    - Calls targeting the same canonical directory are serialized via a bounded
      in-process lock and an OS advisory file lock (default timeout 15s).
    - New target directories are committed via a same-filesystem directory rename.
    - Existing target directories are updated under the target lock via per-file
      backup-and-replace with ``export_manifest.json`` written last and full
      rollback attempted on failure; this is NOT crash-atomic across a sudden
      OS power loss mid-loop.
    - On ``BaseException`` (e.g. SIGINT) or incomplete rollback, the backup
      directory is preserved and (for rollback errors) logged and named in the
      raised ``OSError``.
    """
    out = Path(out_dir)
    if not math.isfinite(lock_timeout) or lock_timeout < 0:
        raise ValueError("lock_timeout must be a finite non-negative number")
    for _ in range(3):
        target_dir, stage_parent = _validate_and_resolve_target(out)
        target_key = os.path.normcase(str(target_dir.resolve(strict=False)))
        with _export_target_lock(target_key, timeout=lock_timeout):
            rechecked_dir, stage_parent = _validate_and_resolve_target(out)
            rechecked_key = os.path.normcase(str(rechecked_dir.resolve(strict=False)))
            if rechecked_key != target_key:
                # Symlink retargeted while waiting for lock; retry against new target.
                continue
            target_dir = rechecked_dir
            return _export_all_locked(db_path, target_dir, stage_parent)
    raise RuntimeError(f"Export target kept changing concurrently: {out}")


def _export_all_locked(db_path: str | Path, target_dir: Path, stage_parent: Path) -> dict[str, Any]:
    data = gather(db_path)
    prefix = f".{target_dir.name or 'export'}-"
    stage_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(stage_parent)))
    try:
        staged_files: dict[str, str] = {}
        staged_files.update(write_csvs(data, stage_dir))
        staged_files.update(write_markdowns(data, stage_dir))

        json_path = stage_dir / "funding_database.json"
        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        staged_files["json"] = str(json_path)

        xlsx_path = stage_dir / "funding_database.xlsx"
        write_xlsx(data, xlsx_path)
        staged_files["xlsx"] = str(xlsx_path)

        out_resolved = target_dir.resolve(strict=False)
        final_files = {key: str(target_dir / Path(sp).name) for key, sp in staged_files.items()}
        final_files["manifest"] = str(target_dir / "export_manifest.json")
        manifest = {
            "generated_at": data["metadata"]["generated_at"],
            "snapshot": SNAPSHOT_FLAG,
            "source_database": data["metadata"]["source_database"],
            "out_dir": str(out_resolved),
            "files": final_files,
            "counts": data["metadata"]["counts"],
        }
        tmp_manifest = stage_dir / "export_manifest.json"
        tmp_manifest.write_text(json.dumps(manifest, indent=2, allow_nan=False), encoding="utf-8")
        # Keep manifest last so a midway failure never publishes a partial manifest.
        staged_files["manifest"] = str(tmp_manifest)

        if not target_dir.exists() and not target_dir.is_symlink():
            stage_dir.rename(target_dir)
            return manifest

        rollback_dir = Path(tempfile.mkdtemp(prefix=f"{prefix}bak-", dir=str(stage_parent)))
        backed_up: list[tuple[Path, Path]] = []
        created: list[Path] = []
        rollback_errors: list[str] = []
        clean_rollback_dir = False
        try:
            for sp in staged_files.values():
                src_file = Path(sp)
                dst_file = target_dir / src_file.name
                if dst_file.is_dir() and not dst_file.is_symlink():
                    raise IsADirectoryError(f"Export file path collides with directory: {dst_file}")
                if dst_file.exists() or dst_file.is_symlink():
                    bak_file = rollback_dir / src_file.name
                    dst_file.replace(bak_file)
                    backed_up.append((bak_file, dst_file))
                else:
                    created.append(dst_file)
                src_file.replace(dst_file)
            clean_rollback_dir = True
        except Exception as exc:
            for dst_file in created:
                try:
                    dst_file.unlink(missing_ok=True)
                except OSError as rb_exc:
                    rollback_errors.append(f"unlink {dst_file.name}: {rb_exc}")
            for bak_file, dst_file in reversed(backed_up):
                if bak_file.exists() or bak_file.is_symlink():
                    try:
                        bak_file.replace(dst_file)
                    except OSError as rb_exc:
                        rollback_errors.append(f"restore {dst_file.name}: {rb_exc}")
            if rollback_errors:
                _LOG.warning(
                    "Export rollback incomplete; backup directory preserved at %s (%s)",
                    rollback_dir,
                    "; ".join(rollback_errors),
                )
                raise OSError(
                    f"Export failed ({exc}) and rollback was incomplete; "
                    f"recoverable backups preserved at {rollback_dir}"
                ) from exc
            clean_rollback_dir = True
            raise
        finally:
            if clean_rollback_dir:
                shutil.rmtree(rollback_dir, ignore_errors=True)
        return manifest
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def default_export_dir(db_path: str | Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(db_path).resolve().parent.parent / "exports" / "scholarships" / f"export_{stamp}-{secrets.token_hex(4)}"
