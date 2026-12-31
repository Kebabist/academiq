"""
Academiq web UI.

Server-rendered Jinja2 + HTMX + Alpine.js + Tailwind. All data access goes
through dashboard.db; no ORM.
"""
from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import secrets
import threading
import tomllib
from datetime import date, datetime, timezone
from functools import partial
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db
from . import scholarships_db as sdb
from .. import paths, scholarships_export
from ..discovery import service as dservice, store as dstore
from .db import (
    APPLICATION_EVENT_TYPES,
    APPLICATION_STATUS_COLORS,
    APPLICATION_STATUS_LABELS,
    APPLICATION_STATUS_TAXONOMY,
    COLUMN_LABELS,
    STATUS_TAXONOMY,
)

_UTC = ZoneInfo("UTC")
_PROFILE_TZ_LOCK = threading.Lock()
_PROFILE_TZ_CACHE: tuple[str | None, int | None, int | None, str, ZoneInfo] = (
    None,
    None,
    None,
    "UTC",
    _UTC,
)

app = FastAPI(title="Academiq")


_LOCAL_CLIENTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
# Alpine.js v3 evaluates template expressions via new Function (needs 'unsafe-eval').
# Templates also include small inline scripts/styles and a data: SVG favicon.
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _normalize_client_host(host: str) -> str:
    raw = (host or "").strip()
    if raw == "testclient":
        return raw
    try:
        ip = ipaddress.ip_address(raw.strip("[]"))
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ip)
    except ValueError:
        return raw.lower()


def _parse_host_hostname(host_header: str | None) -> str | None:
    if not host_header:
        return None
    val = host_header.strip()
    if not val or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "@/?#\\" for ch in val):
        return None
    if val.startswith("["):
        end = val.find("]")
        if end < 0:
            return None
        hostname = val[1:end]
        rest = val[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isascii() and rest[1:].isdigit() and 1 <= int(rest[1:]) <= 65535):
            return None
        try:
            ip = ipaddress.ip_address(hostname)
            return str(ip.ipv4_mapped) if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else str(ip)
        except ValueError:
            return None
    if val.count(":") > 1:
        return None
    if ":" in val:
        hostname, port = val.rsplit(":", 1)
        if not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
            return None
    else:
        hostname = val
    hostname = hostname.lower().rstrip(".")
    return hostname or None


def _origin_tuple(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, parsed.hostname.lower().rstrip("."), port
    except ValueError:
        return None


def _apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", _CSP_HEADER)
    return response


@app.middleware("http")
async def local_only_and_security_guard(request: Request, call_next):
    """Enforce loopback client + trusted Host + same-origin CSRF checks and security headers."""
    raw_client = request.client.host if request.client else ""
    client_host = _normalize_client_host(raw_client)
    if client_host not in _LOCAL_CLIENTS:
        return _apply_security_headers(JSONResponse({"detail": "Localhost only"}, status_code=403))

    hostname = _parse_host_hostname(request.headers.get("host"))
    allowed_hosts = _LOOPBACK_HOSTS | ({"testserver"} if raw_client == "testclient" else set())
    if hostname is None or hostname not in allowed_hosts:
        return _apply_security_headers(JSONResponse({"detail": "Untrusted Host header"}, status_code=403))

    if request.method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        expected = _origin_tuple(str(request.url))
        origin = request.headers.get("origin")
        referer = request.headers.get("referer")
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        has_fetch_site = "sec-fetch-site" in request.headers
        blocked = False
        if expected is None:
            blocked = True
        else:
            if has_fetch_site and fetch_site != "same-origin":
                blocked = True
            if origin is not None and (origin.strip().lower() == "null" or _origin_tuple(origin) != expected):
                blocked = True
            if referer is not None and _origin_tuple(referer) != expected:
                blocked = True
            if not has_fetch_site and origin is None and referer is None:
                # Fail closed when Sec-Fetch-Site, Origin, and Referer are all absent.
                blocked = True
        if blocked:
            return _apply_security_headers(JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403))

    response = await call_next(request)
    return _apply_security_headers(response)


_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))

app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
          name="static")


def _resolve_display_tz() -> tuple[str, ZoneInfo]:
    """Return (timezone_name, ZoneInfo) from the active profile, falling back to UTC."""
    global _PROFILE_TZ_CACHE
    try:
        path = paths.find_profile()
    except (FileNotFoundError, OSError):
        return "UTC", _UTC
    if path is None:
        return "UTC", _UTC
    key_path = str(path)
    try:
        st = path.stat()
    except OSError:
        return "UTC", _UTC
    mtime, size = st.st_mtime_ns, st.st_size
    with _PROFILE_TZ_LOCK:
        cache = _PROFILE_TZ_CACHE
    if cache[0] == key_path and cache[1] == mtime and cache[2] == size:
        return cache[3], cache[4]
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        tz_val = raw.get("timezone", "UTC")
        raw_name = tz_val.strip() if isinstance(tz_val, str) else "UTC"
        if not raw_name:
            raw_name = "UTC"
        tz = ZoneInfo(raw_name)
        name = raw_name
    except Exception:
        name, tz = "UTC", _UTC
    with _PROFILE_TZ_LOCK:
        _PROFILE_TZ_CACHE = (key_path, mtime, size, name, tz)
    return name, tz


def _display_tz_label() -> str:
    """Human-readable label for the active display timezone, e.g. 'UTC (+00:00)'."""
    name, tz = _resolve_display_tz()
    offset = datetime.now(tz).strftime("%z")
    fmt_off = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else "+00:00"
    return f"{name} ({fmt_off})"


def _format_local_ts(value):
    """Convert a UTC datetime string to the profile's display timezone (UTC default)."""
    if not value:
        return ""
    try:
        s = str(value).strip()
        if "T" in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        else:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        _, tz = _resolve_display_tz()
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(value)[:16].replace("T", " ")


def _days_until(value):
    """Days from today until a YYYY-MM-DD string. Negative = past."""
    if not value:
        return None
    try:
        target = datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
        return (target - date.today()).days
    except (ValueError, TypeError):
        return None


# --- Professor outreach status colors (semantic tokens immune to Tailwind purge)
STATUS_COLORS: dict[str, str] = {
    "not_contacted": "pd-badge-neutral",
    "new": "pd-badge-neutral",
    "contacted": "pd-badge-info",
    "no_response": "pd-badge-warn",
    "replied_template": "pd-badge-info",
    "replied_interested": "pd-badge-ok",
    "replied_no_funding": "pd-badge-warn",
    "replied_rejected": "pd-badge-danger",
    "conditional_accept": "pd-badge-ok",
    "needs_follow_up": "pd-badge-warn",
    "withdrawn": "pd-badge-neutral",
}

STATUS_LABELS: dict[str, str] = {
    "not_contacted": "Not Contacted",
    "new": "Not Contacted",
    "contacted": "Contacted",
    "no_response": "No Response",
    "replied_template": "Replied (Template)",
    "replied_interested": "Replied (Interested)",
    "replied_no_funding": "Replied (No Funding)",
    "replied_rejected": "Replied (Rejected)",
    "conditional_accept": "Conditional Accept",
    "needs_follow_up": "Needs Follow-up",
    "withdrawn": "Withdrawn",
}

REC_COLORS: dict[str, str] = {
    "MUST APPLY": "pd-badge-ok",
    "GOOD FIT": "pd-badge-info",
    "MEDIUM FIT": "pd-badge-warn",
    "BACKUP / LOW FIT": "pd-badge-neutral",
    "DO NOT APPLY": "pd-badge-danger",
}

_TRACK_DISPLAY: dict[str, str] = {
    "phd": "PhD",
    "masters": "MSc",
    "master": "MSc",
    "msc": "MSc",
    "both": "MSc + PhD",
    "postdoc": "Postdoc",
    "undergrad": "BSc",
    "bachelor": "BSc",
}


