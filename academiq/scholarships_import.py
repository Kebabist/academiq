"""Idempotent importer for scholarship, funding and internship research files.

Sources are read-only. Everything is validated and written into SQLite, which
becomes the authoritative store. Running the importer twice does not create
duplicates and does not overwrite records edited in the dashboard.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .dashboard import scholarships_db as sdb

IMPORT_VERSION = "1.0"
DEFAULT_SUBDIR = Path("research") / "scholarships-2027"

SOURCE_FILES = [
    "deliverables.json",
    "build_deliverables.py",
    "Iranian_Fully_Funded_MSc_Scholarships_2027_Master.csv",
    "application-plans/DOCUMENT_TRACKER.md",
    "Verified_Scholarships_Application_Readiness.md",
    "Scholarships_2027_Deadlines_Checklist.md",
    "professor-outreach/exports/Programme_Supervisor_Links.csv",
]

DELIVERABLES_JSON_FILENAME = "deliverables.json"
DELIVERABLES_SCHEMA_VERSION = 1
MAX_DELIVERABLES_JSON_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap
_MASTER_RECORD_KEYS = frozenset({
    "id", "country", "university", "faculty", "programme", "scholarship", "administrator",
    "fclass", "iran", "status", "opens", "deadline", "start", "tuition", "fees", "monthly",
    "annual", "other", "insurance", "travel", "costs", "ce", "gpa", "english", "otherreq",
    "appfee", "portal", "purl", "surl", "evidence", "access", "priority", "confidence",
})
_MASTER_REQUIRED_KEYS = ("id", "scholarship")
_MASTER_URL_KEYS = ("portal", "purl", "surl")
_EXCLUDED_RECORD_KEYS = frozenset({"id", "country", "university", "classification", "reason", "url"})
_TOP_DELIVERABLES_KEYS = frozenset({"schema_version", "access", "verified", "conditional", "excluded"})

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_HISTORY_PAREN_RE = re.compile(r"\([^)]*(?:round was|previous|prior cycle|last year|last round|closed)[^)]*\)", re.I)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_TEXT_DATE_RE = re.compile(r"\b(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(20\d{2})\b", re.I)
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_TZ_RE = re.compile(r"(?:\b(?:UTC|GMT|CET|CEST|MEZ|MESZ|SGT|JST|KST|IST|BST|EET|WET|PKT|EST|EDT|PST|PDT|HKT|CST)(?:\s?[+-]\s?\d{1,2}(?::\d{2})?)?\b|\b[A-Z][a-z]{2,12}\s+time\b)", re.I)

_STOPWORDS = {"and", "or", "the", "a", "an", "of", "for", "to", "with", "on", "in", "at", "official", "two", "least", "required", "recommended"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _json_entry_present(path: Path) -> bool:
    """True for regular files, directories, symlinks (incl. broken), or unreadable entries (fail closed)."""
    try:
        return path.exists() or path.is_symlink()
    except PermissionError:
        return True


def find_source_dir(source_dir: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if source_dir:
        candidates.append(Path(source_dir))
    for var in ("ACADEMIQ_PROJECT_ROOT", "PROJECT_ROOT", "ACADEMIQ_WORKSPACE"):
        value = os.environ.get(var)
        if value:
            candidates.append(Path(value) / DEFAULT_SUBDIR)
            candidates.append(Path(value))
    candidates.append(Path.cwd() / DEFAULT_SUBDIR)
    candidates.append(Path(__file__).resolve().parents[2] / DEFAULT_SUBDIR)
    for cand in candidates:
        if _json_entry_present(cand / DELIVERABLES_JSON_FILENAME) or (cand / "build_deliverables.py").is_file():
            return cand.resolve()
        if (cand / "export_manifest.json").is_file() or (cand / "funding_database.json").is_file():
            raise FileNotFoundError(
                "Export folders are not an import source. Restore from a "
                ".sqlite.gz backup, or import the research/scholarships-2027 "
                "source directory.")
    raise FileNotFoundError(
        "Could not find research/scholarships-2027/deliverables.json or build_deliverables.py. "
        "Pass --source <dir> or set ACADEMIQ_PROJECT_ROOT.")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return [dict(row) for row in csv.DictReader(f)]


class _DeliverablesData:
    """Validated static representation of master scholarship deliverables."""

    def __init__(self, access: str, verified: list[dict[str, str]],
                 conditional: list[dict[str, str]], excluded: list[tuple[str, ...]]) -> None:
        self.ACCESS = access
        self.VERIFIED = verified
        self.CONDITIONAL = conditional
        self.EXCLUDED = excluded


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite numeric value {token!r} is not allowed in {DELIVERABLES_JSON_FILENAME}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"Duplicate JSON object key {k!r} in {DELIVERABLES_JSON_FILENAME}")
        out[k] = v
    return out


def _validate_deliverable_url(value: str, label: str) -> None:
    if not value:
        return
    from .discovery.normalize import safe_href

    if not safe_href(value, allow_mailto=False, allow_relative=False):
        raise ValueError(f"Invalid URL for {label}: {value!r}")


def _validate_deliverable_date(value: str, label: str) -> None:
    if value and not sdb.valid_date(value):
        raise ValueError(f"Invalid date for {label} (expected YYYY-MM-DD): {value!r}")


MAX_DELIVERABLES_JSON_DEPTH = 64


def _reject_lone_surrogates(obj: Any, label: str, max_depth: int = MAX_DELIVERABLES_JSON_DEPTH) -> None:
    """Iteratively reject lone UTF-16 surrogates and excessive JSON nesting depth."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"Nesting depth exceeds limit of {max_depth} in {label}")
        if isinstance(cur, str):
            if any(0xD800 <= ord(ch) <= 0xDFFF for ch in cur):
                raise ValueError(f"Lone UTF-16 surrogate character is not allowed in {label}")
        elif isinstance(cur, list):
            for item in cur:
                stack.append((item, depth + 1))
        elif isinstance(cur, dict):
            for k, v in cur.items():
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))


def _load_deliverables_json(path: Path) -> _DeliverablesData:
    """Load and strictly validate schema v1 deliverables.json (data-only, no code execution)."""
    base_dir = path.parent.resolve()
    if path.is_dir():
        raise ValueError(f"{path.name}: expected a JSON file, found a directory")
    try:
        resolved = path.resolve(strict=True)
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        raise ValueError(f"{path.name}: broken symlink or inaccessible file ({exc})") from exc
    if not resolved.is_relative_to(base_dir):
        raise ValueError(f"{path.name}: symlink resolves outside source directory")
    if not resolved.is_file():
        raise ValueError(f"{path.name}: expected a regular JSON file")
    try:
        with resolved.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size > MAX_DELIVERABLES_JSON_BYTES:
                raise ValueError(
                    f"{path.name}: file size {size} bytes exceeds limit of {MAX_DELIVERABLES_JSON_BYTES} bytes"
                )
            raw_bytes = fh.read(MAX_DELIVERABLES_JSON_BYTES + 1)
    except ValueError:
        raise
    except (OSError, MemoryError) as exc:
        raise ValueError(f"Cannot read {path.name}: {exc}") from exc
    if len(raw_bytes) > MAX_DELIVERABLES_JSON_BYTES:
        raise ValueError(
            f"{path.name}: file size exceeds limit of {MAX_DELIVERABLES_JSON_BYTES} bytes"
        )
    try:
        raw_text = raw_bytes.decode("utf-8-sig")
    except (UnicodeDecodeError, MemoryError) as exc:
        raise ValueError(f"Cannot decode {path.name} as UTF-8: {exc}") from exc
    try:
        data = json.loads(
            raw_text,
            parse_constant=_reject_non_finite_json,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (json.JSONDecodeError, RecursionError, MemoryError) as exc:
        raise ValueError(f"Malformed or excessively nested JSON in {path.name}: {exc}") from exc
    _reject_lone_surrogates(data, path.name)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: root value must be a JSON object")
    unknown_top = sorted(set(data) - _TOP_DELIVERABLES_KEYS)
    if unknown_top:
        raise ValueError(f"{path.name}: unknown top-level field(s): {', '.join(unknown_top)}")
    ver = data.get("schema_version")
    if type(ver) is not int or ver != DELIVERABLES_SCHEMA_VERSION:
        raise ValueError(
            f"{path.name}: unsupported schema_version {ver!r}; expected {DELIVERABLES_SCHEMA_VERSION}"
        )
    access = data.get("access", "")
    if not isinstance(access, str):
        raise ValueError(f"{path.name}: field 'access' must be a string")
    access = access.strip()
    _validate_deliverable_date(access, f"{path.name}: access")

    seen_ids: dict[str, str] = {}

    def _check_unique(rec_id: str, section: str) -> None:
        if rec_id in seen_ids:
            raise ValueError(
                f"{path.name}: duplicate id {rec_id!r} in '{section}' (already declared in '{seen_ids[rec_id]}')"
            )
        seen_ids[rec_id] = section

    def _parse_master_list(section: str) -> list[dict[str, str]]:
        raw_list = data.get(section)
        if not isinstance(raw_list, list):
            raise ValueError(f"{path.name}: '{section}' must be a list")
        out_list: list[dict[str, str]] = []
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                raise ValueError(f"{path.name}: {section}[{idx}] must be an object")
            extra_keys = sorted(set(item) - _MASTER_RECORD_KEYS)
            if extra_keys:
                rec_tag = item.get("id") or idx
                raise ValueError(
                    f"{path.name}: {section}[{rec_tag}] has unknown field(s): {', '.join(extra_keys)}"
                )
            for req in _MASTER_REQUIRED_KEYS:
                val = item.get(req)
                if not isinstance(val, str) or not val.strip():
                    rec_tag = item.get("id") or idx
                    raise ValueError(
                        f"{path.name}: {section}[{rec_tag}] missing required non-empty string field '{req}'"
                    )
            rec_id = item["id"].strip()
            _check_unique(rec_id, section)
            norm: dict[str, str] = {}
            for key in _MASTER_RECORD_KEYS:
                if key not in item:
                    norm[key] = ""
                    continue
                val = item[key]
                if not isinstance(val, str):
                    raise ValueError(
                        f"{path.name}: {section}[{rec_id}].{key} must be a string, got {type(val).__name__}"
                    )
                norm[key] = val.strip()
            for ukey in _MASTER_URL_KEYS:
                _validate_deliverable_url(norm[ukey], f"{path.name}: {section}[{rec_id}].{ukey}")
            _validate_deliverable_date(norm["access"], f"{path.name}: {section}[{rec_id}].access")
            out_list.append(norm)
        return out_list

    verified = _parse_master_list("verified")
    conditional = _parse_master_list("conditional")

    raw_excl = data.get("excluded")
    if not isinstance(raw_excl, list):
        raise ValueError(f"{path.name}: 'excluded' must be a list")
    excluded: list[tuple[str, ...]] = []
    for idx, item in enumerate(raw_excl):
        if not isinstance(item, dict):
            raise ValueError(f"{path.name}: excluded[{idx}] must be an object")
        extra_keys = sorted(set(item) - _EXCLUDED_RECORD_KEYS)
        if extra_keys:
            rec_tag = item.get("id") or idx
            raise ValueError(
                f"{path.name}: excluded[{rec_tag}] has unknown field(s): {', '.join(extra_keys)}"
            )
        eid = item.get("id")
        if not isinstance(eid, str) or not eid.strip():
            raise ValueError(f"{path.name}: excluded[{idx}] missing required non-empty string field 'id'")
        eid = eid.strip()
        _check_unique(eid, "excluded")
        norm_excl: dict[str, str] = {}
        for key in _EXCLUDED_RECORD_KEYS:
            if key not in item:
                norm_excl[key] = ""
                continue
            val = item[key]
            if not isinstance(val, str):
                raise ValueError(
                    f"{path.name}: excluded[{eid}].{key} must be a string, got {type(val).__name__}"
                )
            norm_excl[key] = val.strip()
        _validate_deliverable_url(norm_excl["url"], f"{path.name}: excluded[{eid}].url")
        excluded.append((
            norm_excl["id"], norm_excl["country"], norm_excl["university"],
            norm_excl["classification"], norm_excl["reason"], norm_excl["url"],
        ))

    return _DeliverablesData(access=access, verified=verified, conditional=conditional, excluded=excluded)


def _load_deliverables(path: Path):
    """Load legacy trusted local build_deliverables.py (executable Python code)."""
    name = f"academiq_research_deliverables_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _valid_iso_date(y: str, m: str, d: str) -> str | None:
    try:
        return datetime(int(y), int(m), int(d)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _clean_tz(value: str) -> str:
    tz = _s(value).strip(" ().,;")
    tz = re.sub(r"\s+time$", "", tz, flags=re.I)
    low = tz.lower()
    if low.startswith("gmt+"):
        return "UTC+" + tz[4:]
    if low in ("uk", "uk time"):
        return "UK"
    if low == "helsinki":
        return "Europe/Helsinki"
    if low == "taiwan":
        return "Asia/Taipei"
    if low in ("cet", "mez"):
        return "Europe/Paris" if low == "cet" else "Europe/Berlin"
    if low == "cest":
        return "Europe/Paris"
    if low == "mesz":
        return "Europe/Berlin"
    if low in ("uk", "uk time"):
        return "Europe/London"
    return tz


def _extract_dates(text: str) -> list[dict[str, Any]]:
    """Find ISO and '15 Jan 2027' dates with optional nearby time/timezone."""
    found: list[tuple[int, int, str]] = []
    for m in _ISO_DATE_RE.finditer(text):
        iso = _valid_iso_date(m.group(1), m.group(2), m.group(3))
        if iso:
            found.append((m.start(), m.end(), iso))
    for m in _TEXT_DATE_RE.finditer(text):
        month = _MONTHS[m.group(2).lower()[:3]]
        iso = _valid_iso_date(m.group(3), str(month), m.group(1))
        if iso:
            found.append((m.start(), m.end(), iso))
    found.sort()
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for start, end, iso in found:
        tail = text[end:end + 40]
        tm = _TIME_RE.match(tail.lstrip())
        time_val = ""
        tz_val = ""
        if tm:
            time_val = f"{int(tm.group(1)):02d}:{tm.group(2)}"
            after = tail.lstrip()[tm.end():]
            zm = _TZ_RE.match(after.lstrip(" ,("))
            if zm:
                tz_val = _clean_tz(zm.group(0))
        key = (iso, time_val, tz_val)
        if key in seen:
            continue
        seen.add(key)
        out.append({"date": iso, "time": time_val, "timezone": tz_val, "start": start, "end": end})
    return out


def _infer_deadline_type(context: str, default: str = "Scholarship application") -> str:
    low = context.lower()
    if "english" in low or "ielts" in low or "toefl" in low:
        return "English test"
    if "enclosure" in low or "supporting document" in low or "documents" in low or "document update" in low:
        return "Documents"
    if "internal" in low or "sajad" in low:
        return "Internal deadline"
    if "supervisor" in low or "nomination" in low:
        return "Supervisor nomination"
    if "admission" in low and "scholarship" not in low:
        return "University admission"
    return default


def _deadline_rows_from_text(text: str, *, default_type: str = "Scholarship application",
                             confidence: str = "confirmed", source_url: str = "",
                             description: str = "", cycle_label: str = "",
                             single: bool = False) -> list[dict[str, str]]:
    # Mask parenthetical notes about a previous/closed round so historical dates
    # are not imported as current deadlines. Offsets are preserved.
    work = _HISTORY_PAREN_RE.sub(lambda m: " " * len(m.group(0)), text)
    dates = _extract_dates(work)
    if single and dates:
        dates = dates[:1]
    rows: list[dict[str, str]] = []
    prev_end = 0
    for idx, item in enumerate(dates):
        before = work[prev_end:item["start"]]
        # Only look at words after the last closing parenthesis so an annotation
        # that belongs to the previous date is not reused for this date.
        before_clause = before.rsplit(")", 1)[1] if ")" in before else before
        next_start = dates[idx + 1]["start"] if idx + 1 < len(dates) else len(work)
        after = work[item["end"]:next_start][:100]
        dtype = _infer_deadline_type(before_clause, "")
        if not dtype and idx > 0:
            dtype = _infer_deadline_type(after, "")
        if not dtype:
            dtype = default_type
        ctx = (before_clause + " " + after).lower()
        row_confidence = confidence
        if "expected" in ctx and "passed" not in ctx:
            row_confidence = "expected"
        elif "passed" in ctx or "closed" in ctx:
            row_confidence = "confirmed"
        rows.append({
            "deadline_type": dtype,
            "deadline_date": item["date"],
            "deadline_time": item["time"],
            "deadline_timezone": item["timezone"],
            "deadline_date_confidence": row_confidence,
            "cycle_label": cycle_label,
            "description": description or text.strip()[:600],
            "source_url": source_url,
        })
        prev_end = item["end"]
    return rows


# --- source parsers ---------------------------------------------------------

def _parse_tracker(path: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        m = re.match(r"^##\s+(V\d+)\s*(.*)$", line)
        if m:
            current = {
                "id": m.group(1), "title": m.group(2).strip(),
                "status_line": "", "deadlines": [], "docs": [], "lines": [],
            }
            result[current["id"]] = current
            continue
        if line.startswith("## "):
            current = None
            continue
        if current is None:
            continue
        current["lines"].append(line)
        if line.startswith("- Status:"):
            current["status_line"] = line.split(":", 1)[1].strip().rstrip(".").upper()
        elif line.startswith("- Deadline:") or "deadline:" in line.lower() and line.startswith("- "):
            text = line[2:].strip()
            current["deadlines"].append({"text": text, "kind": "deadline"})
        elif line.startswith(("- [ ] ", "- [x] ", "- [X] ")):
            current["docs"].append({"name": line[6:].strip(), "completed": line[3] in "xX"})
    return result


def _parse_plan(path: Path) -> dict[str, Any]:
    text = _read_text(path)
    title = next((ln[2:].strip() for ln in text.splitlines() if ln.startswith("# ")), path.stem)
    title = title.replace(" — application plan", "")
    sections: dict[str, list[str]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            current = line[3:].strip()
            sections[current] = []
        elif current is not None and line:
            sections[current].append(line)
    docs = []
    for line in sections.get("Required documents", []):
        if line.startswith("- "):
            docs.append(line[2:].strip().rstrip("."))
    matches = []
    for line in sections.get("Scored professor matches", []):
        m = re.match(r"^- \*\*(.+?)\*\*\s+—\s+score\s+(\d+)/10,\s*([^.]+)\.\s*(.*)$", line)
        if m:
            rest = m.group(4).strip()
            research = ""
            rm = re.search(r"Research:\s*(.*?)(?:\s+Links:|$)", rest)
            if rm:
                research = rm.group(1).strip().rstrip(".")
            matches.append({
                "name": m.group(1).strip(), "score": int(m.group(2)),
                "recommendation": m.group(3).strip(), "fit_explanation": rest,
                "research_areas": research,
            })
    extra = []
    for heading, lines in sections.items():
        if heading not in ("Status", "Required documents", "Supervisor steps",
                           "Blockers and next actions", "ML, AI, and computer-vision fit",
                           "Supervisor research areas to target", "Scored professor matches"):
            extra.append(f"{heading}: " + " ".join(lines))
    return {
        "id": path.stem.split("_")[0], "title": title, "filename": path.name,
        "docs": docs,
        "blockers": " ".join(ln[2:] if ln.startswith("- ") else ln for ln in sections.get("Blockers and next actions", [])),
        "supervisor_steps": "\n".join(ln[2:] if ln.startswith("- ") else ln for ln in sections.get("Supervisor steps", [])),
        "research_areas": "\n".join(ln[2:] if ln.startswith("- ") else ln for ln in sections.get("Supervisor research areas to target", [])),
        "fit": " ".join(sections.get("ML, AI, and computer-vision fit", [])),
        "extra_notes": "\n".join(extra),
        "professor_matches": matches,
    }


def _parse_readiness(path: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    current = None
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        m = re.match(r"^##\s+(V\d+)\b", line)
        if m:
            current = {"readiness": "", "transcript": ""}
            out[m.group(1)] = current
            continue
        if line.startswith("## "):
            current = None
            continue
        if current is None:
            continue
        if line.lower().startswith("- transcript:"):
            current["transcript"] = line.split(":", 1)[1].strip().rstrip(".")
        elif line.lower().startswith("- readiness:"):
            current["readiness"] = line.split(":", 1)[1].strip().rstrip(".")
    return out


def _parse_checklist(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    section = ""
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        m = re.match(r"^- \[[ xX]\] \*\*([A-Z]\d+)\s+(.*?)\s+—\s+(.*?):\*\*\s*(.*)$", line)
        if m:
            sid, label, date_part, description = (g.strip() for g in m.groups())
        else:
            m = re.match(r"^- \[[ xX]\] \*\*([A-Z]\d+)\s+(.*?):\*\*\s*(.*)$", line)
            if not m:
                continue
            sid, label, description = (g.strip() for g in m.groups())
            date_part = ""
        confidence = "confirmed"
        low_sec = section.lower()
        if "expected" in low_sec:
            confidence = "expected"
        if "passed" in low_sec or "deadline passed" in date_part.lower():
            confidence = "confirmed"
        dates = _extract_dates(date_part)
        first_sentence = description.split(".")[0].strip()
        dtype = _infer_deadline_type(label + " " + date_part + " " + first_sentence)
        rows.append({
            "id": sid, "label": label, "date_part": date_part, "description": description,
            "confidence": confidence, "dates": dates, "deadline_type": dtype,
            "section": section,
        })
    return rows


def _norm_status_master(status: str) -> str:
    s = _s(status).upper()
    if s.startswith("OPEN"):
        return "open"
    if s.startswith("CLOSED") or "DEADLINE PASSED" in s:
        return "closed" if s.startswith("CLOSED") else "passed"
    if s.startswith("UPCOMING"):
        return "upcoming"
    return "not_started"


def _norm_status_glorno(status: str) -> str:
    s = _s(status).lower()
    if s.startswith("open now") or s == "open":
        return "open"
    if s.startswith("upcoming"):
        return "upcoming"
    if s.startswith("near closed") or s.startswith("closed"):
        return "closed"
    return "not_started"


def _funding_category(name: str, level: str) -> str:
    low = name.lower()
    if "erasmus mundus" in low or "consortium" in low:
        return "consortium"
    govt = ("government", "ministry", "embassy", "chevening", "daad", "mext", "chinese government",
            "cgs", "stipendium", "australia awards", "manaaki", "nrf", "maeci", "nawa", "amexcid",
            "türkiye", "turkiye", "gks", "knight-hennessy", "clarendon", "gates cambridge scholarship",
            "swedish institute", "government scholarship", "scholarships for developing")
    if any(k in low for k in govt):
        return "government"
    if level == "tuition_only":
        return "tuition_waiver"
    if any(k in low for k in ("assistantship", "fellowship", "graduate research", "rtp", "stipend")):
        return "research_assistantship"
    return "institutional"


def _funding_components_from_master(r: dict[str, str], verification: str) -> list[dict[str, Any]]:
    mapping = [
        ("tuition", "tuition", r.get("tuition", ""), "total"),
        ("fees", "fees", r.get("fees", ""), "annual"),
        ("stipend", "monthly", r.get("monthly", ""), "monthly"),
        ("stipend", "annual", r.get("annual", ""), "annual"),
        ("other", "other", r.get("other", ""), "unknown"),
        ("insurance", "insurance", r.get("insurance", ""), "unknown"),
        ("airfare", "travel", r.get("travel", ""), "one_time"),
    ]
    components = []
    for ctype, source_field, text, freq in mapping:
        text = _s(text)
        if not text:
            continue
        low = text.lower()
        if ctype in ("insurance", "airfare") and low.startswith(("not ", "none")):
            # still keep the condition text so "not covered" is visible, marked conditional
            pass
        cur = ""
        cm = re.search(r"\b(EUR|USD|GBP|CHF|CAD|AUD|JPY|SGD|DKK|THB|NZD|HKD|CNY|RMB)\b|NT\$", text)
        if cm:
            cur = cm.group(0).upper().replace("NT$", "TWD")
        amount = None
        am = re.search(r"(?:EUR|USD|GBP|CHF|CAD|AUD|JPY|SGD|DKK|THB|NZD|HKD|CNY|RMB|NT\$)\s*([\d][\d,]*(?:\.\d+)?)", text)
        if am:
            try:
                amount = float(am.group(1).replace(",", ""))
            except ValueError:
                amount = None
        guaranteed = 1 if (verification == "verified" and not low.startswith(("none", "not ", "no ")) and not any(
            k in low for k in (
                "not guaranteed", "conditional", "may vary", "selective",
                "not included", "not covered", "not provided", "not available",
                "not explicitly", "not stated", "not specified", "not confirmed",
            ))) else 0
        components.append({
            "component_type": ctype, "description": text, "amount_text": text,
            "amount_value": amount, "currency": cur, "frequency": freq,
            "conditions": "" if guaranteed else "Verify conditions on the official page.",
            "guaranteed": guaranteed, "source_field": source_field,
        })
    return components


def _eligibility_from_glorno(text: str) -> str:
    low = text.lower()
    if "iran is on" in low or "iran is eligible" in low or "iran listed" in low:
        return "confirmed"
    if "all nationalities" in low or "no citizenship" in low or "non-eu" in low or "international" in low:
        return "likely"
    if "not eligible" in low or "ineligible" in low:
        return "not_eligible"
    return "unclear"


def _funding_level_from_glorno(text: str | None) -> str:
    low = str(text or "").lower()
    if not low.strip():
        return "unknown"

    _cur = r"(?:eur|usd|gbp|dkk|sek|nok|chf|cad|aud|thb|nt\$?|jpy|hkd|cny|rmb|€|\$|£)"
    _nonzero_amt = rf"{_cur}\s*(?!0+(?:[.,]0+)?\b)\d[\d,]*(?:\.\d+)?"
    has_stipend_period = bool(re.search(r"/\s*(?:month|mo|year|yr|annum)\b|\b(?:per\s+month|monthly|per\s+year|annual)\b", low))
    # Explicit zero-amount stipend (e.g., "EUR 0/month stipend") does NOT count as a positive stipend.
    zero_stipend = bool(re.search(rf"\b{_cur}\s*0+(?:[.,]0+)?(?:\s*/\s*(?:month|mo|year|yr))?\s+(?:monthly\s+|annual\s+)?(?:stipend|allowance)\b|\b(?:stipend|allowance)\s*[:(]?\s*{_cur}\s*0+(?:[.,]0+)?\b", low))
    has_stipend_amt = (not zero_stipend) and bool(
        re.search(rf"\b(?:stipend|living allowance|monthly allowance|allowance)\b[^.;]{{0,35}}{_nonzero_amt}", low)
        or re.search(rf"{_nonzero_amt}\s*(?:/\s*(?:month|mo|year|yr)|per\s+(?:month|year))?\s+(?:monthly\s+|annual\s+|living\s+)?(?:stipend|allowance)\b", low)
    )
    has_stipend_term = (not zero_stipend) and bool(re.search(r"\b(?:stipend|living allowance|monthly allowance)\b", low))

    no_waiver = bool(re.search(
        r"\bno\s+(?:(?:full|partial)\s+)?(?:tuition\s+(?:fee\s+)?)?waiver\b"
        r"|\bnot\s+a?\s*full\s+tuition\s+waiver\b"
        r"|\btuition\s+(?:fee\s+)?waiver\s*(?::\s*none|\s+(?:is\s+)?not\s+(?:provided|included|covered|offered))\b"
        r"|\bno\s+stipend\s+or\s+tuition\s+(?:fee\s+)?waiver\b",
        low,
    ))
    no_stipend = zero_stipend or bool(re.search(
        r"\bno\s+(?:(?:monthly|annual|living)\s+)?(?:stipend|living allowance)(?:\s+or\s+tuition\s+waiver)?\b"
        r"|\b(?:stipend|living allowance)\s*(?::\s*none|\s+(?:is\s+)?not\s+(?:provided|included|covered|offered|guaranteed))\b",
        low,
    ))
    living_excluded = bool(re.search(
        r"\bliving\s+(?:expenses|costs|allowance)\s+(?:are\s+)?(?:not\s+covered|not\s+included|excluded)\b"
        r"|\bexcludes?\s+living\s+(?:expenses|costs|allowance)\b"
        r"|\bstudents?\s+pay\s+[^.;]{0,25}living\s+(?:expenses|costs)\b",
        low,
    ))
    no_full_sch = bool(re.search(r"\b(?:no|not\s+a?)\s+full\s+scholarship\b", low))
    no_scholarship = bool(re.search(r"\bno\s+scholarship\b", low))
    is_conditional_or_tbd = bool(re.search(
        r"\b(?:not\s+guaranteed|conditional(?:\s+award)?|to\s+be\s+announced|tbd|unspecified|unclear)\b",
        low,
    ))
    partial_waiver = (not no_waiver) and bool(re.search(r"\bpartial\s+tuition\s+(?:fee\s+)?waiver\b", low))
    waiver_only = (not no_waiver) and bool(re.search(r"\btuition\s+(?:fee\s+)?waiver\s+only\b", low))
    full_waiver = (not no_waiver) and (not partial_waiver) and bool(
        re.search(r"\b(?:full|100%)\s+tuition\s+(?:fee\s+)?waiver\b", low)
    )
    waiver = (not no_waiver) and bool(re.search(r"\btuition\b[^.;]{0,20}\bwaiver\b", low))
    has_full_scholarship = (not no_full_sch) and ("full scholarship" in low)
    positive_stipend = (not no_stipend) and (has_stipend_amt or (has_stipend_term and has_stipend_period))

    if re.search(r"\ball admitted students pay\b", low):
        return "unknown"
    if is_conditional_or_tbd:
        return "unknown"
    if (no_waiver or no_full_sch or no_scholarship) and (no_stipend or not positive_stipend) and not (full_waiver or has_full_scholarship):
        return "unknown"
    if no_waiver and no_stipend:
        return "unknown"
    if partial_waiver:
        return "partial"
    if waiver_only and positive_stipend:
        return "partial"
    if waiver_only or (waiver and (no_stipend or living_excluded)):
        return "tuition_only"
    if has_full_scholarship:
        return "tuition_only" if ("tuition only" in low or living_excluded or no_stipend) else "full"
    if full_waiver:
        if positive_stipend and not living_excluded:
            return "full"
        return "tuition_only"
    if waiver and positive_stipend and not living_excluded:
        return "partial"
    if waiver and (
        re.search(r"\bwaiver\s+only\b", low)
        or (not positive_stipend and "living" in low and ("not covered" in low or "not included" in low or "+ fas" in low or "insurance" in low))
    ):
        return "tuition_only"
    if "partial" in low and "full" not in low:
        return "partial"
    if no_stipend or living_excluded:
        return "tuition_only" if waiver else "unknown"
    if no_waiver or no_full_sch or no_scholarship:
        return "partial" if positive_stipend else "unknown"
    if positive_stipend or (has_stipend_term and not no_stipend) or waiver or bool(re.search(r"\b(?:award|allowance)\b", low)):
        return "partial"
    if "tuition" in low and "pay tuition" not in low:
        return "partial"
    return "unknown"


def _norm_name(name: str) -> str:
    value = name.lower()
    value = re.sub(r"\b\d{3,4}\b", " ", value)
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _doc_tokens(name: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", name.lower())
    return {w for w in words if w not in _STOPWORDS and len(w) > 1}


_DEGREE_DOC_GROUPS = (
    {"bachelor", "bsc", "undergraduate"},
    {"master", "masters", "msc"},
    {"phd", "doctoral", "doctorate"},
)


def _doc_matches(a: str, b: str) -> bool:
    na, nb = _norm_name(a), _norm_name(b)
    if na == nb:
        return True
    ta, tb = _doc_tokens(a), _doc_tokens(b)
    if not ta or not tb:
        return False
    # Never collapse distinct degree-level documents (e.g. Bachelor vs Master transcript).
    deg_a = {i for i, grp in enumerate(_DEGREE_DOC_GROUPS) if ta & grp}
    deg_b = {i for i, grp in enumerate(_DEGREE_DOC_GROUPS) if tb & grp}
    if deg_a and deg_b and deg_a != deg_b:
        return False
    overlap = len(ta & tb) / min(len(ta), len(tb))
    return overlap >= 0.72


# --- import engine -----------------------------------------------------------

class Importer:
    def __init__(self, db_path: str | Path, source_dir: Path, report_dir: Path | None = None):
        self.db_path = Path(db_path)
        self.source_dir = Path(source_dir)
        self.report_dir = Path(report_dir) if report_dir else None
        self.now = _now()
        self.today = _today()
        self.run_id: int | None = None
        self.report: dict[str, Any] = {
            "import_version": IMPORT_VERSION,
            "started_at": self.now,
            "source_dir": str(self.source_dir),
            "database": str(self.db_path),
            "source_files": [],
            "source_files_processed": 0,
            "records_discovered": {},
            "scholarships": {"inserted": 0, "updated": 0, "unchanged": 0, "manual_edits_kept": 0},
            "internships": {"inserted": 0, "updated": 0, "unchanged": 0, "manual_edits_kept": 0},
            "funding_components": {"inserted": 0, "existing": 0},
            "deadlines": {"inserted": 0, "existing": 0, "updated": 0},
            "documents": {"inserted": 0, "existing": 0, "updated": 0},
            "professor_links": {"inserted": 0, "existing": 0, "updated": 0},
            "duplicates_prevented": 0,
            "conflicts": [],
            "review": [],
            "rejected": [],
        }

    # -- helpers
    def _connect(self) -> sqlite3.Connection:
        os.environ.setdefault("ACADEMIQ_DB_PATH", str(self.db_path))
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _source(self, rel: str) -> Path | None:
        path = self.source_dir / rel
        if path.is_file():
            if rel not in self.report["source_files"]:
                self.report["source_files"].append(rel)
            return path
        # Fall back to the newest dated Glorno export when the recorded date changes.
        if "Glorno_" in rel and "*" in rel:
            pattern = rel
            candidates = sorted((self.source_dir).glob(pattern))
            if candidates:
                path = candidates[-1]
                if str(path.relative_to(self.source_dir)) not in self.report["source_files"]:
                    self.report["source_files"].append(str(path.relative_to(self.source_dir)))
                return path
            return None
        if rel.startswith("Glorno_"):
            pattern = rel.split("_20", 1)[0] + "_*.csv"
            candidates = sorted((self.source_dir).glob(pattern))
            if candidates:
                path = candidates[-1]
                if str(path.relative_to(self.source_dir)) not in self.report["source_files"]:
                    self.report["source_files"].append(str(path.relative_to(self.source_dir)))
                return path
        self.report["rejected"].append({"file": rel, "reason": "source file not found"})
        return None

    def _log(self, conn, entity_type: str, entity_id: str, action: str, **kw) -> None:
        conn.execute(
            """INSERT INTO funding_history
               (entity_type, entity_id, action, field_name, old_value, new_value,
                summary, changed_by, changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'import', ?)""",
            (entity_type, str(entity_id), action, kw.get("field_name"),
             None if kw.get("old") is None else str(kw.get("old")),
             None if kw.get("new") is None else str(kw.get("new")),
             kw.get("summary"), self.now))

    # -- scholarships
    def _upsert_scholarship(self, conn, rec: dict[str, Any]) -> str | None:
        sid = rec.get("id")
        if not sid or not rec.get("name"):
            self.report["rejected"].append({"id": sid, "reason": "missing id or name"})
            return None
        if rec.get("verification_status") == "verified" and not (
                _s(rec.get("source_url")) or _s(rec.get("source_evidence"))):
            self.report["rejected"].append({
                "id": sid, "reason": "verified record requires source URL or source evidence"})
            return None
        existing = conn.execute("SELECT * FROM scholarships WHERE id = ?", (sid,)).fetchone()
        if existing is None:
            cols = list(rec.keys())
            conn.execute(
                f"INSERT INTO scholarships ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [rec[c] for c in cols])
            sdb._ensure_program(conn, rec)
            self._log(conn, "scholarship", sid, "import_create", summary=f"Imported from {rec.get('source_file')}")
            self.report["scholarships"]["inserted"] += 1
            return sid
        existing = dict(existing)
        if existing.get("manually_edited"):
            self.report["scholarships"]["manual_edits_kept"] += 1
            self.report["duplicates_prevented"] += 1
            return sid
        changes = {}
        for key, value in rec.items():
            if key in ("id", "created_at", "updated_at", "manually_edited", "imported_at", "import_run_id"):
                continue
            old = existing.get(key)
            if _s(old) == _s(value):
                continue
            # Never erase existing imported data with an empty source value.
            if not _s(value) and _s(old):
                continue
            changes[key] = value
        if changes and not (set(changes) <= {"access_date", "last_verified_date"}):
            changes["updated_at"] = self.now
            changes["imported_at"] = self.now
            changes["import_run_id"] = self.run_id
            cols = list(changes.keys())
            conn.execute(f"UPDATE scholarships SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                         [changes[c] for c in cols] + [sid])
            for key in changes:
                if key not in ("updated_at", "imported_at", "import_run_id") and key in rec:
                    self._log(conn, "scholarship", sid, "import_update", field_name=key,
                              old=existing.get(key), new=changes[key], summary="Re-import update")
            self.report["scholarships"]["updated"] += 1
        else:
            self.report["scholarships"]["unchanged"] += 1
            self.report["duplicates_prevented"] += 1
        return sid

    def _add_funding_if_missing(self, conn, sid: str, comp: dict[str, Any], *, manual_edit: bool = False) -> None:
        if manual_edit:
            self.report["funding_components"]["existing"] += 1
            self.report["duplicates_prevented"] += 1
            return
        existing = conn.execute(
            "SELECT id FROM scholarship_funding WHERE scholarship_id = ? AND component_type = ? AND source_field = ?",
            (sid, comp["component_type"], comp.get("source_field", "import"))).fetchone()
        if existing:
            self.report["funding_components"]["existing"] += 1
            self.report["duplicates_prevented"] += 1
            return
        conn.execute(
            """INSERT INTO scholarship_funding
               (scholarship_id, component_type, description, amount_text, amount_value,
                currency, frequency, conditions, guaranteed, source_field, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, comp["component_type"], comp.get("description", ""), comp.get("amount_text", ""),
             comp.get("amount_value"), comp.get("currency", ""), comp.get("frequency", ""),
             comp.get("conditions", ""), comp.get("guaranteed", 0),
             comp.get("source_field", "import"), self.now, self.now))
        self.report["funding_components"]["inserted"] += 1

    def _add_deadline_if_missing(self, conn, sid: str, d: dict[str, str],
                                 program_cache: dict[str, str]) -> None:
        date = _s(d.get("deadline_date"))
        if not date:
            return
        dtype = _s(d.get("deadline_type")) or "Scholarship application"
        existing = conn.execute(
            "SELECT id FROM program_deadlines WHERE scholarship_id = ? AND deadline_date = ? AND deadline_type = ?",
            (sid, date, dtype)).fetchone()
        if existing:
            # Backfill missing time/timezone on an existing deadline without touching user edits.
            old_row = conn.execute(
                "SELECT deadline_time, deadline_timezone, deadline_date_confidence FROM program_deadlines WHERE id = ?",
                (existing["id"],)).fetchone()
            new_time = _s(d.get("deadline_time"))
            new_tz = _s(d.get("deadline_timezone"))
            fill = {}
            if new_time and not _s(old_row["deadline_time"]):
                fill["deadline_time"] = new_time
            if new_tz and not _s(old_row["deadline_timezone"]):
                fill["deadline_timezone"] = new_tz
            if fill:
                cols = list(fill.keys())
                conn.execute(
                    f"UPDATE program_deadlines SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                    [fill[c] for c in cols] + [existing["id"]])
                self.report["deadlines"]["updated"] += 1
            self.report["deadlines"]["existing"] += 1
            self.report["duplicates_prevented"] += 1
            return
        pid = program_cache.get(sid)
        if not pid:
            row = conn.execute("SELECT * FROM scholarships WHERE id = ?", (sid,)).fetchone()
            if not row:
                self.report["rejected"].append({"id": sid, "reason": "deadline references unknown scholarship", "deadline": d})
                return
            pid = sdb._ensure_program(conn, dict(row))
            program_cache[sid] = pid
        conn.execute(
            """INSERT INTO program_deadlines
               (university_program_id, deadline_type, deadline_date, deadline_date_confidence,
                cycle_label, description, source_url, deadline_time, deadline_timezone, scholarship_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (pid, dtype, date, _s(d.get("deadline_date_confidence")) or "confirmed",
             _s(d.get("cycle_label")), _s(d.get("description"))[:900],
             _s(d.get("source_url")), _s(d.get("deadline_time")), _s(d.get("deadline_timezone")), sid))
        self.report["deadlines"]["inserted"] += 1

    def _add_deadlines_for_source(self, conn, sid: str, rows: list[dict[str, str]],
                                  program_cache: dict[str, str]) -> None:
        rows = [d for d in rows if _s(d.get("deadline_date"))]
        if not rows:
            return
        existing = conn.execute(
            "SELECT deadline_date, deadline_type FROM program_deadlines WHERE scholarship_id = ?",
            (sid,)).fetchall()
        existing_by_type: dict[str, set[str]] = {}
        for row in existing:
            existing_by_type.setdefault(_s(row["deadline_type"]), set()).add(_s(row["deadline_date"]))
        source_by_type: dict[str, set[str]] = {}
        for d in rows:
            typ = _s(d.get("deadline_type")) or "Scholarship application"
            source_by_type.setdefault(typ, set()).add(_s(d.get("deadline_date")))
        existing_keys = {(date, typ) for typ, dates in existing_by_type.items() for date in dates}
        manual_row = conn.execute(
            "SELECT manually_edited FROM scholarships WHERE id = ?", (sid,)).fetchone()
        if manual_row and manual_row["manually_edited"]:
            for d in rows:
                typ = _s(d.get("deadline_type")) or "Scholarship application"
                if (_s(d.get("deadline_date")), typ) in existing_keys:
                    self._add_deadline_if_missing(conn, sid, d, program_cache)
                else:
                    self.report["duplicates_prevented"] += 1
            return
        leftover_by_type: dict[str, list[dict[str, str]]] = {}
        for d in rows:
            typ = _s(d.get("deadline_type")) or "Scholarship application"
            if (_s(d.get("deadline_date")), typ) not in existing_keys:
                leftover_by_type.setdefault(typ, []).append(d)
        conflict_types: set[str] = set()
        for typ, leftover_rows in leftover_by_type.items():
            old_dates = existing_by_type.get(typ, set())
            dates = source_by_type.get(typ, set())
            if old_dates and old_dates - dates:
                conflict_types.add(typ)
                self.report["conflicts"].append({
                    "id": sid, "field": "deadline", "deadline_type": typ,
                    "source_a": "database",
                    "value_a": ", ".join(sorted(old_dates)),
                    "source_b": "source",
                    "value_b": ", ".join(sorted(dates)),
                    "resolution": "Kept existing deadlines; changed source needs manual review.",
                })
        for d in rows:
            typ = _s(d.get("deadline_type")) or "Scholarship application"
            if typ in conflict_types:
                self.report["duplicates_prevented"] += 1
                continue
            self._add_deadline_if_missing(conn, sid, d, program_cache)

    def _append_scholarship_note(self, conn, sid: str, line: str, marker: str) -> None:
        row = conn.execute("SELECT notes, manually_edited FROM scholarships WHERE id = ?", (sid,)).fetchone()
        if not row or row["manually_edited"]:
            return
        current = _s(row["notes"])
        if marker and marker in current:
            self.report["duplicates_prevented"] += 1
            return
        updated = (current + "\n" if current else "") + line
        conn.execute("UPDATE scholarships SET notes = ?, updated_at = ? WHERE id = ?",
                     (updated, self.now, sid))
        self._log(conn, "scholarship", sid, "import_update", field_name="notes",
                  old=current, new=updated, summary="Preserved source deadline text")

    def _add_document_if_missing(self, conn, sid: str, name: str, *, completed: bool = False,
                                 doc_type: str = "", notes: str = "", source: str = "",
                                 update_existing: bool = False, manual_edit: bool = False) -> bool:
        name = _s(name).rstrip(".")
        if not name:
            return False
        rows = conn.execute(
            "SELECT id, name, completed, submission_status FROM scholarship_documents WHERE scholarship_id = ?",
            (sid,)).fetchall()
        for row in rows:
            if _doc_matches(row["name"], name):
                if update_existing and not manual_edit:
                    old_completed = 1 if row["completed"] else 0
                    new_completed = 1 if completed else 0
                    cur_sub = _s(row["submission_status"]) or "not_started"
                    if old_completed != new_completed:
                        new_sub = cur_sub if cur_sub in ("submitted", "waived") else ("ready" if completed else "not_started")
                        conn.execute(
                            """UPDATE scholarship_documents
                               SET completed = ?, completed_at = ?, submission_status = ?, updated_at = ?
                               WHERE id = ?""",
                            (new_completed, self.now if completed else None,
                             new_sub, self.now, row["id"]))
                        self._log(conn, "scholarship", sid, "document_sync",
                                  field_name=f"document:{row['id']}", old=old_completed,
                                  new=new_completed, summary="Updated completion from DOCUMENT_TRACKER.md")
                        self.report["documents"]["updated"] += 1
                        return True
                self.report["documents"]["existing"] += 1
                self.report["duplicates_prevented"] += 1
                return False
        order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM scholarship_documents WHERE scholarship_id = ?",
            (sid,)).fetchone()[0]
        conn.execute(
            """INSERT INTO scholarship_documents
               (scholarship_id, name, doc_type, notes, completed, completed_at,
                submission_status, sort_order, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, name, doc_type, notes, 1 if completed else 0,
             self.now if completed else None, "ready" if completed else "not_started",
             order, self.now, self.now))
        self.report["documents"]["inserted"] += 1
        return True

    def _add_link_if_missing(self, conn, sid: str, professor_id: str, *,
                             fit_explanation: str = "", research_areas: str = "",
                             evidence: str = "", match_confidence: str = "manual",
                             source: str = "", manual_edit: bool = False) -> None:
        existing = conn.execute(
            "SELECT * FROM scholarship_professors WHERE scholarship_id = ? AND professor_id = ?",
            (sid, professor_id)).fetchone()
        if existing:
            existing = dict(existing)
            if (not manual_edit and match_confidence == "scored_plan"
                    and existing.get("match_confidence") == "institution_match"
                    and not existing.get("fit_explanation", "").startswith("scored")):
                conn.execute(
                    """UPDATE scholarship_professors SET fit_explanation = ?, research_areas = ?,
                              evidence = ?, match_confidence = ?, updated_at = ?
                       WHERE scholarship_id = ? AND professor_id = ?""",
                    (fit_explanation or existing.get("fit_explanation", ""),
                     research_areas or existing.get("research_areas", ""),
                     evidence or existing.get("evidence", ""), match_confidence, self.now,
                     sid, professor_id))
                self._log(conn, "scholarship", sid, "import_link_update",
                          field_name=f"professor:{professor_id}", new=match_confidence,
                          summary=f"Updated link from {source}")
                self.report["professor_links"]["updated"] += 1
            else:
                self.report["professor_links"]["existing"] += 1
                self.report["duplicates_prevented"] += 1
            return
        conn.execute(
            """INSERT INTO scholarship_professors
               (scholarship_id, professor_id, fit_explanation, research_areas, evidence,
                match_confidence, match_status, supervision_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'research_match', 'unconfirmed', ?, ?)""",
            (sid, professor_id, fit_explanation, research_areas, evidence,
             match_confidence, self.now, self.now))
        self.report["professor_links"]["inserted"] += 1

    # -- internships
    def _upsert_internship(self, conn, rec: dict[str, Any]) -> None:
        iid = rec.get("id")
        if not iid or not rec.get("position"):
            self.report["rejected"].append({"id": iid, "reason": "missing internship id or position"})
            return
        existing = conn.execute("SELECT * FROM internships WHERE id = ?", (iid,)).fetchone()
        if existing is None:
            cols = list(rec.keys())
            conn.execute(f"INSERT INTO internships ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                         [rec[c] for c in cols])
            self.report["internships"]["inserted"] += 1
            return
        existing = dict(existing)
        if existing.get("manually_edited"):
            self.report["internships"]["manual_edits_kept"] += 1
            self.report["duplicates_prevented"] += 1
            return
        changes = {}
        for key, value in rec.items():
            if key in ("id", "created_at", "updated_at", "manually_edited", "imported_at", "import_run_id"):
                continue
            if _s(value) == "" and _s(existing.get(key)) != "":
                continue
            if _s(existing.get(key)) != _s(value):
                changes[key] = value
        if changes and not (set(changes) <= {"access_date", "last_verified_date"}):
            changes["updated_at"] = self.now
            changes["imported_at"] = self.now
            changes["import_run_id"] = self.run_id
            cols = list(changes.keys())
            conn.execute(f"UPDATE internships SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                         [changes[c] for c in cols] + [iid])
            for key, value in changes.items():
                if key not in ("updated_at", "imported_at", "import_run_id"):
                    self._log(conn, "internship", iid, "import_update", field_name=key,
                              old=existing.get(key), new=value, summary="Updated from internships CSV")
            self.report["internships"]["updated"] += 1
        else:
            self.report["internships"]["unchanged"] += 1
            self.report["duplicates_prevented"] += 1

    # -- main
    def run(self) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database not found: {self.db_path}")
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO funding_imports (started_at, source_dir) VALUES (?, ?)",
                (self.now, str(self.source_dir)))
            self.run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            self._import_master(conn)
            self._import_plans_and_tracker(conn)
            self._import_glorno_funding(conn)
            self._import_internships(conn)
            self._import_links(conn)
            self._finalize(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._write_report_files()
        return self.report

    def _import_master(self, conn) -> None:
        json_path = self.source_dir / DELIVERABLES_JSON_FILENAME
        if _json_entry_present(json_path):
            # Explicit precedence: when deliverables.json exists (even as directory/broken symlink), fail closed and NEVER fall back to Python.
            if DELIVERABLES_JSON_FILENAME not in self.report["source_files"]:
                self.report["source_files"].append(DELIVERABLES_JSON_FILENAME)
            module = _load_deliverables_json(json_path)
            source_name = DELIVERABLES_JSON_FILENAME
            source_file = DELIVERABLES_JSON_FILENAME
        else:
            path = self._source("build_deliverables.py")
            if path is None:
                raise FileNotFoundError(
                    "deliverables.json or build_deliverables.py is required for the scholarship master records"
                )
            module = _load_deliverables(path)
            source_name = "build_deliverables.py"
            source_file = "build_deliverables.py"
        self.report["source_files_processed"] += 1
        verified = list(getattr(module, "VERIFIED", []))
        conditional = list(getattr(module, "CONDITIONAL", []))
        excluded = list(getattr(module, "EXCLUDED", []))
        self.report["records_discovered"].update({
            "master_verified": len(verified), "master_conditional": len(conditional),
            "master_excluded": len(excluded),
        })
        program_cache: dict[str, str] = {}

        for group, verification in ((verified, "verified"), (conditional, "conditional")):
            for r in group:
                iran_raw = _s(r.get("iran")).upper()
                iran = {"CONFIRMED": "confirmed", "LIKELY": "likely", "UNCLEAR": "unclear"}.get(iran_raw, "unknown")
                level = "full" if verification == "verified" or _s(r.get("fclass")).upper().endswith("CONDITIONAL") else "unknown"
                rec = {
                    "id": r["id"], "created_at": self.now, "updated_at": self.now,
                    "imported_at": self.now, "import_run_id": self.run_id,
                    "manually_edited": 0, "archived": 0,
                    "name": _s(r.get("scholarship")), "university": _s(r.get("university")),
                    "country": _s(r.get("country")), "faculty": _s(r.get("faculty")),
                    "programme": _s(r.get("programme")), "degree_level": "master",
                    "administrator": _s(r.get("administrator")),
                    "description": "", "official_url": _s(r.get("purl")),
                    "programme_url": _s(r.get("purl")), "application_portal": _s(r.get("portal")),
                    "scholarship_url": _s(r.get("surl")),
                    "funding_category": _funding_category(_s(r.get("scholarship")), level),
                    "funding_level": level,
                    "funding_summary": _s(r.get("annual")) or _s(r.get("tuition")),
                    "eligibility_status": iran, "eligibility_notes": "",
                    "verification_status": verification,
                    "application_status": _norm_status_master(r.get("status", "")),
                    "application_cycle": _s(r.get("status")),
                    "opens_date": _first_date(_s(r.get("opens"))),
                    "next_cycle": _next_cycle_text(r),
                    "programme_start": _s(r.get("start")),
                    "research_fit": _s(r.get("ce")), "gpa_requirement": _s(r.get("gpa")),
                    "english_requirement": _s(r.get("english")),
                    "other_requirements": _s(r.get("otherreq")),
                    "application_fee": _s(r.get("appfee")),
                    "costs_candidate_pays": _s(r.get("costs")),
                    "notes": "", "blockers": "", "supervisor_steps": "",
                    "supervisor_research_areas": "", "readiness": "", "transcript_status": "",
                    "source_file": source_file, "source_id": r["id"],
                    "source_url": _s(r.get("surl")) or _s(r.get("purl")),
                    "source_evidence": _s(r.get("evidence")),
                    "access_date": _s(r.get("access")), "last_verified_date": _s(r.get("access")),
                    "priority_rank": _s(r.get("priority")), "evidence_confidence": _s(r.get("confidence")),
                }
                if self._upsert_scholarship(conn, rec) is None:
                    continue
                is_manual = bool((conn.execute("SELECT manually_edited FROM scholarships WHERE id=?", (r["id"],)).fetchone() or [0])[0])
                for comp in _funding_components_from_master(r, verification):
                    self._add_funding_if_missing(conn, r["id"], comp, manual_edit=is_manual)
                deadline_text = _s(r.get("deadline"))
                if deadline_text:
                    deadline_confidence = "expected" if any(
                        token in deadline_text.lower()
                        for token in ("expected", "not yet published", "not announced", "not yet verified")) \
                        else "confirmed"
                    deadline_rows = _deadline_rows_from_text(
                        deadline_text, default_type="Scholarship application",
                        confidence=deadline_confidence, source_url=rec["scholarship_url"],
                        description=f"{r['id']} deadline: {deadline_text}",
                        cycle_label=_s(r.get("status")))
                    if deadline_rows:
                        self._add_deadlines_for_source(conn, r["id"], deadline_rows, program_cache)
                    else:
                        self._append_scholarship_note(
                            conn, r["id"], f"Deadline detail: {deadline_text}", deadline_text)

        # build_deliverables EXCLUDED tuples: (id, country, university/programme, classification, reason, url)
        for e in excluded:
            eid, country, university, classification, reason, url = (list(e) + [""] * 6)[:6]
            low_reason = _s(reason).lower()
            low_class = _s(classification).upper()
            if low_class == "INELIGIBLE" or "iran is not" in low_reason or "iran is not on" in low_reason:
                iran, level = "not_eligible", "unknown"
            elif "NOT FULLY FUNDED" in low_class or "not fully funded" in low_reason or "below the official" in low_reason or "partial" in low_reason:
                iran, level = "unknown", "partial"
            else:
                iran, level = "unknown", "unknown"
            name_text = _s(university)
            rec = {
                "id": eid, "created_at": self.now, "updated_at": self.now,
                "imported_at": self.now, "import_run_id": self.run_id,
                "manually_edited": 0, "archived": 0,
                "name": name_text, "university": name_text, "country": _s(country),
                "faculty": "", "programme": "", "degree_level": "master",
                "administrator": "", "description": _s(reason), "official_url": _s(url),
                "programme_url": _s(url), "application_portal": "", "scholarship_url": _s(url),
                "funding_category": _funding_category(name_text, level),
                "funding_level": level, "funding_summary": _s(reason)[:400],
                "eligibility_status": iran, "eligibility_notes": _s(classification),
                "verification_status": "excluded", "application_status": "excluded",
                "application_cycle": "Excluded", "opens_date": "",
                "next_cycle": "", "programme_start": "", "research_fit": "",
                "gpa_requirement": "", "english_requirement": "", "other_requirements": "",
                "application_fee": "", "costs_candidate_pays": "",
                "notes": _s(reason), "blockers": "", "supervisor_steps": "",
                "supervisor_research_areas": "", "readiness": "", "transcript_status": "",
                "source_file": source_file, "source_id": eid, "source_url": _s(url),
                "source_evidence": _s(reason), "access_date": getattr(module, "ACCESS", ""),
                "last_verified_date": getattr(module, "ACCESS", ""), "priority_rank": "",
                "evidence_confidence": "",
            }
            self._upsert_scholarship(conn, rec)
            is_manual = bool((conn.execute("SELECT manually_edited FROM scholarships WHERE id=?", (eid,)).fetchone() or [0])[0])
            self._add_funding_if_missing(conn, eid, {
                "component_type": "other", "description": _s(reason),
                "amount_text": "", "amount_value": None, "currency": "",
                "frequency": "unknown", "conditions": "Excluded reason from master record",
                "guaranteed": 0, "source_field": "excluded_reason"}, manual_edit=is_manual)

        # Cross-check the generated master CSV against build_deliverables.py.
        csv_path = self._source("Iranian_Fully_Funded_MSc_Scholarships_2027_Master.csv")
        if csv_path is not None:
            self.report["source_files_processed"] += 1
            csv_rows = _read_csv(csv_path)
            self.report["records_discovered"]["master_csv"] = len(csv_rows)
            by_id = {r["id"]: r for r in verified}
            csv_ids = {_s(row.get("ID")) for row in csv_rows}
            if csv_ids != set(by_id):
                self.report["conflicts"].append({
                    "id": "master_csv", "field": "ID set",
                    "source_a": source_name, "value_a": ",".join(sorted(by_id)),
                    "source_b": csv_path.name, "value_b": ",".join(sorted(csv_ids)),
                    "resolution": f"Kept {source_name} records; CSV rows not matching were reviewed.",
                })
            for row in csv_rows:
                rid = _s(row.get("ID"))
                base = by_id.get(rid)
                if not base:
                    self.report["review"].append({"id": rid, "issue": "CSV row has no master record"})
                    continue
                comparisons = [
                    ("scholarship", base.get("scholarship"), row.get("Scholarship")),
                    ("funding classification", base.get("fclass"), row.get("Funding Classification")),
                    ("Iranian eligibility", base.get("iran"), row.get("Iranian Eligibility")),
                    ("application status", base.get("status"), row.get("Application Status")),
                    ("deadline", base.get("deadline"), row.get("Application Deadline")),
                    ("scholarship URL", base.get("surl"), row.get("Scholarship Official URL")),
                ]
                for field, a, b in comparisons:
                    if _s(a) != _s(b):
                        self.report["conflicts"].append({
                            "id": rid, "field": field,
                            "source_a": source_name, "value_a": _s(a)[:200],
                            "source_b": csv_path.name, "value_b": _s(b)[:200],
                            "resolution": f"Kept {source_name} value in the database.",
                        })

    def _import_plans_and_tracker(self, conn) -> None:
        tracker_path = self._source("application-plans/DOCUMENT_TRACKER.md")
        readiness_path = self._source("Verified_Scholarships_Application_Readiness.md")
        checklist_path = self._source("Scholarships_2027_Deadlines_Checklist.md")
        tracker = {}
        if tracker_path:
            self.report["source_files_processed"] += 1
            tracker = _parse_tracker(tracker_path)
            self.report["records_discovered"]["tracker_scholarships"] = len(tracker)
        readiness = {}
        if readiness_path:
            self.report["source_files_processed"] += 1
            readiness = _parse_readiness(readiness_path)
        plans_dir = self.source_dir / "application-plans"
        plans = []
        if plans_dir.is_dir():
            for p in sorted(plans_dir.glob("V*.md")):
                try:
                    plans.append(_parse_plan(p))
                    self.report["source_files"].append(f"application-plans/{p.name}")
                except Exception as exc:
                    self.report["rejected"].append({"file": p.name, "reason": str(exc)})
            if plans:
                self.report["source_files_processed"] += 1
            self.report["records_discovered"]["application_plans"] = len(plans)
        plan_by_id = {p["id"]: p for p in plans}
        program_cache: dict[str, str] = {}

        for sid in sorted(set(tracker) | set(plan_by_id) | set(readiness)):
            sch = conn.execute("SELECT * FROM scholarships WHERE id = ?", (sid,)).fetchone()
            if not sch:
                self.report["review"].append({"id": sid, "issue": "tracker/plan has no scholarship record"})
                continue
            sch = dict(sch)
            tr = tracker.get(sid, {})
            plan = plan_by_id.get(sid, {})
            ready = readiness.get(sid, {})
            updates = {}
            if plan:
                if plan.get("blockers"):
                    updates["blockers"] = plan["blockers"]
                if plan.get("supervisor_steps"):
                    updates["supervisor_steps"] = plan["supervisor_steps"]
                if plan.get("research_areas"):
                    updates["supervisor_research_areas"] = plan["research_areas"]
                if plan.get("fit") and not _s(sch.get("description")):
                    updates["description"] = plan["fit"]
                if plan.get("extra_notes"):
                    current_notes = _s(sch.get("notes"))
                    if plan["extra_notes"] not in current_notes:
                        updates["notes"] = (current_notes + "\n" + plan["extra_notes"]).strip()
            if ready:
                if ready.get("readiness"):
                    updates["readiness"] = ready["readiness"]
                if ready.get("transcript"):
                    updates["transcript_status"] = ready["transcript"]
            if tr.get("status_line"):
                mapped = _norm_status_master(tr["status_line"])
                if mapped in sdb.APPLICATION_STATUSES and not sch.get("manually_edited"):
                    updates["application_status"] = mapped
            updates = {k: v for k, v in updates.items() if _s(sch.get(k)) != _s(v)}
            if updates and not sch.get("manually_edited"):
                cols = list(updates.keys())
                conn.execute(f"UPDATE scholarships SET {', '.join(f'{c} = ?' for c in cols)}, updated_at = ? WHERE id = ?",
                             [updates[c] for c in cols] + [self.now, sid])
                for key, value in updates.items():
                    self._log(conn, "scholarship", sid, "import_update", field_name=key,
                              old=sch.get(key), new=value, summary="Filled from application plan/tracker")
            # Tracker deadlines
            for item in tr.get("deadlines", []):
                deadline_rows = _deadline_rows_from_text(
                    item["text"], default_type="Scholarship application",
                    confidence="confirmed", source_url=_s(sch.get("scholarship_url")),
                    description=f"{sid} tracker: {item['text']}",
                    cycle_label=_s(sch.get("application_cycle")))
                if deadline_rows:
                    self._add_deadlines_for_source(conn, sid, deadline_rows, program_cache)
            # Tracker documents (canonical completion state; respect manually_edited)
            is_manual = bool(sch.get("manually_edited"))
            for doc in tr.get("docs", []):
                self._add_document_if_missing(conn, sid, doc["name"], completed=doc["completed"],
                                              doc_type="tracker", source="DOCUMENT_TRACKER.md",
                                              update_existing=True, manual_edit=is_manual)
            # Plan documents (add only if not already represented; respect manually_edited)
            for name in plan.get("docs", []):
                self._add_document_if_missing(conn, sid, name, completed=False,
                                              doc_type="plan", source=plan.get("filename", ""),
                                              manual_edit=is_manual)
            # Scored professor matches text is linked later in _import_links

        if checklist_path:
            self.report["source_files_processed"] += 1
            items = _parse_checklist(checklist_path)
            self.report["records_discovered"]["checklist_items"] = len(items)
            for item in items:
                sid = item["id"]
                sch = conn.execute("SELECT * FROM scholarships WHERE id = ?", (sid,)).fetchone()
                if not sch:
                    self.report["review"].append({"id": sid, "issue": "deadlines checklist item has no scholarship record",
                                                  "label": item["label"]})
                    continue
                sch = dict(sch)
                if not item["dates"]:
                    # No exact date: keep as expected-window or undated text in notes instead of inventing a date.
                    if item.get("date_part"):
                        line = f"Expected window ({item['section']}): {item['label']} — {item['date_part']}. {item['description']}"
                        marker = item["date_part"]
                    else:
                        line = f"Undated deadline ({item['section']}): {item['label']} — {item['description']}"
                        marker = item["description"]
                    self._append_scholarship_note(conn, sid, line, marker)
                    continue
                checklist_rows = [{
                    "deadline_type": item["deadline_type"],
                    "deadline_date": d["date"], "deadline_time": d["time"],
                    "deadline_timezone": d["timezone"],
                    "deadline_date_confidence": item["confidence"],
                    "cycle_label": item["section"],
                    "description": f"{item['label']} — {item['description']} [{item['date_part']}]",
                    "source_url": _s(sch.get("scholarship_url")),
                } for d in item["dates"]]
                self._add_deadlines_for_source(conn, sid, checklist_rows, program_cache)

    def _import_glorno_funding(self, conn) -> None:
        path = self._source("Glorno_Funding_CS_CE_*.csv")
        if path is None:
            return
        self.report["source_files_processed"] += 1
        rows = _read_csv(path)
        self.report["records_discovered"]["glorno_funding"] = len(rows)
        source_file = f"research/scholarships-2027/{path.name}"
        program_cache: dict[str, str] = {}
        for r in rows:
            gid = _s(r.get("ID"))
            if not gid:
                self.report["rejected"].append({"row": r, "reason": "missing ID"})
                continue
            verification_raw = _s(r.get("Verification"))
            verification = "source_checked" if verification_raw.lower().startswith("official checked") else "unverified"
            name = _s(r.get("Opportunity"))
            funding_text = _s(r.get("Funding"))
            level = _funding_level_from_glorno(funding_text)
            deadline_raw = _s(r.get("Deadline"))
            raw_status = _s(r.get("Status"))
            status = _norm_status_glorno(raw_status)
            url = sdb.normalize_url(r.get("Official_URL"))
            notes = _s(r.get("Notes"))
            if raw_status and raw_status.lower() not in ("open now", "open"):
                notes = (notes + f"\nStatus detail: {raw_status}").strip()
            if deadline_raw:
                notes = (notes + f"\nDeadline detail: {deadline_raw}").strip()
            university = name.split("—")[0].strip() if "—" in name else ""
            rec = {
                "id": gid, "created_at": self.now, "updated_at": self.now,
                "imported_at": self.now, "import_run_id": self.run_id,
                "manually_edited": 0, "archived": 0,
                "name": name, "university": university, "country": _s(r.get("Country")),
                "faculty": "", "programme": "", "degree_level": "master",
                "administrator": university, "description": funding_text,
                "official_url": url, "programme_url": "", "application_portal": "",
                "scholarship_url": url,
                "funding_category": _funding_category(name, level),
                "funding_level": level, "funding_summary": funding_text,
                "eligibility_status": _eligibility_from_glorno(_s(r.get("Iran_Eligibility"))),
                "eligibility_notes": _s(r.get("Iran_Eligibility")),
                "verification_status": verification, "application_status": status,
                "application_cycle": raw_status, "opens_date": "",
                "next_cycle": raw_status if status in ("closed", "upcoming") else "",
                "programme_start": "", "research_fit": _s(r.get("CS_CE_Fit")),
                "gpa_requirement": "", "english_requirement": "", "other_requirements": "",
                "application_fee": "", "costs_candidate_pays": "",
                "notes": notes, "blockers": "", "supervisor_steps": "",
                "supervisor_research_areas": "", "readiness": "", "transcript_status": "",
                "source_file": source_file, "source_id": gid, "source_url": url,
                "source_evidence": f"Glorno lead source; verification: {verification_raw}",
                "access_date": self.today,
                "last_verified_date": self.today if verification == "source_checked" else "",
                "priority_rank": "", "evidence_confidence": verification_raw,
            }
            if self._upsert_scholarship(conn, rec) is None:
                continue
            is_manual = bool((conn.execute("SELECT manually_edited FROM scholarships WHERE id=?", (gid,)).fetchone() or [0])[0])
            self._add_funding_if_missing(conn, gid, {
                "component_type": "other", "description": funding_text,
                "amount_text": funding_text, "amount_value": None,
                "currency": "", "frequency": "unknown",
                "conditions": "Source summary; verify components on the official page.",
                "guaranteed": 0, "source_field": "glorno_funding_summary"}, manual_edit=is_manual)
            deadline_rows = _deadline_rows_from_text(
                deadline_raw, default_type="Scholarship application",
                confidence="confirmed" if verification == "source_checked" else "unconfirmed",
                source_url=url, description=f"{gid} deadline: {deadline_raw}",
                cycle_label=raw_status)
            if deadline_rows:
                self._add_deadlines_for_source(conn, gid, deadline_rows, program_cache)

    def _import_internships(self, conn) -> None:
        path = self._source("Glorno_Internships_CS_Tech_*.csv")
        if path is None:
            return
        self.report["source_files_processed"] += 1
        rows = _read_csv(path)
        self.report["records_discovered"]["glorno_internships"] = len(rows)
        source_file = f"research/scholarships-2027/{path.name}"
        for r in rows:
            iid = _s(r.get("ID"))
            if not iid:
                self.report["rejected"].append({"row": r, "reason": "missing ID"})
                continue
            verification_raw = _s(r.get("Verification"))
            verification = "source_checked" if verification_raw.lower().startswith("official checked") else "unverified"
            pay_text = _s(r.get("Pay_or_Funding"))
            low_pay = pay_text.lower()
            if low_pay.startswith("unpaid"):
                paid = "unpaid"
            elif any(k in low_pay for k in ("stipend", "wage", "funded", "award", "allowance", "salary", "/month", "per ")):
                paid = "paid"
            elif low_pay:
                paid = "unknown"
            else:
                paid = "unknown"
            cur = ""
            amount = None
            cm = re.search(r"\b(USD|EUR|GBP|JPY|SGD|THB|HKD|RMB|CNY|AUD|CAD|CHF)\b|NT\$|HK\$", pay_text)
            if cm:
                cur = cm.group(0).upper().replace("NT$", "TWD").replace("HK$", "HKD")
            am = re.search(r"(?:USD|EUR|GBP|JPY|SGD|THB|HKD|RMB|CNY|AUD|CAD|CHF|NT\$|HK\$)\s*([\d][\d,]*(?:\.\d+)?)", pay_text)
            if am:
                try:
                    amount = float(am.group(1).replace(",", ""))
                except ValueError:
                    amount = None
            freq = "unknown"
            if "/month" in low_pay or "per month" in low_pay or "monthly" in low_pay:
                freq = "monthly"
            elif "per working day" in low_pay or "per day" in low_pay:
                freq = "daily"
            elif "/year" in low_pay or "annual" in low_pay:
                freq = "annual"
            deadline_raw = _s(r.get("Deadline"))
            deadline_for_dates = _HISTORY_PAREN_RE.sub(lambda m: " " * len(m.group(0)), deadline_raw)
            dates = _extract_dates(deadline_for_dates)
            d0 = dates[0] if dates else {"date": "", "time": "", "timezone": ""}
            extra_deadline_notes: list[str] = []
            for item in dates[1:]:
                starts = [deadline_raw.rfind(ch, 0, item["start"]) for ch in (";", "\n")]
                seg_start = max(starts) + 1
                ends = [e for e in (deadline_raw.find(ch, item["end"]) for ch in (";", "\n")) if e != -1]
                seg_end = min(ends) if ends else len(deadline_raw)
                segment = deadline_raw[seg_start:seg_end].strip(" ;,.")
                line = f"Additional deadline: {segment or item['date']}"
                if line not in extra_deadline_notes:
                    extra_deadline_notes.append(line)
            raw_status = _s(r.get("Status"))
            low_status = raw_status.lower()
            if low_status.startswith("open"):
                status = "rolling" if "rolling" in deadline_raw.lower() else "open"
            elif low_status.startswith("upcoming"):
                status = "upcoming"
            elif "passed" in low_status:
                status = "passed"
            else:
                status = "closed"
            location = _s(r.get("Location"))
            country = re.sub(r"\s*\(.*?\)\s*", "", location).strip() or location
            mode_raw = _s(r.get("Mode")).lower()
            mode = "remote" if "remote" in mode_raw and "no remote" not in mode_raw else (
                "hybrid" if "hybrid" in mode_raw else "on-site")
            travel = _s(r.get("Travel_Support"))
            accommodation = travel if any(k in travel.lower() for k in ("accommodation", "housing", "lodging", "bedroom")) else ""
            visa = travel if "visa" in travel.lower() else ""
            elig = _s(r.get("Eligibility"))
            enroll = ""
            for sentence in re.split(r"(?<=[.;])\s+", elig + " " + _s(r.get("Notes"))):
                if "enroll" in sentence.lower():
                    enroll = sentence.strip()
                    break
            duration = ""
            dm = re.search(r"\b\d+\s*(?:-|–|to)\s*\d+\s*(?:months?|weeks?)\b|\b\d+\s*months?\b", _s(r.get("Notes")), re.I)
            if dm:
                duration = dm.group(0)
            notes = _s(r.get("Notes"))
            if raw_status and status in ("closed", "passed") and raw_status.lower() not in ("closed",):
                notes = (notes + f"\nStatus detail: {raw_status}").strip()
            if deadline_raw:
                notes = (notes + f"\nDeadline detail: {deadline_raw}").strip()
            if extra_deadline_notes:
                notes = (notes + "\n" + "\n".join(extra_deadline_notes)).strip()
            rec = {
                "id": iid, "created_at": self.now, "updated_at": self.now,
                "imported_at": self.now, "import_run_id": self.run_id,
                "manually_edited": 0, "archived": 0,
                "organization": _s(r.get("Organization")), "position": _s(r.get("Internship")),
                "field": "", "location": location, "country": country, "mode": mode,
                "paid": paid, "pay_text": pay_text, "currency": cur,
                "amount_value": amount, "frequency": freq,
                "travel_support": travel, "accommodation": accommodation,
                "visa_support": visa, "eligibility": elig,
                "enrollment_requirements": enroll, "start_date": "", "end_date": "",
                "duration": duration, "deadline_text": deadline_raw,
                "deadline_date": d0["date"], "deadline_time": d0["time"],
                "deadline_timezone": d0["timezone"],
                "official_url": sdb.normalize_url(r.get("Official_URL")),
                "status": status, "verification_status": verification,
                "notes": notes, "source_file": source_file, "source_id": iid,
                "source_url": sdb.normalize_url(r.get("Official_URL")),
                "access_date": self.today,
            }
            self._upsert_internship(conn, rec)

    def _import_links(self, conn) -> None:
        # 1) Programme_Supervisor_Links.csv (institution matches)
        path = self._source("professor-outreach/exports/Programme_Supervisor_Links.csv")
        if path is not None:
            self.report["source_files_processed"] += 1
            rows = _read_csv(path)
            self.report["records_discovered"]["supervisor_links_csv"] = len(rows)
            for r in rows:
                sid, pid = _s(r.get("scholarship_id")), _s(r.get("professor_id"))
                if not sid or not pid:
                    continue
                sch_row = conn.execute(
                    "SELECT manually_edited FROM scholarships WHERE id = ?", (sid,)).fetchone()
                if not sch_row:
                    self.report["review"].append({"id": sid, "issue": f"CSV link {r.get('link_id')} references unknown scholarship"})
                    continue
                if not conn.execute("SELECT 1 FROM professors WHERE id = ?", (pid,)).fetchone():
                    self.report["review"].append({"id": sid, "issue": f"CSV link references unknown professor {pid}"})
                    continue
                fit = _s(r.get("link_basis"))
                check = _s(r.get("department_or_route_check"))
                if check:
                    fit = f"{fit} Route check: {check}" if fit else f"Route check: {check}"
                ev = _s(r.get("evidence_refs"))
                areas = ""
                ev_rows = conn.execute(
                    "SELECT claim FROM evidence WHERE professor_id = ? AND field_name = 'research_fit' LIMIT 2",
                    (pid,)).fetchall()
                if ev_rows:
                    areas = "; ".join(_s(x[0]) for x in ev_rows if x[0])
                self._add_link_if_missing(
                    conn, sid, pid, fit_explanation=fit, research_areas=areas,
                    evidence=ev or f"Programme_Supervisor_Links.csv ({r.get('link_id', '')})",
                    match_confidence="institution_match",
                    source="Programme_Supervisor_Links.csv",
                    manual_edit=bool(sch_row["manually_edited"]))

        # 2) Scored professor matches in application plans
        plans_dir = self.source_dir / "application-plans"
        if plans_dir.is_dir():
            profs = [dict(r) for r in conn.execute("SELECT id, professor FROM professors").fetchall()]
            by_norm: dict[str, str] = {}
            for p in profs:
                by_norm.setdefault(_norm_name(p["professor"]), p["id"])
            for pfile in sorted(plans_dir.glob("V*.md")):
                plan = _parse_plan(pfile)
                sid = plan["id"]
                sch_row = conn.execute(
                    "SELECT manually_edited FROM scholarships WHERE id = ?", (sid,)).fetchone()
                if not sch_row:
                    continue
                manual_edit = bool(sch_row["manually_edited"])
                for match in plan.get("professor_matches", []):
                    pid = by_norm.get(_norm_name(match["name"]))
                    if not pid:
                        self.report["review"].append({
                            "id": sid, "issue": f"plan professor match {match['name']!r} not found in professors table"})
                        continue
                    explanation = (f"Application plan score {match['score']}/10, {match['recommendation']}. "
                                   f"{match['fit_explanation']}")
                    self._add_link_if_missing(
                        conn, sid, pid, fit_explanation=explanation,
                        research_areas=match.get("research_areas", ""),
                        evidence=f"Application plan {pfile.name}", match_confidence="scored_plan",
                        source=pfile.name, manual_edit=manual_edit)

    def _finalize(self, conn) -> None:
        finished = _now()
        self.report["finished_at"] = finished
        counts = {
            "scholarships": conn.execute("SELECT COUNT(*) FROM scholarships").fetchone()[0],
            "funding_components": conn.execute("SELECT COUNT(*) FROM scholarship_funding").fetchone()[0],
            "deadlines": conn.execute("SELECT COUNT(*) FROM program_deadlines WHERE scholarship_id IS NOT NULL").fetchone()[0],
            "documents": conn.execute("SELECT COUNT(*) FROM scholarship_documents").fetchone()[0],
            "professor_links": conn.execute("SELECT COUNT(*) FROM scholarship_professors").fetchone()[0],
            "internships": conn.execute("SELECT COUNT(*) FROM internships").fetchone()[0],
        }
        self.report["database_totals"] = counts
        self.report["total_duplicates_prevented"] = self.report["duplicates_prevented"]
        report_text = render_report_markdown(self.report)
        self.report["report_markdown"] = report_text
        conn.execute(
            "UPDATE funding_imports SET finished_at = ?, stats_json = ?, report_text = ? WHERE id = ?",
            (finished, json.dumps({k: v for k, v in self.report.items() if k != "report_markdown"}, ensure_ascii=False),
             report_text, self.run_id))
        self._report_text = report_text

    def _write_report_files(self) -> None:
        if self.report_dir is None:
            return
        report_text = getattr(self, "_report_text", "")
        self.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (self.report_dir / f"import_report_{stamp}.json").write_text(
            json.dumps({k: v for k, v in self.report.items() if k != "report_markdown"},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        (self.report_dir / f"import_report_{stamp}.md").write_text(report_text, encoding="utf-8")
        (self.report_dir / "latest_import_report.md").write_text(report_text, encoding="utf-8")
        (self.report_dir / "latest_import_report.json").write_text(
            json.dumps({k: v for k, v in self.report.items() if k != "report_markdown"},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        self.report["report_files"] = [str(self.report_dir / f"import_report_{stamp}.md")]


def _first_date(text: str) -> str:
    dates = _extract_dates(text)
    return dates[0]["date"] if dates else ""


def _next_cycle_text(r: dict[str, str]) -> str:
    status = _s(r.get("status")).upper()
    deadline = _s(r.get("deadline"))
    parts = []
    if any(k in status for k in ("FUTURE", "UPCOMING")):
        m = re.search(r"(next[^.;]*|Expected[^.;]*|expected[^.;]*)", deadline, re.I)
        if m:
            parts.append(m.group(1).strip())
    return " | ".join(parts)


def render_report_markdown(report: dict[str, Any]) -> str:
    r = report
    lines = [
        "# Scholarship / funding import report",
        "",
        f"- Started: {r.get('started_at')}",
        f"- Finished: {r.get('finished_at', '')}",
        f"- Source directory: `{r.get('source_dir')}`",
        f"- Database: `{r.get('database')}`",
        f"- Source files processed: {r.get('source_files_processed')}",
        "",
        "## Records discovered",
    ]
    for k, v in (r.get("records_discovered") or {}).items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## Import results"]
    for group in ("scholarships", "internships", "funding_components", "deadlines", "documents", "professor_links"):
        data = r.get(group) or {}
        summary = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in data.items())
        lines.append(f"- {group.replace('_', ' ')}: {summary}")
    lines.append(f"- Duplicates prevented (total): {r.get('duplicates_prevented', 0)}")
    lines.append(f"- Records requiring manual review: {len(r.get('review') or [])}")
    lines.append(f"- Conflicts identified: {len(r.get('conflicts') or [])}")
    lines.append(f"- Records rejected: {len(r.get('rejected') or [])}")
    totals = r.get("database_totals") or {}
    lines += ["", "## Database totals after import"]
    for k, v in totals.items():
        lines.append(f"- {k}: {v}")
    lines += ["", "## Conflicts"]
    if r.get("conflicts"):
        for c in r["conflicts"]:
            lines.append(f"- {c.get('id')} / {c.get('field')}: {c.get('source_a')}={c.get('value_a')!r} vs {c.get('source_b')}={c.get('value_b')!r} — {c.get('resolution')}")
    else:
        lines.append("- None.")
    lines += ["", "## Manual review"]
    if r.get("review"):
        for item in r["review"]:
            lines.append(f"- {item.get('id', '')}: {item.get('issue')}")
    else:
        lines.append("- None.")
    lines += ["", "## Rejected"]
    if r.get("rejected"):
        for item in r["rejected"]:
            lines.append(f"- {item.get('file') or item.get('id') or 'row'}: {item.get('reason')}")
    else:
        lines.append("- None.")
    lines += ["", "Source research files were not modified. SQLite is now the authoritative store.", ""]
    return "\n".join(lines)



def run_import(db_path: str | Path, source_dir: str | Path | None = None,
               report_dir: str | Path | None = None) -> dict[str, Any]:
    src = find_source_dir(source_dir)
    if report_dir is None:
        ws = Path(os.environ.get("ACADEMIQ_WORKSPACE", "")) if os.environ.get("ACADEMIQ_WORKSPACE") else None
        if ws:
            report_dir = ws / "exports" / "scholarships" / "imports"
        else:
            report_dir = Path(db_path).resolve().parent.parent / "exports" / "scholarships" / "imports"
    importer = Importer(db_path, src, Path(report_dir))
    return importer.run()