def _track_label(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw:
        return "-"
    return _TRACK_DISPLAY.get(raw.lower(), raw.replace("_", " ").capitalize())


def _safe_discovery_stats() -> dict[str, int]:
    try:
        conn = _discovery_conn()
        try:
            st = dstore.candidate_stats(conn)
            return {
                "total": int(st.get("total", 0)),
                "pending": int(st.get("pending", 0)),
                "needs_review": int(st.get("needs_review", 0)),
            }
        finally:
            conn.close()
    except Exception:
        return {"total": 0, "pending": 0, "needs_review": 0}


def _safe_scholarship_stats() -> dict[str, int]:
    try:
        st = sdb.stats()
        return {
            "total": int(st.get("total", 0)),
            "open": int(st.get("open", 0)),
            "internships": int(st.get("internships", 0)),
            "internships_open": int(st.get("internships_open", 0)),
        }
    except Exception:
        return {"total": 0, "open": 0, "internships": 0, "internships_open": 0}


def _get_nav_counts() -> dict[str, int]:
    disc = _safe_discovery_stats()
    try:
        follow_ups = len(db.get_follow_up_professors(21, False))
    except Exception:
        follow_ups = 0
    try:
        confirmations = len(db.get_pending_confirmations())
    except Exception:
        confirmations = 0
    return {
        "review_queue": disc["pending"] + disc["needs_review"],
        "follow_ups": follow_ups,
        "confirmations": confirmations,
    }


STAGE_LABELS: dict[str, str] = {
    "triaged": "Awaiting Review",
    "triaged_drop": "Triaged / Dropped",
    "hard_excluded": "Hard Excluded",
    "deep_reviewed": "Deep Reviewed",
}

templates.env.filters["local_ts"] = _format_local_ts
templates.env.filters["track_label"] = _track_label
templates.env.globals["display_tz_label"] = _display_tz_label
templates.env.globals["get_nav_counts"] = _get_nav_counts
templates.env.filters["days_until"] = _days_until
from ..discovery.normalize import safe_href as _safe_href, safe_mailto as _safe_mailto
templates.env.filters["safe_href"] = _safe_href
templates.env.filters["safe_mailto"] = _safe_mailto
def _path_seg(value: object) -> str:
    """Percent-encode one URL path segment or query value with safe=''."""
    return quote("" if value is None else str(value), safe="")


def _dom_id(value: object) -> str:
    """Return a stable HTML5-safe hex token; prepend a letter prefix (e.g. 'pos-row-') for CSS #id selectors."""
    raw = "" if value is None else str(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


templates.env.filters["path_seg"] = _path_seg
templates.env.filters["dom_id"] = _dom_id
templates.env.globals["today"] = date.today().isoformat()
templates.env.globals["STATUS_TAXONOMY"] = STATUS_TAXONOMY
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
templates.env.globals["STATUS_COLORS"] = STATUS_COLORS
templates.env.globals["REC_COLORS"] = REC_COLORS
templates.env.globals["STAGE_LABELS"] = STAGE_LABELS
templates.env.globals["APP_OPEN_TYPES"] = db.APPLICATION_OPEN_TYPES
templates.env.globals["get_hidden_countries"] = db.get_hidden_countries
templates.env.globals["get_show_hidden"] = db.get_show_hidden
templates.env.globals["APPLICATION_STATUS_TAXONOMY"] = APPLICATION_STATUS_TAXONOMY
templates.env.globals["APPLICATION_STATUS_LABELS"] = APPLICATION_STATUS_LABELS
templates.env.globals["APPLICATION_STATUS_COLORS"] = APPLICATION_STATUS_COLORS
templates.env.globals["COLUMN_LABELS"] = COLUMN_LABELS
templates.env.globals["APPLICATION_EVENT_TYPES"] = APPLICATION_EVENT_TYPES
templates.env.globals["get_favorite_universities"] = db.get_favorite_universities
templates.env.globals["is_favorite_university"] = db.is_favorite_university
templates.env.globals["get_university_tiers"] = db.get_university_tiers
templates.env.globals["TIER_STYLES"] = db.TIER_STYLES

# --- scholarship / funding vocabularies for templates ---
templates.env.globals.update({
    "VERIFICATION_LABELS": sdb.VERIFICATION_LABELS,
    "VERIFICATION_COLORS": sdb.VERIFICATION_COLORS,
    "SCH_STATUS_LABELS": sdb.APPLICATION_STATUS_LABELS,
    "SCH_STATUS_COLORS": sdb.APPLICATION_STATUS_COLORS,
    "FUNDING_LEVEL_LABELS": sdb.FUNDING_LEVEL_LABELS,
    "FUNDING_LEVEL_COLORS": sdb.FUNDING_LEVEL_COLORS,
    "FUNDING_CATEGORY_LABELS": sdb.FUNDING_CATEGORY_LABELS,
    "ELIGIBILITY_LABELS": sdb.ELIGIBILITY_LABELS,
    "ELIGIBILITY_COLORS": sdb.ELIGIBILITY_COLORS,
    "SUPERVISION_LABELS": sdb.SUPERVISION_LABELS,
    "SUPERVISION_COLORS": sdb.SUPERVISION_COLORS,
    "DOC_SUBMISSION_LABELS": sdb.DOCUMENT_SUBMISSION_LABELS,
    "INTERNSHIP_STATUS_LABELS": sdb.INTERNSHIP_STATUS_LABELS,
    "SCH_VERIFICATION_STATUSES": sdb.VERIFICATION_STATUSES,
    "SCH_APPLICATION_STATUSES": sdb.APPLICATION_STATUSES,
    "SCH_FUNDING_LEVELS": sdb.FUNDING_LEVELS,
    "SCH_FUNDING_CATEGORIES": sdb.FUNDING_CATEGORIES,
    "SCH_ELIGIBILITY_STATUSES": sdb.ELIGIBILITY_STATUSES,
    "SCH_DEGREE_LEVELS": sdb.DEGREE_LEVELS,
    "SCH_DEADLINE_TYPES": sdb.DEADLINE_TYPES,
    "SCH_DEADLINE_CONFIDENCES": sdb.DEADLINE_CONFIDENCES,
    "SCH_FUNDING_COMPONENT_TYPES": sdb.FUNDING_COMPONENT_TYPES,
    "SCH_FREQUENCIES": sdb.FREQUENCIES,
    "SCH_DOC_SUBMISSION_STATUSES": sdb.DOCUMENT_SUBMISSION_STATUSES,
    "SCH_SUPERVISION_STATUSES": sdb.SUPERVISION_STATUSES,
    "INTERNSHIP_MODES": sdb.INTERNSHIP_MODES,
    "INTERNSHIP_PAID": sdb.INTERNSHIP_PAID,
    "INTERNSHIP_STATUSES": sdb.INTERNSHIP_STATUSES,
    "SCH_TODAY": date.today().isoformat(),
})

# Map-page globals: SVG <title> lookup for hide-any-country support.
# NE title spellings differ from stored DB location_country values, so the client
# resolves a typed country name through these aliases before matching <title>s.
MAP_TITLE_ALIASES: dict[str, list[str]] = {
    "United States": ["United States of America", "Puerto Rico"],
    "United Kingdom": ["United Kingdom"],
    "Czech Republic": ["Czechia"],
    "South Korea": ["South Korea"],
    "North Korea": ["North Korea"],
    "Congo": ["Congo", "Dem. Rep. Congo"],
    "Macedonia": ["Macedonia"],
    "Hong Kong": ["Hong Kong"],
    "Macao": ["Macao"],
    "Singapore": ["Singapore"],
    "Iran": ["Iran"],
    "Taiwan": ["Taiwan"],
    "Palestine": ["Palestine"],
    "Western Sahara": ["W. Sahara"],
    "Ivory Coast": ["Côte d'Ivoire"],
    "Swaziland": ["eSwatini"],
    "South Sudan": ["S. Sudan"],
    "Democratic Republic of the Congo": ["Dem. Rep. Congo"],
    "Republic of the Congo": ["Congo"],
    "United Arab Emirates": ["United Arab Emirates"],
    "Central African Republic": ["Central African Rep."],
    "Equatorial Guinea": ["Eq. Guinea"],
    "Dominican Republic": ["Dominican Rep."],
    "Falkland Islands": ["Falkland Is."],
    "French Southern and Antarctic Lands": ["Fr. S. Antarctic Lands"],
    "Bosnia and Herzegovina": ["Bosnia and Herz."],
    "Solomon Islands": ["Solomon Is."],
    "East Timor": ["Timor-Leste"],
    "Laos": ["Laos"],
    "Vietnam": ["Vietnam"],
    "Burma": ["Myanmar"],
}

# Every title present in the vendored SVG (for the datalist suggestions).
from pathlib import Path as _Path
_svg_src = (_Path(__file__).resolve().parent / "templates" / "_world_map.html").read_text(encoding="utf-8")
ALL_MAP_TITLES: list[str] = sorted(set(re.findall(r"<title>([^<]+)</title>", _svg_src)))

templates.env.globals["all_titles"] = ALL_MAP_TITLES
templates.env.globals["title_aliases"] = MAP_TITLE_ALIASES


# --- Health -----------------------------------------------------------------


# --- View-level country hiding ------------------------------------------------


def _include_hidden(request: Request) -> bool:
    return request.query_params.get("show_hidden") == "1"


@app.exception_handler(StarletteHTTPException)
async def _academiq_http_exception_handler(request: Request, exc: StarletteHTTPException):
    accept = (request.headers.get("accept") or "").lower()
    is_htmx = (request.headers.get("hx-request") or "").strip().lower() == "true"
    if (
        exc.status_code == 404
        and not is_htmx
        and request.method == "GET"
        and "text/html" in accept
    ):
        return templates.TemplateResponse(
            request,
            "error.html",
            {"status_code": 404, "detail": exc.detail or "Page not found"},
            status_code=404,
        )
    return await http_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _academiq_server_error_handler(request: Request, exc: Exception):
    accept = (request.headers.get("accept") or "").lower()
    is_htmx = (request.headers.get("hx-request") or "").strip().lower() == "true"
    method = request.method.upper()
    if not is_htmx and "text/html" in accept and method in ("GET", "POST", "HEAD"):
        if method == "HEAD":
            resp = Response(status_code=500, media_type="text/html; charset=utf-8")
        else:
            try:
                resp = templates.TemplateResponse(
                    request,
                    "error.html",
                    {"status_code": 500, "detail": "Internal Server Error"},
                    status_code=500,
                )
            except Exception:
                resp = HTMLResponse(
                    "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>500 - Academiq</title></head>"
                    "<body><h1>500 Internal Server Error</h1><p>An unexpected error occurred.</p>"
                    "<p><a href='/'>Back to Overview</a></p></body></html>",
                    status_code=500,
                )
    else:
        resp = JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    return _apply_security_headers(resp)


@app.post("/settings/hidden-countries")
async def set_hidden_countries(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    if "countries" in payload:
        countries = payload["countries"]
        if not isinstance(countries, list):
            raise HTTPException(status_code=400, detail="countries must be a list")
        db.set_hidden_countries([str(c) for c in countries])
    if "show_hidden" in payload:
        if not isinstance(payload["show_hidden"], bool):
            raise HTTPException(status_code=400, detail="show_hidden must be a boolean")
        db.set_show_hidden(payload["show_hidden"])
    return {"ok": True, "hidden": db.get_hidden_countries(),
            "show_hidden": db.get_show_hidden()}


@app.get("/health")
def health():
    try:
        n = db.retry_once_on_lock(db.count_professors)
        return {"status": "ok", "professors": n}
    except Exception:
        return JSONResponse({"status": "error", "detail": "Database unavailable"}, status_code=503)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    ih = _include_hidden(request)
    stats = db.retry_once_on_lock(db.get_pipeline_stats, ih)
    confirmations = db.retry_once_on_lock(db.get_pending_confirmations)
    followups = db.retry_once_on_lock(db.get_follow_up_professors, 21, ih)
    deadlines_rows = db.retry_once_on_lock(db.get_upcoming_application_deadlines, 5, ih)
    open_apps = db.retry_once_on_lock(db.get_open_applications, 5, ih)
    positions_rows, _ = db.retry_once_on_lock(db.get_positions, filter_status="new", limit=5,
                                              include_hidden=ih)
    tasks = db.retry_once_on_lock(db.get_agent_tasks, limit=6)
    disc_stats = _safe_discovery_stats()
    sch_stats = _safe_scholarship_stats()

    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "stats": stats,
            "confirmations": confirmations[:5],
            "confirmations_total": len(confirmations),
            "followups": followups[:5],
            "followups_total": len(followups),
            "deadlines": deadlines_rows,
            "open_apps": open_apps,
            "positions_new": positions_rows,
            "tasks": tasks,
            "disc_stats": disc_stats,
            "sch_stats": sch_stats,
        },
    )


# --- Professors table -------------------------------------------------------

PAGE_SIZE = 50


def _table_params(request: Request) -> dict:
    qp = request.query_params
    search = (qp.get("search") or "").strip()
    filters = {k: v for k, v in qp.items() if k in db.FILTERABLE_COLUMNS and v}
    sort = qp.get("sort") or "id"
    direction = "desc" if qp.get("direction") == "desc" else "asc"
    try:
        page = max(1, int(qp.get("page") or 1))
    except ValueError:
        page = 1
    return {"search": search, "filters": filters, "sort": sort,
            "direction": direction, "page": page,
            "show_hidden": "1" if qp.get("show_hidden") == "1" else ""}


def _build_qs(params: dict, **overrides) -> str:
    merged = {**params["filters"], "search": params["search"],
              "sort": params["sort"], "direction": params["direction"],
              "page": params["page"], "show_hidden": params.get("show_hidden", "")}
    for k, v in overrides.items():
        if v in (None, ""):
            merged.pop(k, None)
        else:
            merged[k] = v
    return urlencode({k: v for k, v in merged.items() if v not in ("", None)})


def _table_context(request: Request, params: dict, options=None) -> dict:
    offset = (params["page"] - 1) * PAGE_SIZE
    rows, total = db.retry_once_on_lock(
        db.list_professors,
        sort=params["sort"], direction=params["direction"],
        limit=PAGE_SIZE, offset=offset,
        search=params["search"], filters=params["filters"],
        include_hidden=_include_hidden(request),
    )
    stats = db.retry_once_on_lock(db.get_stats, params["search"], params["filters"],
                                  _include_hidden(request))
    if options is None:
        options = db.retry_once_on_lock(db.get_filter_options)
    pages = max(1, math.ceil(total / PAGE_SIZE))

    return {
        "rows": rows,
        "total": total,
        "pages": pages,
        "stats": stats,
        "options": options,
        "params": params,
        "qs": partial(_build_qs, params),
    }


@app.get("/professors", response_class=HTMLResponse)
def professors_page(request: Request):
    params = _table_params(request)
    options = db.retry_once_on_lock(db.get_filter_options)
    ctx = _table_context(request, params, options)
    return templates.TemplateResponse(request, "professors.html", ctx)


@app.get("/table-rows")
def table_rows(request: Request):
    params = _table_params(request)
    response = templates.TemplateResponse(request, "_table_response.html",
                                          _table_context(request, params))
    # Keep the browser URL on the real Professors page, not the HTMX fragment route.
    canonical = "/professors" + (f"?{request.url.query}" if request.url.query else "")
    header = "HX-Replace-Url" if "search" in request.query_params else "HX-Push-Url"
    response.headers[header] = canonical
    return response


@app.post("/professor/{professor_id}/status")
def professor_status(professor_id: str, request: Request, status: str = Form(...)):
    try:
        updated = db.change_professor_status(professor_id, status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not updated:
        raise HTTPException(status_code=404, detail="Professor not found")
    row = db.get_professor_by_id(professor_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Professor not found")
    return templates.TemplateResponse(request, "_row.html", {"r": row})


@app.post("/bulk-status")
async def bulk_status(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    raw_ids = payload.get("ids")
    status = payload.get("status")
    if not isinstance(raw_ids, list) or not isinstance(status, str):
        raise HTTPException(status_code=400, detail="Expected 'ids' list and 'status' string")
    ids = [str(i) for i in raw_ids]
    try:
        updated = db.bulk_change_status(ids, status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"updated": updated}


# --- Professor detail -------------------------------------------------------


def _professor_detail_ctx(professor_id: str) -> dict | None:
    prof = db.get_professor_by_id(professor_id)
    if not prof:
        return None
    return {
        "p": prof,
        "evidence": db.retry_once_on_lock(db.get_evidence_for_professor, professor_id),
        "history": db.retry_once_on_lock(db.get_status_history, professor_id),
        "papers": db.retry_once_on_lock(db.get_paper_recommendations, professor_id),
        "tasks": db.retry_once_on_lock(db.get_agent_tasks, professor_id=professor_id),
        "uni_ctx": db.retry_once_on_lock(
            db.get_professor_university_context, prof.get("university")),
        "draft": db.retry_once_on_lock(db.get_latest_email_draft, professor_id),
        "scholarship_links": sdb.links_for_professor(professor_id),
    }


@app.get("/professor/{professor_id}", response_class=HTMLResponse)
def professor_detail(request: Request, professor_id: str):
    ctx = _professor_detail_ctx(professor_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="Professor not found")
    p = ctx["p"]
    parts = [x for x in (p.get("location_city"),
                         p.get("location_country")) if x]
    ctx["subtitle"] = " \u00b7 ".join(parts)
    return templates.TemplateResponse(request, "professor_detail.html", ctx)


@app.post("/professor/{professor_id}/notes")
def save_notes(request: Request, professor_id: str, notes: str = Form("")):
    if not db.update_professor_notes(professor_id, notes.strip()):
        raise HTTPException(status_code=404, detail="Professor not found")
    p = db.get_professor_by_id(professor_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Professor not found")
    return templates.TemplateResponse(request, "_notes_card.html", {"p": p})


@app.post("/professor/{professor_id}/status-detail")
def status_detail(request: Request, professor_id: str, status: str = Form(...)):
    try:
        updated = db.change_professor_status(professor_id, status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not updated:
        raise HTTPException(status_code=404, detail="Professor not found")
    p = db.get_professor_by_id(professor_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Professor not found")
    history = db.get_status_history(professor_id)
    return templates.TemplateResponse(request, "_status_card.html",
                                      {"p": p, "history": history})


@app.post("/professor/{professor_id}/task/{task_type}")
def create_task(request: Request, professor_id: str, task_type: str):
    if task_type not in ("fetch_papers", "draft_email"):
        raise HTTPException(status_code=400, detail="Invalid task type")
    try:
        db.create_agent_task(professor_id, task_type)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task type")
    tasks = db.retry_once_on_lock(db.get_agent_tasks, professor_id=professor_id)
    return templates.TemplateResponse(request, "_agent_section.html",
                                      {"tasks": tasks, "p": {"id": professor_id}})


# --- Confirmations (Gmail suggestion queue) ----------------------------------


@app.get("/confirmations", response_class=HTMLResponse)
def confirmations_page(request: Request):
    items = db.retry_once_on_lock(db.get_pending_confirmations)
    return templates.TemplateResponse(request, "confirmations.html", {"items": items})


def _confirmations_fragment(request: Request):
    items = db.retry_once_on_lock(db.get_pending_confirmations)
    return templates.TemplateResponse(request, "_confirmations_list.html", {"items": items})


@app.post("/confirmations/{history_id}/confirm")
def confirm_item(request: Request, history_id: int):
    ok = db.confirm_status_change(history_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Suggestion not found or already resolved")
    return _confirmations_fragment(request)


@app.post("/confirmations/{history_id}/reject")
def reject_item(request: Request, history_id: int):
    ok = db.reject_status_change(history_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Suggestion not found or already resolved")
    return _confirmations_fragment(request)


@app.post("/confirmations/{history_id}/edit")
def edit_item(request: Request, history_id: int, status: str = Form(...), note: str = Form("")):
    try:
        db.update_confirmation_status(history_id, status, note.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid status")
    ok = db.confirm_status_change(history_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Suggestion not found or already resolved")
    return _confirmations_fragment(request)


# --- Follow-ups ---------------------------------------------------------------


@app.get("/follow-ups", response_class=HTMLResponse)
def follow_ups_page(request: Request, days: int = 21):
    all_contacted = db.retry_once_on_lock(db.get_all_contacted_professors,
                                          _include_hidden(request))
    overdue = db.retry_once_on_lock(db.get_follow_up_professors, days, _include_hidden(request))
    due_ids = {p["id"] for p in overdue}
    waiting = [p for p in all_contacted if p["id"] not in due_ids]
    return templates.TemplateResponse(request, "follow_ups.html",
                                      {"overdue": overdue, "waiting": waiting, "days": days})


# --- Universities ------------------------------------------------------------


@app.get("/universities", response_class=HTMLResponse)
def universities_page(request: Request):
    qp = request.query_params
    search = (qp.get("search") or "").strip()
    filters = {k: v for k, v in qp.items() if k in db.FILTERABLE_COLUMNS and v}
    groups = db.retry_once_on_lock(db.get_university_groups, search, filters,
                                   _include_hidden(request))
    options = db.retry_once_on_lock(db.get_filter_options)
    return templates.TemplateResponse(request, "universities.html",
                                      {"groups": groups, "options": options,
                                       "search": search, "filters": filters})


@app.get("/university/{slug}", response_class=HTMLResponse)
def university_detail(request: Request, slug: str):
    detail = db.retry_once_on_lock(db.get_university_detail, slug)
    if detail is None:
        profs = db.retry_once_on_lock(db.get_professors_by_university, slug)
        if not profs:
            raise HTTPException(status_code=404, detail="University not found")
        country = next((p["location_country"] for p in profs if p.get("location_country")), "")
        detail = {
            "university": profs[0]["university"],
            "normalized_name": slug,
            "location_country": country,
            "department_url": None,
            "funding_note": None,
            "programs": [],
            "deadlines": [],
            "professors": profs,
        }
    return templates.TemplateResponse(request, "university_detail.html", {"u": detail,
                                       "is_fav": db.is_favorite_university(detail["university"]) or db.is_favorite_university(detail["normalized_name"]),
                                       "uni_tier": db.get_university_tier(detail["normalized_name"]) or db.get_university_tier(detail["university"])})


@app.post("/university/{slug}/tier")
def university_set_tier(slug: str, tier: str = Form("")):
    """Assign/clear tier. Empty value clears. Redirect back to the uni page."""
    try:
        db.retry_once_on_lock(db.set_university_tier, slug, tier or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return RedirectResponse(f"/university/{_path_seg(slug)}", status_code=303)


@app.post("/university/{slug}/favorite")
def university_toggle_favorite(slug: str):
    db.retry_once_on_lock(db.toggle_favorite_university, slug)
    return RedirectResponse(f"/university/{_path_seg(slug)}", status_code=303)


# --- Tier board (/tiers) --------------------------------------------------------

def _tier_board_ctx(request: Request) -> dict:
    board = db.retry_once_on_lock(db.get_tier_board, _include_hidden(request))
    tiers = {t: board.get(t, []) for t in db.UNIVERSITY_TIERS}
    stats = {
        "tiered": sum(len(v) for v in tiers.values()),
        "applied": sum(u["applied"] for v in tiers.values() for u in v),
    }
    per_tier = {}
    for t, unis in tiers.items():
        per_tier[t] = {
            "universities": len(unis),
            "contacted": sum(u["contacted_count"] for u in unis),
            "applied": sum(u["applied"] for u in unis),
        }
    return {"tiers": tiers, "per_tier": per_tier, **stats}


@app.get("/tiers", response_class=HTMLResponse)
def tiers_page(request: Request):
    return templates.TemplateResponse(request, "tiers.html", _tier_board_ctx(request))


# --- Countries: world map + country detail ------------------------------------


def _country_fill(contacted: int, prof_count: int, hidden: bool = False) -> str:
    """Tint for a country path. Hidden countries get red; visible ones lerp
    surface-2 toward the Academiq sage-teal accent by contacted ratio."""
    if hidden:
        # muted red, flat regardless of count
        return "rgb(127 45 55)"
    if prof_count <= 0:
        return ""
    t = min(1.0, contacted / prof_count) ** 0.5  # sqrt curve: small ratios still visible
    if t <= 0:
        return ""
    base = (33, 40, 43)       # dark theme surface-2
    accent = (126, 199, 184)  # Academiq dark theme sage-teal accent
    mix = tuple(round(b + (a - b) * t) for b, a in zip(base, accent))
    return f"rgb({mix[0]} {mix[1]} {mix[2]})"


@app.get("/map", response_class=HTMLResponse)
def map_page(request: Request):
    ih = _include_hidden(request)
    # Always compute stats WITHOUT the hidden filter so hidden countries render
    # red on the map; ?show_hidden=1 additionally lists them in the side tables.
    stats = db.retry_once_on_lock(db.get_country_stats, True)  # unfiltered: hidden show red
    hidden_set = set(db.get_hidden_countries())
    mapped, unmapped = [], []
    for s in stats:
        s["hidden"] = s["country"] in hidden_set
        if s["hidden"]:
            s["href"] = None  # honor the hiding: no link while hidden
        else:
            s["href"] = "/country/" + _path_seg(s["country"])
        s["fill"] = _country_fill(s["contacted"], s["prof_count"], s["hidden"])
        if s["iso"]:
            mapped.append(s)
        elif not s["hidden"]:
            unmapped.append(s)
    # Two stored spellings can share one ISO shape (UK / United Kingdom -> GB):
    # keep the entry with more professors so the map links to the main page.
    links: dict = {}
    for s in mapped:
        if s["hidden"]:
            continue  # red fill only, no link
        cur = links.get(s["iso"])
        if cur is None or s["prof_count"] > cur["n"]:
            links[s["iso"]] = {"href": s["href"], "fill": s["fill"],
                               "label": s["country"], "n": s["prof_count"],
                               "c": s["contacted"],
                               "pct": round(100 * s["contacted"] / s["prof_count"])
                                      if s["prof_count"] else 0}
    # Red painting happens client-side by matching SVG <title> names against the
    # raw hidden list — covers arbitrary (non-indexed) countries too.
    return templates.TemplateResponse(request, "map.html",
                                      {"stats": stats, "mapped": mapped,
                                       "unmapped": unmapped, "links": links,
                                       "hidden_names": db.get_hidden_countries(),
                                       "show_hidden": ih})


@app.get("/country/{name}", response_class=HTMLResponse)
def country_page(request: Request, name: str):
    include_hidden = _include_hidden(request)
    detail = db.retry_once_on_lock(db.get_country_detail, name, include_hidden)
    if detail is None:
        raise HTTPException(status_code=404, detail="Country not found")
    info = db.retry_once_on_lock(db.get_country_info, name)
    # group programs by university for the universities card
    unis: dict[str, list[dict]] = {}
    for prog in detail["programs"]:
        unis.setdefault(prog["university"], []).append(prog)
    return templates.TemplateResponse(request, "country.html",
                                      {"c": detail, "info": info, "unis": unis,
                                       "show_hidden": include_hidden})


# --- Deadlines ----------------------------------------------------------------


@app.get("/deadlines", response_class=HTMLResponse)
def deadlines_page(request: Request):
    qp = request.query_params
    rows, total = db.retry_once_on_lock(
        db.get_all_deadlines,
        search=(qp.get("search") or "").strip(),
        filter_university=qp.get("university") or "",
        filter_track=qp.get("track") or "",
        filter_deadline_type=qp.get("deadline_type") or "",
        filter_confidence=qp.get("confidence") or "",
        upcoming_only=qp.get("upcoming", "1") == "1",
        favorites_only=qp.get("favorites", "") == "1",
        limit=700,
        include_hidden=_include_hidden(request),
    )
    options = db.retry_once_on_lock(db.get_deadline_filter_options)
    return templates.TemplateResponse(request, "deadlines.html",
                                      {"rows": rows, "total": total,
                                       "options": options, "qp": qp,
                                       "favorites": db.get_favorite_universities()})


@app.get("/open-applications", response_class=HTMLResponse)
def open_applications_page(request: Request):
    ih = _include_hidden(request)
    rows = db.retry_once_on_lock(db.get_open_applications, 1000, ih)
    return templates.TemplateResponse(request, "open_applications.html",
                                      {"rows": rows, "total": len(rows), "qp": request.query_params})


# --- Positions ----------------------------------------------------------------


@app.get("/positions", response_class=HTMLResponse)
def positions_page(request: Request):
    qp = request.query_params
    rows, total = db.retry_once_on_lock(
        db.get_positions,
        search=(qp.get("search") or "").strip(),
        filter_track=qp.get("track") or "",
        filter_recommendation=qp.get("recommendation") or "",
        filter_status=qp.get("status") or "",
        filter_institution=qp.get("institution") or "",
        filter_application_status=qp.get("application_status") or "",
        limit=100, include_hidden=_include_hidden(request),
    )
    options = db.retry_once_on_lock(db.get_position_filter_options)
    return templates.TemplateResponse(request, "positions.html",
                                      {"rows": rows, "total": total,
                                       "options": options, "qp": qp})


# Single-segment path routes cannot carry literal or percent-encoded '/' in Starlette 1.11.2.
@app.post("/position/{position_id}/application-status")
def position_application_status(request: Request, position_id: str,
                                application_status: str = Form(...)):
    if application_status not in APPLICATION_STATUS_TAXONOMY:
        raise HTTPException(status_code=400, detail="Invalid application status")
    if not db.update_position_application_status(position_id, application_status):
        raise HTTPException(status_code=404, detail="Position not found")
    row = db.get_position_by_id(position_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Position not found")
    return templates.TemplateResponse(request, "_position_row.html", {"p": row})


# --- Shortlist ------------------------------------------------------------------

_VALID_SHORTLIST_TRACKS = ("both", "phd", "masters")


def _validated_shortlist_track(track: str | None) -> str:
    raw = (track or "").strip()
    if raw == "":
        return "both"
    if raw not in _VALID_SHORTLIST_TRACKS:
        raise HTTPException(status_code=400, detail="Invalid track")
    return raw


@app.get("/shortlist", response_class=HTMLResponse)
def shortlist_page(request: Request, track: str = "both", min_score: int = 7):
    clean_track = _validated_shortlist_track(track)
    rows = db.retry_once_on_lock(db.get_shortlist, track=clean_track, min_score=min_score,
                                 include_hidden=_include_hidden(request))
    return templates.TemplateResponse(request, "shortlist.html",
                                      {"rows": rows, "track": clean_track, "min_score": min_score})


@app.post("/professor/{professor_id}/mark-contacted")
def mark_contacted(request: Request, professor_id: str,
                   track: str = Form("both"), min_score: int = Form(7)):
    clean_track = _validated_shortlist_track(track)
    try:
        db.change_professor_status(professor_id, "contacted")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid status")
    rows = db.retry_once_on_lock(db.get_shortlist, track=clean_track, min_score=min_score,
                                 include_hidden=_include_hidden(request))
    return templates.TemplateResponse(request, "_shortlist_table.html",
                                      {"rows": rows, "track": clean_track, "min_score": min_score})


# --- Pipeline stats --------------------------------------------------------------


@app.get("/pipeline-stats", response_class=HTMLResponse)
def pipeline_stats_page(request: Request):
    stats = db.retry_once_on_lock(db.get_pipeline_stats, _include_hidden(request))
    return templates.TemplateResponse(request, "pipeline_stats.html", {"stats": stats})


# --- Global search -----------------------------------------------------------------


@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = ""):
    # Global search is a lookup tool: it deliberately ignores view-level
    # country hiding so you can find people regardless of browse preferences.
    results = db.retry_once_on_lock(db.get_global_search_results, q.strip(), include_hidden=True)
    n = sum(len(v) for v in results.values())
    return templates.TemplateResponse(request, "search.html",
                                      {"q": q.strip(), "results": results, "n": n})


# --- Activity feed -------------------------------------------------------------------


@app.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, page: int = 1, status: str = ""):
    per_page = 30
    offset = (max(1, page) - 1) * per_page
    tasks = db.retry_once_on_lock(db.get_agent_tasks, status=status or None,
                                  limit=per_page + 1, offset=offset)
    has_more = len(tasks) > per_page
    return templates.TemplateResponse(request, "activity.html",
                                      {"tasks": tasks[:per_page], "page": max(1, page),
                                       "status": status, "has_more": has_more})


# --- Applications tracker -------------------------------------------------------


@app.get("/applications", response_class=HTMLResponse)
def applications_page(request: Request):
    rows = db.retry_once_on_lock(db.get_applications)
    program_options = db.retry_once_on_lock(db.get_program_picker_options)
    return templates.TemplateResponse(request, "applications.html",
                                      {"rows": rows,
                                       "program_options": program_options})


@app.post("/applications/create")
def applications_create(request: Request, name: str = Form(...),
                        url: str = Form(""), status: str = Form("not_applied"),
                        notes: str = Form(""), program_id: str = Form(""),
                        semester: str = Form("")):
    if not url.strip() and program_id:
        autofill = db.get_program_autofill(program_id)
        if autofill and autofill.get("department_url"):
            url = autofill["department_url"]
    if not semester and program_id:
        opts = db.get_semester_options(program_id)
        if opts:
            semester = opts[0].get("cycle_label") or ""
    try:
        app_id = db.create_application(name, url, status, notes,
                                       program_id=program_id, semester=semester)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Invalid application data")
    if program_id and semester:
        db.sync_application_events(app_id, program_id, semester)
    return RedirectResponse("/applications", status_code=303)


@app.post("/applications/{app_id}/update")
def applications_update(request: Request, app_id: str, name: str = Form(...),
                        url: str = Form(""), notes: str = Form(""),
                        program_id: str = Form(""), semester: str = Form("")):
    if not url.strip() and program_id:
        autofill = db.get_program_autofill(program_id)
        if autofill and autofill.get("department_url"):
            url = autofill["department_url"]
    if not semester and program_id:
        opts = db.get_semester_options(program_id)
        if opts:
            semester = opts[0].get("cycle_label") or ""
    try:
        updated = db.update_application(app_id, name, url, notes,
                                        program_id=program_id, semester=semester)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Invalid application data")
    if not updated:
        raise HTTPException(status_code=404, detail="Application not found")
    if program_id and semester:
        db.sync_application_events(app_id, program_id, semester)
    return RedirectResponse("/applications", status_code=303)


@app.post("/applications/{app_id}/delete")
def applications_delete(request: Request, app_id: str):
    db.delete_application(app_id)
    return RedirectResponse("/applications", status_code=303)


@app.get("/applications/prof-search")
def applications_prof_search(q: str = ""):
    """Narrowed professor list for the add-professor datalist."""
    return {"profs": db.get_application_professor_options(search=q.strip())}


@app.get("/applications/program-semesters")
def applications_program_semesters(program_id: str):
    return {"semesters": db.get_semester_options(program_id)}


@app.get("/applications/program-autofill")
def applications_program_autofill(program_id: str, semester: str = ""):
    """Program URL + what events would sync for a program+cycle."""
    data = db.get_program_autofill(program_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Program not found")
    deadlines = data["deadlines"]
    if semester:
        deadlines = [d for d in deadlines if d.get("cycle_label") == semester]
    return {"department_url": data.get("department_url"),
            "university": data.get("university"),
            "program_name": data.get("program_name"),
            "deadlines": deadlines}


@app.post("/applications/{app_id}/status")
def applications_status(request: Request, app_id: str, application_status: str = Form(...)):
    if not db.update_application_status(app_id, application_status):
        raise HTTPException(status_code=400, detail="Invalid status")
    rows = db.retry_once_on_lock(db.get_applications)
    row = next((r for r in rows if r["id"] == app_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return templates.TemplateResponse(request, "_application_tbody.html",
                                      {"a": row,
                                       "program_options": db.retry_once_on_lock(db.get_program_picker_options)})


@app.post("/applications/{app_id}/professors/add")
def applications_prof_add(request: Request, app_id: str, professor_id: str = Form(...)):
    if not db.add_application_professor(app_id, professor_id.strip()):
        raise HTTPException(status_code=400, detail="Unknown professor or application")
    return RedirectResponse("/applications", status_code=303)


@app.post("/applications/{app_id}/professors/{professor_id}/remove")
def applications_prof_remove(request: Request, app_id: str, professor_id: str):
    db.remove_application_professor(app_id, professor_id)
    return RedirectResponse("/applications", status_code=303)


@app.post("/applications/{app_id}/events")
def applications_event_add(request: Request, app_id: str, event_type: str = Form(...),
                           event_date: str = Form(...), note: str = Form("")):
    if not db.add_application_event(app_id, event_type, event_date, note):
        raise HTTPException(status_code=400, detail="Invalid event")
    return RedirectResponse("/applications", status_code=303)


@app.post("/applications/{app_id}/events/{event_id}/delete")
def applications_event_delete(request: Request, app_id: str, event_id: str):
    db.delete_application_event(app_id, event_id)
    return RedirectResponse("/applications", status_code=303)



# --- Scholarships / funding (SQLite-backed, editable) -------------------------


def _local_only(request: Request) -> None:
    raw = request.client.host if request.client else ""
    if _normalize_client_host(raw) not in _LOCAL_CLIENTS:
        raise HTTPException(status_code=403, detail="Localhost only")


def _safe_next(value: str, default: str) -> str:
    value = (value or "").strip()
    if not value or "\\" in value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return default
    from urllib.parse import urlsplit
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return default
    if value.startswith("/") and not value.startswith("//"):
        return value
    return default


def _error_redirect(path: str, message: str):
    base, _, fragment = path.partition("#")
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}error={_path_seg(message)}"
    if fragment:
        url += f"#{fragment}"
    return RedirectResponse(url, status_code=303)


_SUBMIT_TOKENS: dict[str, tuple[str, str]] = {}
_SUBMIT_LOCK = threading.Lock()


def _new_submission_token() -> str:
    return secrets.token_urlsafe(18)


def _prior_submission(token: str) -> tuple[str, str] | None:
    if not token:
        return None
    with _SUBMIT_LOCK:
        return _SUBMIT_TOKENS.get(token)


def _remember_submission(token: str, kind: str, record_id: str) -> None:
    if not token:
        return
    with _SUBMIT_LOCK:
        if len(_SUBMIT_TOKENS) >= 2000:
            for old_key in list(_SUBMIT_TOKENS)[:1000]:
                del _SUBMIT_TOKENS[old_key]
        _SUBMIT_TOKENS[token] = (kind, record_id)


def _sch_list_ctx(request: Request) -> dict:
    qp = request.query_params
    filters = {}
    for key in ("country", "verification", "status", "funding", "eligibility",
                "degree", "category", "archived", "actionable", "has_docs"):
        value = (qp.get(key) or "").strip()
        if value:
            filters[key] = value
    search = (qp.get("search") or "").strip()
    sort = (qp.get("sort") or "").strip()
    direction = "desc" if qp.get("direction") == "desc" else "asc"
    rows = sdb.list_scholarships(search=search, filters=filters, sort=sort, direction=direction)
    return {
        "rows": rows,
        "stats": sdb.stats(),
        "options": sdb.filter_options(),
        "search": search,
        "filters": filters,
        "sort": sort,
        "direction": direction,
        "qp": qp,
        "error": qp.get("error", ""),
        "exported": qp.get("exported", ""),
    }


def _sch_detail_ctx(scholarship_id: str, *, error: str = "", overrides: dict | None = None) -> dict | None:
    sch = sdb.get_scholarship(scholarship_id)
    if sch is None:
        return None
    if overrides:
        for key, value in overrides.items():
            if key in sdb.SCHOLARSHIP_FIELDS:
                sch[key] = value
    ctx = {
        "s": sch,
        "error": error,
        "saved": False,
        "prof_options": sdb.professor_options(),
        "claims": [], "workflow": None, "audit_log": [], "record_findings": [],
    }
    return ctx


@app.get("/scholarships", response_class=HTMLResponse)
def scholarships_page(request: Request):
    _local_only(request)
    return templates.TemplateResponse(request, "scholarships.html", _sch_list_ctx(request))


@app.post("/scholarships/export")
def scholarships_export_action(request: Request):
    _local_only(request)
    try:
        out = scholarships_export.default_export_dir(db.db_path())
        manifest = scholarships_export.export_all(db.db_path(), out)
    except Exception:
        return _error_redirect("/scholarships", "Export failed. Check that the export folder is writable.")
    return RedirectResponse(f"/scholarships?exported={_path_seg(Path(manifest['out_dir']).name)}", status_code=303)


@app.get("/scholarships/new", response_class=HTMLResponse)
def scholarship_new_page(request: Request):
    _local_only(request)
    return templates.TemplateResponse(request, "scholarship_new.html", {
        "values": {}, "error": "", "options": sdb.filter_options(),
        "submission_token": _new_submission_token(),
    })


@app.post("/scholarships/create")
async def scholarship_create(request: Request):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.SCHOLARSHIP_FIELDS if k in form}
    data.pop("submission_token", None)
    token = sdb._s(form.get("submission_token"))
    prior = _prior_submission(token)
    if prior and prior[0] == "scholarship":
        return RedirectResponse(f"/scholarships/{_path_seg(prior[1])}?saved=1", status_code=303)
    try:
        sid = sdb.create_scholarship(data)
    except sdb.ValidationError as exc:
        return templates.TemplateResponse(request, "scholarship_new.html", {
            "values": data, "error": str(exc), "options": sdb.filter_options(),
            "submission_token": token or _new_submission_token(),
        }, status_code=400)
    _remember_submission(token, "scholarship", sid)
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1", status_code=303)


@app.get("/scholarships/{scholarship_id}", response_class=HTMLResponse)
def scholarship_detail(request: Request, scholarship_id: str):
    _local_only(request)
    ctx = _sch_detail_ctx(scholarship_id, error=request.query_params.get("error", ""))
    if ctx is None:
        raise HTTPException(status_code=404, detail="Scholarship not found")
    ctx["saved"] = request.query_params.get("saved") == "1"
    return templates.TemplateResponse(request, "scholarship_detail.html", ctx)


@app.post("/scholarships/{scholarship_id}/update")
async def scholarship_update(request: Request, scholarship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.SCHOLARSHIP_FIELDS if k in form}
    token_version = sdb._s(form.get("version")) or None
    try:
        sdb.update_scholarship(scholarship_id, data, expected_version=token_version)
    except sdb.ValidationError as exc:
        ctx = _sch_detail_ctx(scholarship_id, error=str(exc), overrides=data)
        if ctx is None:
            raise HTTPException(status_code=404, detail="Scholarship not found")
        return templates.TemplateResponse(request, "scholarship_detail.html", ctx, status_code=400)
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1", status_code=303)


@app.post("/scholarships/{scholarship_id}/archive")
def scholarship_archive(request: Request, scholarship_id: str,
                        archived: str = Form("1"), next: str = Form("/scholarships")):
    _local_only(request)
    if not sdb.set_archived(scholarship_id, archived.strip() == "1"):
        raise HTTPException(status_code=404, detail="Scholarship not found")
    return RedirectResponse(_safe_next(next, "/scholarships"), status_code=303)


@app.post("/scholarships/{scholarship_id}/funding/add")
async def scholarship_funding_add(request: Request, scholarship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.FUNDING_FIELDS if k in form}
    data["guaranteed"] = form.get("guaranteed", "0")
    try:
        sdb.add_funding(scholarship_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(scholarship_id)}#funding", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#funding", status_code=303)


@app.post("/funding/{funding_id}/update")
async def funding_update(request: Request, funding_id: int):
    _local_only(request)
    sid = sdb.funding_scholarship_id(funding_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Funding component not found")
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.FUNDING_FIELDS if k in form}
    data["guaranteed"] = form.get("guaranteed", "0")
    try:
        sdb.update_funding(funding_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(sid)}#funding", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#funding", status_code=303)


@app.post("/funding/{funding_id}/delete")
def funding_delete(request: Request, funding_id: int):
    _local_only(request)
    sid = sdb.funding_scholarship_id(funding_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Funding component not found")
    sdb.delete_funding(funding_id)
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#funding", status_code=303)


@app.post("/scholarships/{scholarship_id}/deadlines/add")
async def scholarship_deadline_add(request: Request, scholarship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in (
        "deadline_type", "deadline_date", "deadline_time", "deadline_timezone",
        "cycle_label", "description", "source_url", "deadline_date_confidence")}
    try:
        sdb.add_deadline(scholarship_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(scholarship_id)}#deadlines", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#deadlines", status_code=303)


@app.post("/deadlines/{deadline_id}/update")
async def scholarship_deadline_update(request: Request, deadline_id: int):
    _local_only(request)
    sid = sdb.deadline_scholarship_id(deadline_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Scholarship deadline not found")
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in (
        "deadline_type", "deadline_date", "deadline_time", "deadline_timezone",
        "cycle_label", "description", "source_url", "deadline_date_confidence")}
    try:
        updated = sdb.update_deadline(deadline_id, data, scholarship_id=sid)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(sid)}#deadlines", str(exc))
    if not updated:
        raise HTTPException(status_code=404, detail="Scholarship deadline not found")
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#deadlines", status_code=303)


@app.post("/deadlines/{deadline_id}/delete")
def scholarship_deadline_delete(request: Request, deadline_id: int):
    _local_only(request)
    sid = sdb.deadline_scholarship_id(deadline_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Scholarship deadline not found")
    try:
        deleted = sdb.delete_deadline(deadline_id)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(sid)}#deadlines", str(exc))
    if not deleted:
        raise HTTPException(status_code=404, detail="Scholarship deadline not found")
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#deadlines", status_code=303)


@app.post("/scholarships/{scholarship_id}/documents/add")
async def scholarship_document_add(request: Request, scholarship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in ("name", "doc_type", "notes", "submission_status")}
    try:
        sdb.add_document(scholarship_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(scholarship_id)}#documents", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#documents", status_code=303)


@app.post("/documents/{doc_id}/toggle")
def scholarship_document_toggle(request: Request, doc_id: int):
    _local_only(request)
    sid = sdb.document_scholarship_id(doc_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Document not found")
    sdb.toggle_document(doc_id)
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#documents", status_code=303)


@app.post("/documents/{doc_id}/update")
async def scholarship_document_update(request: Request, doc_id: int):
    _local_only(request)
    sid = sdb.document_scholarship_id(doc_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Document not found")
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in ("name", "notes", "doc_type", "submission_status") if k in form}
    try:
        sdb.update_document(doc_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(sid)}#documents", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#documents", status_code=303)


@app.post("/documents/{doc_id}/delete")
def scholarship_document_delete(request: Request, doc_id: int):
    _local_only(request)
    sid = sdb.document_scholarship_id(doc_id)
    if not sid:
        raise HTTPException(status_code=404, detail="Document not found")
    sdb.delete_document(doc_id)
    return RedirectResponse(f"/scholarships/{_path_seg(sid)}?saved=1#documents", status_code=303)


@app.post("/scholarships/{scholarship_id}/professors/add")
async def scholarship_professor_add(request: Request, scholarship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in (
        "professor_id", "fit_explanation", "research_areas", "evidence",
        "match_confidence", "supervision_status")}
    data["match_confidence"] = data.get("match_confidence") or "manual"
    try:
        sdb.add_scholarship_professor(scholarship_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(scholarship_id)}#professors", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#professors", status_code=303)


@app.post("/scholarships/{scholarship_id}/professors/{professor_id}/update")
async def scholarship_professor_update(request: Request, scholarship_id: str, professor_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in (
        "fit_explanation", "research_areas", "evidence", "match_confidence",
        "supervision_status")}
    try:
        sdb.update_scholarship_professor(scholarship_id, professor_id, data)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/scholarships/{_path_seg(scholarship_id)}#professors", str(exc))
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#professors", status_code=303)


@app.post("/scholarships/{scholarship_id}/professors/{professor_id}/remove")
def scholarship_professor_remove(request: Request, scholarship_id: str, professor_id: str):
    _local_only(request)
    sdb.remove_scholarship_professor(scholarship_id, professor_id)
    return RedirectResponse(f"/scholarships/{_path_seg(scholarship_id)}?saved=1#professors", status_code=303)


@app.get("/scholarship-links", response_class=HTMLResponse)
def scholarship_links_page(request: Request):
    _local_only(request)
    groups = sdb.list_links_grouped()
    total = sum(len(g["links"]) for g in groups.values())
    return templates.TemplateResponse(request, "scholarship_links.html", {
        "groups": groups, "total": total,
    })


# --- Internships (SQLite-backed, editable) ----------------------------------


def _intern_list_ctx(request: Request) -> dict:
    qp = request.query_params
    filters = {}
    for key in ("mode", "status", "paid", "verification", "country", "archived"):
        value = (qp.get(key) or "").strip()
        if value:
            filters[key] = value
    search = (qp.get("search") or "").strip()
    sort = (qp.get("sort") or "").strip()
    direction = "desc" if qp.get("direction") == "desc" else "asc"
    rows = sdb.list_internships(search=search, filters=filters, sort=sort, direction=direction)
    return {
        "rows": rows, "stats": sdb.internship_stats(),
        "options": sdb.internship_filter_options(), "search": search,
        "filters": filters, "sort": sort, "direction": direction, "qp": qp,
        "error": qp.get("error", ""),
    }


@app.get("/internships", response_class=HTMLResponse)
def internships_page(request: Request):
    _local_only(request)
    return templates.TemplateResponse(request, "internships.html", _intern_list_ctx(request))


@app.get("/internships/new", response_class=HTMLResponse)
def internship_new_page(request: Request):
    _local_only(request)
    return templates.TemplateResponse(request, "internship_new.html", {
        "values": {}, "error": "", "submission_token": _new_submission_token(),
    })


@app.post("/internships/create")
async def internship_create(request: Request):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.INTERNSHIP_FIELDS if k in form}
    data.pop("submission_token", None)
    token = sdb._s(form.get("submission_token"))
    prior = _prior_submission(token)
    if prior and prior[0] == "internship":
        return RedirectResponse(f"/internships/{_path_seg(prior[1])}?saved=1", status_code=303)
    try:
        iid = sdb.create_internship(data)
    except sdb.ValidationError as exc:
        return templates.TemplateResponse(request, "internship_new.html", {
            "values": data, "error": str(exc),
            "submission_token": token or _new_submission_token(),
        }, status_code=400)
    _remember_submission(token, "internship", iid)
    return RedirectResponse(f"/internships/{_path_seg(iid)}?saved=1", status_code=303)


@app.get("/internships/{internship_id}", response_class=HTMLResponse)
def internship_detail(request: Request, internship_id: str):
    _local_only(request)
    it = sdb.get_internship(internship_id)
    if it is None:
        raise HTTPException(status_code=404, detail="Internship not found")
    ctx = {
        "it": it, "error": request.query_params.get("error", ""),
        "saved": request.query_params.get("saved") == "1",
        "entity_type": "internship", "entity_id": it["id"],
    }
    ctx.update({"claims": [], "workflow": None, "audit_log": [], "record_findings": []})
    return templates.TemplateResponse(request, "internship_detail.html", ctx)


@app.post("/internships/{internship_id}/update")
async def internship_update(request: Request, internship_id: str):
    _local_only(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in sdb.INTERNSHIP_FIELDS if k in form}
    token_version = sdb._s(form.get("version")) or None
    try:
        sdb.update_internship(internship_id, data, expected_version=token_version)
    except sdb.ValidationError as exc:
        return _error_redirect(f"/internships/{_path_seg(internship_id)}", str(exc))
    return RedirectResponse(f"/internships/{_path_seg(internship_id)}?saved=1", status_code=303)


@app.post("/internships/{internship_id}/archive")
def internship_archive(request: Request, internship_id: str,
                       archived: str = Form("1"), next: str = Form("/internships")):
    _local_only(request)
    if not sdb.set_internship_archived(internship_id, archived.strip() == "1"):
        raise HTTPException(status_code=404, detail="Internship not found")
    return RedirectResponse(_safe_next(next, "/internships"), status_code=303)


# --- Academic Intelligence / Discovery Center --------------------------------

def _discovery_conn():
    return dstore.connect(db.db_path())


@app.get("/discovery", response_class=HTMLResponse)
def discovery_page(request: Request):
    _local_only(request)
    ctx = dstore.dashboard_overview(db.db_path())
    ctx["error"] = request.query_params.get("error", "")
    ctx["ran"] = request.query_params.get("ran", "")
    return templates.TemplateResponse(request, "discovery.html", ctx)


@app.post("/discovery/digest/seen")
def discovery_digest_seen(request: Request):
    _local_only(request)
    conn = _discovery_conn()
    try:
        dstore.mark_seen(conn)
    finally:
        conn.close()
    return RedirectResponse("/discovery", status_code=303)


@app.get("/discovery/queue", response_class=HTMLResponse)
def discovery_queue_page(request: Request):
    _local_only(request)
    qp = request.query_params
    filters = {}
    for key in ("entity_type", "review_status", "source_id", "match_confidence", "country",
                "duplicate_only", "research_only", "verification", "degree_track",
                "opportunity_status", "has_deadline", "sort"):
        v = (qp.get(key) or "").strip()
        if v:
            filters[key] = v
    search = (qp.get("search") or "").strip()
    conn = _discovery_conn()
    try:
        rows = dstore.list_candidates(conn, {**filters, "search": search})
        stats = dstore.candidate_stats(conn)
        sources = dstore.list_sources(conn)
        countries = [r[0] for r in conn.execute("SELECT DISTINCT country FROM discovery_candidates WHERE country IS NOT NULL AND country != '' ORDER BY country").fetchall()]
        options = {
            "entity_type": dstore.ENTITY_TYPES,
            "review_status": list(dstore.STATUS_LABELS.keys()),
            "source_id": [s["id"] for s in sources],
            "match_confidence": ["new", "possible", "confident"],
            "country": countries,
            "degree_track": list(dstore.VALID_DEGREE_TRACKS),
            "opportunity_status": ["active", *dstore.VALID_OPPORTUNITY_STATUSES],
        }
    finally:
        conn.close()
    return templates.TemplateResponse(request, "discovery_queue.html", {
        "rows": rows, "stats": stats, "options": options, "filters": filters, "search": search,
        "entity_labels": dstore.ENTITY_LABELS, "status_labels": dstore.STATUS_LABELS,
        "track_labels": dstore.DEGREE_TRACK_LABELS,
        "opportunity_labels": {"active": "Active (excl. expired)", **dstore.OPPORTUNITY_STATUS_LABELS},
        "error": qp.get("error", ""),
        "ran": qp.get("ran", ""),
    })


@app.get("/discovery/candidate/{candidate_id}", response_class=HTMLResponse)
def discovery_candidate_page(request: Request, candidate_id: int):
    _local_only(request)
    conn = _discovery_conn()
    try:
        cand = dstore.get_candidate(conn, candidate_id)
    finally:
        conn.close()
    if cand is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return templates.TemplateResponse(request, "discovery_candidate.html", {
        "c": cand, "entity_labels": dstore.ENTITY_LABELS, "status_labels": dstore.STATUS_LABELS,
        "track_labels": dstore.DEGREE_TRACK_LABELS, "track_options": list(dstore.VALID_DEGREE_TRACKS),
        "opportunity_labels": dstore.OPPORTUNITY_STATUS_LABELS,
        "error": request.query_params.get("error", ""),
        "saved": request.query_params.get("saved") == "1",
    })


@app.post("/discovery/candidate/{candidate_id}/action")
async def discovery_candidate_action(request: Request, candidate_id: int):
    _local_only(request)
    form = await request.form()
    action = str(form.get("action") or "")
    note = str(form.get("note") or "")
    merge_target = str(form.get("merge_target") or "")
    duplicate_of = str(form.get("duplicate_of") or "")
    if action == "recheck":
        res = dservice.recheck_candidate(db.db_path(), candidate_id)
        res = res.get("action") or res
    elif action == "edit":
        editable = ("name", "summary", "organization", "university", "country", "url", "notes", "degree_track")
        edits = {k: str(form[k]) for k in editable if k in form}
        if "name" in edits and not edits["name"].strip():
            return _error_redirect(f"/discovery/candidate/{candidate_id}", "Name cannot be empty.")
        res = dstore.review_action(db.db_path(), candidate_id, "edit", edits=edits)
    else:
        dup_raw = duplicate_of.strip()
        if dup_raw:
            if not (dup_raw.isascii() and dup_raw.isdigit() and int(dup_raw) > 0):
                return _error_redirect(f"/discovery/candidate/{candidate_id}", "duplicate_of must be a positive candidate ID.")
            dup = int(dup_raw)
        else:
            dup = None
        res = dstore.review_action(db.db_path(), candidate_id, action, note=note,
                                   reviewer="dashboard", merge_target=merge_target or None, duplicate_of=dup)
    if not res.get("ok"):
        return _error_redirect(f"/discovery/candidate/{candidate_id}", res.get("error") or "Action failed")
    return RedirectResponse(f"/discovery/candidate/{candidate_id}?saved=1", status_code=303)


@app.post("/discovery/queue/bulk")
def discovery_queue_bulk_action(request: Request, action: str = Form(...), note: str = Form(""),
                               candidate_ids: list[str] = Form(default=[])):
    _local_only(request)
    ids = [int(x) for x in candidate_ids if str(x).strip().isascii() and str(x).strip().isdigit()]
    if not ids:
        return _error_redirect("/discovery/queue", "No candidates selected.")
    if action not in ("approve", "reject", "defer"):
        return _error_redirect("/discovery/queue", "Unknown bulk action.")
    res = dstore.bulk_review_action(db.db_path(), ids, action, note=note, reviewer="dashboard")
    skipped_dups = res.get("skipped_duplicates", 0)
    summary = f"Bulk {action}: {res['succeeded']} done"
    if res["failed"]:
        summary += f", {res['failed']} failed"
    if skipped_dups:
        summary += f", {skipped_dups} duplicate ID(s) skipped"
    if not res.get("ok"):
        detail = "; ".join(res.get("errors") or ["Bulk action failed"])
        return _error_redirect("/discovery/queue", f"{summary} ({detail})")
    return RedirectResponse(f"/discovery/queue?ran={_path_seg(summary)}", status_code=303)


@app.get("/discovery/sources", response_class=HTMLResponse)
def discovery_sources_page(request: Request):
    _local_only(request)
    category = (request.query_params.get("category") or "").strip().lower()
    state = (request.query_params.get("state") or "").strip().lower()
    conn = _discovery_conn()
    try:
        all_sources = dstore.list_sources(conn)
        sources = all_sources
        if category == "scholarship":
            sources = [s for s in sources if any(e in ("scholarship", "funding") for e in s.get("supported_entities_list", []))]
        elif category == "internship":
            sources = [s for s in sources if "internship" in s.get("supported_entities_list", [])]
        elif category == "academic":
            sources = [s for s in sources if any(e in ("university", "professor", "research_output", "research_position", "programme") for e in s.get("supported_entities_list", []))]
        if state == "enabled":
            sources = [s for s in sources if s.get("enabled")]
        elif state == "disabled":
            sources = [s for s in sources if not s.get("enabled")]
        elif state == "due":
            sources = [s for s in sources if s.get("is_due")]
        runs = dstore.recent_runs(conn, 30)
        history = {s["id"]: dstore.source_history(conn, s["id"], 5) for s in sources}
    finally:
        conn.close()
    return templates.TemplateResponse(request, "discovery_sources.html", {
        "sources": sources, "total_sources": len(all_sources), "runs": runs, "history": history,
        "entity_labels": dstore.ENTITY_LABELS,
        "category": category, "state": state,
        "error": request.query_params.get("error", ""),
        "ran": request.query_params.get("ran", ""),
    })


@app.post("/discovery/sources/add")
async def discovery_source_add(request: Request):
    _local_only(request)
    form = await request.form()
    entity_types = [str(v).strip() for v in form.getlist("entity_types") if str(v).strip()]
    import anyio

    def _add_sync():
        conn = _discovery_conn()
        try:
            return dstore.add_custom_source(
                conn,
                source_id=str(form.get("source_id") or ""),
                organization=str(form.get("organization") or ""),
                urls=str(form.get("urls") or ""),
                connector=str(form.get("connector") or "official_page").strip(),
                entity_types=entity_types,
                allowed_hosts=str(form.get("allowed_hosts") or ""),
                schedule_days=str(form.get("schedule_days") or "7"),
                country_hint=str(form.get("country_hint") or ""),
                keywords=str(form.get("keywords") or ""),
                official=1 if str(form.get("official") or "0").strip() == "1" else 0,
                enabled=1 if str(form.get("enabled") or "0").strip() == "1" else 0,
            )
        finally:
            conn.close()

    ok, msg = await anyio.to_thread.run_sync(_add_sync)
    if not ok:
        return _error_redirect("/discovery/sources", msg)
    return RedirectResponse(f"/discovery/sources?ran={_path_seg(msg)}", status_code=303)


@app.post("/discovery/sources/{source_id}/delete")
def discovery_source_delete(request: Request, source_id: str):
    _local_only(request)
    conn = _discovery_conn()
    try:
        ok, msg = dstore.delete_custom_source(conn, source_id)
    finally:
        conn.close()
    if not ok:
        return _error_redirect("/discovery/sources", msg)
    return RedirectResponse(f"/discovery/sources?ran={_path_seg(msg)}", status_code=303)


@app.post("/discovery/sources/{source_id}/update")
async def discovery_source_update(request: Request, source_id: str):
    _local_only(request)
    form = await request.form()
    enabled = str(form.get("enabled") or "0")
    schedule_days = str(form.get("schedule_days") or "")
    default_query = str(form["default_query"]) if "default_query" in form else None
    allowed_hosts = str(form["allowed_hosts"]) if "allowed_hosts" in form else None
    urls = str(form["urls"]) if "urls" in form else None
    keywords = str(form["keywords"]) if "keywords" in form else None
    country_hint = str(form["country_hint"]) if "country_hint" in form else None
    try:
        days = float(schedule_days) if schedule_days.strip() else None
    except ValueError:
        return _error_redirect("/discovery/sources", "Schedule days must be a number.")
    import anyio

    def _update_sync():
        conn = _discovery_conn()
        try:
            return dstore.update_source(
                conn,
                source_id,
                enabled=enabled.strip() == "1",
                schedule_days=days,
                default_query=default_query,
                allowed_hosts=allowed_hosts,
                urls=urls,
                keywords=keywords,
                country_hint=country_hint,
            )
        finally:
            conn.close()

    try:
        ok = await anyio.to_thread.run_sync(_update_sync)
    except ValueError as exc:
        return _error_redirect("/discovery/sources", f"Invalid source settings: {exc}")
    except dstore.dhttp.HttpError as exc:
        return _error_redirect("/discovery/sources", f"Invalid source URL or allowed_hosts: {exc.body}")
    if not ok:
        raise HTTPException(status_code=404, detail="Source not found")
    return RedirectResponse("/discovery/sources?ran=saved", status_code=303)


def _run_discovery_redirect(source_id: str, query: str, limit: str, track: str) -> RedirectResponse:
    try:
        lim = max(1, min(25, int(limit or 5)))
    except ValueError:
        lim = 5
    q = query.strip() or None
    t = track.strip().lower()
    tracks_arg = t if t in ("masters", "phd", "both") else None
    if not source_id or source_id == "all":
        res = dservice.run_sources(db.db_path(), query=q, limit=lim, tracks=tracks_arg, trigger="manual")
        msg = (
            f"Collection finished: {res['completed']} completed, "
            f"{res.get('completed_with_errors', 0)} with errors, "
            f"{res['failed']} failed, {res['skipped']} skipped"
        )
    else:
        r = dservice.run_source(db.db_path(), source_id, query=q, limit=lim, tracks=tracks_arg, trigger="manual")
        if r["status"] == "completed":
            st = r.get("stats") or {}
            msg = f"{source_id}: {st.get('candidates', 0)} candidates (new {st.get('inserted', 0)}, flagged {st.get('flagged', 0)}, track={st.get('track_filter', 'both')})"
        else:
            msg = f"{source_id} {r['status']}: {r.get('error', '')}"
    return RedirectResponse(f"/discovery/sources?ran={_path_seg(msg)}", status_code=303)


@app.post("/discovery/sources/{source_id}/run")
def discovery_source_run_action(request: Request, source_id: str, query: str = Form(""),
                                limit: str = Form("5"), track: str = Form("")):
    _local_only(request)
    conn = _discovery_conn()
    try:
        if not dstore.get_source(conn, source_id):
            raise HTTPException(status_code=404, detail="Source not found")
    finally:
        conn.close()
    return _run_discovery_redirect(source_id, query, limit, track)


@app.post("/discovery/run")
def discovery_run_action(request: Request, source_id: str = Form(""), query: str = Form(""),
                         limit: str = Form("5"), track: str = Form("")):
    _local_only(request)
    return _run_discovery_redirect(source_id, query, limit, track)

