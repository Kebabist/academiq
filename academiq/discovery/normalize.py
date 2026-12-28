"""Deterministic normalization, claim extraction, eligibility and relevance scoring.

No LLM is used. Every extracted value keeps UNKNOWN (None) when the source does not say it.
"""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Any

from .countries import canonical_country

PRIMARY_TOPICS: dict[str, list[str]] = {
    "Artificial Intelligence": ["artificial intelligence", " ai ", "ai,", "ai.", "machine intelligence", "reasoning", "agents"],
    "Machine Learning": ["machine learning", " ml ", "statistical learning", "representation learning", "deep learning"],
    "Deep Learning": ["deep learning", "neural network", "neural networks", "transformer", "transformers", "foundation model"],
    "Computer Vision": ["computer vision", "image understanding", "visual recognition", "object detection", "segmentation"],
    "Medical Imaging": ["medical imaging", "radiology", "mri", "ct scan", "ultrasound imaging", "histopathology"],
    "Biomedical AI": ["biomedical ai", "healthcare ai", "clinical ai", "bioinformatics", "computational medicine", "medical ai"],
    "Image Processing": ["image processing", "signal processing", "image analysis", "remote sensing"],
    "Computer Graphics": ["computer graphics", "rendering", "computer animation", "3d vision"],
}
SECONDARY_TOPICS: dict[str, list[str]] = {
    "Robotics": ["robotics", "robot", "autonomous systems", "manipulation", "slam"],
    "Data Science": ["data science", "data mining", "analytics", "big data"],
    "Natural Language Processing": ["natural language processing", "nlp", "computational linguistics", "language model"],
    "Signal Processing": ["signal processing", "speech processing", "audio processing"],
    "Pattern Recognition": ["pattern recognition", "classification", "recognition"],
    "Computational Biology": ["computational biology", "systems biology", "genomics"],
    "Scientific Computing": ["scientific computing", "numerical methods", "simulation"],
    "Software Engineering": ["software engineering", "program analysis", "software systems"],
    "Computer Systems": ["computer systems", "distributed systems", "operating systems", "networking"],
    "Embedded Systems": ["embedded systems", "edge ai", "tinyml", "iot", "firmware", "fpga"],
}

FUNDING_PATTERNS: list[tuple[str, str, re.Pattern]] = [
    ("full_tuition", "full tuition coverage", re.compile(r"(?<!partial\s)\b(full tuition(?: waiver| coverage| scholarship)?|tuition (?:is )?fully (?:covered|waived)|100%\s*tuition|tuition[- ]free)\b", re.I)),
    ("partial_tuition", "partial tuition coverage", re.compile(r"\b(partial tuition(?: waiver)?|tuition (?:fee )?(?:reduction|discount|scholarship)|tuition waiver)\b", re.I)),
    ("stipend", "monthly/annual stipend", re.compile(r"\b(stipend|monthly allowance|living allowance|salary)\b", re.I)),
    ("airfare", "airfare/travel support", re.compile(r"\b(airfare|air fare|flight|travel (?:costs?|allowance|support|grant|reimbursement)|round[- ]trip)\b", re.I)),
    ("accommodation", "accommodation", re.compile(r"\b(accommodation|housing|dormitory|residence)\b", re.I)),
    ("insurance", "health insurance", re.compile(r"\b(health insurance|medical insurance|insurance)\b", re.I)),
    ("visa", "visa support", re.compile(r"\b(visa (?:fee|support|assistance|costs?|application)|residence permit)\b", re.I)),
    ("fees", "compulsory fees", re.compile(r"\b(fees? (?:covered|waived)|registration fee|tuition fees?)\b", re.I)),
    ("research_allowance", "research/travel allowance", re.compile(r"\b(research allowance|conference (?:grant|travel)|research grant|mobility allowance)\b", re.I)),
]
FUNDED_RE = re.compile(r"\b(fully funded|full funding|scholarship|fellowship|grant|stipend|paid|salary|remuneration|funded)\b", re.I)
UNPAID_RE = re.compile(
    r"\b(unpaid|no (?:salary|stipend|compensation|funding|pay)|not (?:funded|paid)|unfunded|"
    r"does not (?:offer|provide) (?:a )?(?:salary|stipend|funding|pay)|volunteer)\b", re.I)
_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:no|not|without|never|zero|unpaid|free of|does not|do not|doesn't|don't|isn't|aren't|won't|cannot|can't)\b[^.;]{0,28}$",
    re.I,
)

_NEGATION_AFTER_RE = re.compile(
    r"^[^.;]{0,24}\b(?:is|are|was|were)\s+not\s+(?:included|provided|available|offered|covered|guaranteed)\b|"
    r"^[^.;]{0,16}\bnot\s+(?:included|provided|available|offered|covered|guaranteed)\b|"
    r"^[^.;]{0,16}\bdoes\s+not\s+apply\b",
    re.I,
)

DEADLINE_RE = re.compile(
    r"(?P<date>\b(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/.]\d{1,2}[/.]20\d{2}|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d{2}|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+20\d{2}))"
    r"(?:[ T,]+(?P<time>\d{1,2}:\d{2}(?:\s*[AP]M\b)?))?"
    r"(?:\s*(?P<tz>Z\b|UTC[+-]\d{1,2}(?::\d{2})?|GMT[+-]\d{1,2}|UTC\b|GMT\b|AoE\b|CET\b|CEST\b|EET\b|JST\b|EDT\b|EST\b|PDT\b|PST\b|BST\b|IST\b|[A-Z][a-z]+/[A-Za-z_]+))?",
    re.I,
)
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_UNSAFE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_HOST_BAD_WS_RE = re.compile(r"[\s\u00a0\u200b\u200c\u200d\ufeff]")


def safe_href(value: Any, *, allow_mailto: bool = False, allow_relative: bool = True) -> str:
    """Return a safe URL for HTML href attributes, or '' if unsafe/malformed."""
    from urllib.parse import urlsplit

    raw_full = str(value or "")
    if _UNSAFE_CTRL_RE.search(raw_full):
        return ""
    raw = raw_full.strip(" ")
    if not raw:
        return ""
    if any(ch in raw for ch in (" ", "\t", "<", ">", '"', "'")):
        return ""
    if raw.startswith("#"):
        return raw if allow_relative else ""
    if raw.startswith("/"):
        if not allow_relative or raw.startswith("//") or "\\" in raw:
            return ""
        try:
            sp = urlsplit(raw)
        except ValueError:
            return ""
        if sp.scheme or sp.netloc:
            return ""
        return raw
    if "\\" in raw.split("?", 1)[0]:
        return ""
    try:
        sp = urlsplit(raw)
        scheme = sp.scheme.lower()
        if scheme in ("http", "https"):
            if not sp.hostname or _HOST_BAD_WS_RE.search(sp.netloc):
                return ""
            port = sp.port
            if port is not None and not (1 <= port <= 65535):
                return ""
            if not allow_relative and (sp.username is not None or sp.password is not None):
                return ""
            return raw
        if allow_mailto and scheme == "mailto":
            if sp.query or sp.fragment:
                return ""
            return safe_mailto(sp.path)
    except ValueError:
        return ""
    return ""


def safe_mailto(value: Any) -> str:
    """Return a safe mailto: URI for a plain email address, blocking header/query injection."""
    from urllib.parse import quote

    raw_full = str(value or "")
    if _UNSAFE_CTRL_RE.search(raw_full):
        return ""
    raw = raw_full.strip(" ")
    if not raw:
        return ""
    if any(ch in raw for ch in ("?", "&", "#", "<", ">", '"', "'", "\\", " ", "\t")):
        return ""
    # Reject '?' even though RFC local-part permits it, because it starts mailto query params.
    if not re.fullmatch(r"[A-Za-z0-9.!#$%*+/=^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", raw):
        return ""
    return f"mailto:{quote(raw, safe='@._+-')}"


def unescape_text(value: Any) -> str:
    """Decode HTML entities and normalize whitespace while preserving readable Unicode."""
    if value is None:
        return ""
    s = html.unescape(str(value))
    return re.sub(r"\s+", " ", s).strip()


def norm_text(value: Any) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFKD", html.unescape(str(value)))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", s).strip()


def norm_name(value: Any) -> str:
    """Case/diacritic-folded comparison key that preserves non-Latin scripts."""
    s = norm_text(value).casefold()
    s = re.sub(r"[^\w]+", " ", s, flags=re.UNICODE).replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def slugify(value: Any, max_len: int = 60) -> str:
    """Deterministic id slug. Keeps Unicode letters/digits; falls back to a hash, never one shared 'item'."""
    s = norm_text(value).casefold()
    s = "".join(ch if ch.isalnum() else "-" for ch in s)
    s = re.sub(r"-+", "-", s).strip("-")
    if not s:
        return "item-" + hashlib.sha1(str(value or "").encode("utf-8")).hexdigest()[:8]
    return s[:max_len].strip("-") or "item"


_ORCID_RE = re.compile(r"(?i)(?<![0-9X])(\d{4}-\d{4}-\d{4}-\d{3}[\dX])(?![0-9X])")


def normalize_orcid(value: Any) -> str:
    """Return canonical hyphenated uppercase ORCID, or '' when no valid ORCID is present."""
    s = str(value or "").strip()
    if not s:
        return ""
    m = _ORCID_RE.search(s)
    if m:
        return m.group(1).upper()
    tail = s.rstrip("/").rsplit("/", 1)[-1].strip()
    compact = re.sub(r"[\s-]", "", tail)
    if re.fullmatch(r"(?i)\d{15}[\dX]", compact):
        compact = compact.upper()
        return f"{compact[0:4]}-{compact[4:8]}-{compact[8:12]}-{compact[12:16]}"
    return ""


def parse_iso_date(value: str) -> str | None:
    """Parse common deadline date forms to YYYY-MM-DD; return None when ambiguous."""
    s = norm_text(value).strip(" .,;")
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d.%m.%Y", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s.replace(",", ""), fmt).date().isoformat()
        except ValueError:
            continue
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]+)\.?\s+(\d{4})$", s)
    if m:
        mon = MONTHS.get(m.group(2)[:3].lower())
        if mon:
            try:
                return date(int(m.group(3)), mon, int(m.group(1))).isoformat()
            except ValueError:
                return None
    return None


def classify_research(text: str) -> dict[str, Any]:
    """Return primary/secondary research tags with hit counts. Does not guess from one vague keyword."""
    low = f" {norm_text(text).lower()} "
    primary: dict[str, int] = {}
    secondary: dict[str, int] = {}
    for label, words in PRIMARY_TOPICS.items():
        hits = sum(1 for w in words if w in low)
        if hits:
            primary[label] = hits
    for label, words in SECONDARY_TOPICS.items():
        hits = sum(1 for w in words if w in low)
        if hits:
            secondary[label] = hits
    # A single keyword only is kept as a weak/secondary signal, not a high-confidence primary tag.
    strong_primary = [k for k, v in primary.items() if v >= 2 or k in ("Artificial Intelligence", "Machine Learning", "Computer Vision", "Deep Learning")]
    weak_primary = [k for k in primary if k not in strong_primary]
    return {
        "primary": strong_primary,
        "weak_primary": weak_primary,
        "secondary": sorted(secondary),
        "weighted_score": round(min(1.0, 0.25 * len(strong_primary) + 0.1 * len(weak_primary) + 0.05 * len(secondary)), 2),
        "unknown": not primary and not secondary,
    }


def _is_negated(text: str, start: int, end: int | None = None) -> bool:
    prefix = text[max(0, start - 48):start].lower().rsplit(".", 1)[-1]
    if _NEGATION_BEFORE_RE.search(prefix):
        return True
    if end is not None:
        suffix = text[end:min(len(text), end + 48)].lower()
        if _NEGATION_AFTER_RE.search(suffix):
            return True
    return False


def extract_funding(text: str) -> dict[str, Any]:
    t = norm_text(text)
    components: list[dict[str, Any]] = []
    for key, label, pat in FUNDING_PATTERNS:
        m = next((mm for mm in pat.finditer(t) if not _is_negated(t, mm.start(), mm.end())), None)
        if m:
            components.append({"key": key, "label": label, "excerpt": t[max(0, m.start() - 80): m.end() + 80]})
    paid = None
    if UNPAID_RE.search(t):
        paid = "unpaid"
    else:
        for fm in FUNDED_RE.finditer(t):
            if not _is_negated(t, fm.start()):
                paid = "paid_or_funded"
                break
    keywords = [c["key"] for c in components]
    if "full_tuition" in keywords and "stipend" in keywords:
        level = "full"
    elif "full_tuition" in keywords or "partial_tuition" in keywords:
        # Tuition-only support is never labelled a full scholarship (living costs not covered).
        level = "tuition_only"
    elif components:
        level = "partial"
    else:
        level = "unknown"
    return {"components": components, "funding_level": level, "paid_signal": paid,
            "guaranteed": None, "note": "signals from source text only; verify before relying on them"}


def extract_deadlines(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen = set()
    for m in DEADLINE_RE.finditer(norm_text(text)):
        iso = parse_iso_date(m.group("date"))
        if not iso:
            continue
        key = (iso, (m.group("time") or "").strip(), (m.group("tz") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        found.append({
            "date": iso,
            "time": (m.group("time") or "").strip() or None,
            "timezone": (m.group("tz") or "").strip() or None,
            "excerpt": norm_text(text)[max(0, m.start() - 100): m.end() + 100],
            "confidence": "unconfirmed",
        })
    return found


_PHD_TARGET_RE = re.compile(
    r"\b(ph\.?d\.?|doctoral(?:\s+(?:student|candidate|position|program(?:me)?|school|fellow(?:ship)?|researcher|degree|training|studies))?|"
    r"doctorate|dphil|d\.phil|graduiertenkolleg|dr\.-?ing|fully\s+funded\s+ph\.?d|"
    r"early[\s-]stage\s+researcher|first[\s-]stage\s+researcher)\b",
    re.I,
)
_MASTERS_TARGET_RE = re.compile(
    r"\b(master'?s?(?:\s+(?:degree|program(?:me)?|student|thesis|scholarship|fellowship|track|in|of))?|"
    r"m\.?sc\.?|m\.?eng\.?|m\.?s\.?\s+(?:in|program|degree|computer|cs|ai|ml|data)|"
    r"postgraduate\s+taught|taught\s+master'?s?|meng|mphil|m\.phil)\b",
    re.I,
)
_POSTDOC_TARGET_RE = re.compile(r"\b(postdoc(?:toral)?|post[\s-]doc)\b", re.I)
_UNDERGRAD_TARGET_RE = re.compile(r"\b(undergraduate|bachelor'?s?|b\.?sc\.?)\b", re.I)
# Prerequisite phrasing: "requires a bachelor's or master's degree" must NOT mark a PhD opening as a master's target.
_DEGREE_PREREQ_BEFORE_RE = re.compile(
    r"\b(?:requires?|requiring|must\s+hold|must\s+have|should\s+hold|should\s+have|hold(?:ing)?|hav(?:e|ing)|"
    r"with\s+a|earned\s+a|completed\s+a|obtained\s+a|possess(?:ing)?\s+a|candidates?\s+with\s+a|"
    r"applicants?\s+(?:with|must\s+hold|should\s+hold|holding)|background\s+in|prerequisite|eligible\s+if\s+holding|"
    r"degree\s+in|equivalent\s+to)\b[^.;:\n]{0,45}$",
    re.I,
)
_DEGREE_PREREQ_AFTER_RE = re.compile(
    r"^\s*(?:(?:or|and|/|,)\s+(?:bachelor'?s?|master'?s?|m\.?sc\.?|b\.?sc\.?|m\.?eng\.?)\s*)*"
    r"(?:degree\s+)?(?:in\s+[A-Za-z0-9 ,/&\-]{2,40})?\s*(?:is\s+required|required|preferred|holders?|graduates?)\b",
    re.I,
)


def _is_prerequisite_mention(text: str, start: int, end: int) -> bool:
    prefix = text[max(0, start - 60):start]
    prefix = re.split(r"[.;\n]", prefix)[-1]
    suffix = text[end:min(len(text), end + 50)]
    return bool(_DEGREE_PREREQ_BEFORE_RE.search(prefix) or _DEGREE_PREREQ_AFTER_RE.search(suffix))


def extract_degree_levels(text: str) -> dict[str, Any]:
    """Multi-label degree-track extractor separating target tracks from prerequisite phrasing."""
    t = norm_text(text)
    if not t:
        return {"track": "unknown", "masters": False, "phd": False, "postdoc": False, "undergrad": False,
                "status": "unknown", "evidence": [], "confidence": "unknown"}

    evidence: list[dict[str, str]] = []
    masters_hit = False
    phd_hit = False
    postdoc_hit = False
    undergrad_hit = False

    # 1. PhD target signals
    for m in _PHD_TARGET_RE.finditer(t):
        if _is_prerequisite_mention(t, m.start(), m.end()):
            continue
        phd_hit = True
        evidence.append({"track": "phd", "excerpt": _snippet(t, m.start())})
        break

    # 2. Master's target signals (skip prerequisite mentions like "requires a Master's degree")
    for m in _MASTERS_TARGET_RE.finditer(t):
        if _is_prerequisite_mention(t, m.start(), m.end()):
            continue
        # Guard against "M.S."/"MS" noise inside unrelated tokens handled by word boundary; double-check prereq window
        if phd_hit and re.search(r"\b(?:or|and)\s+a?\s*$", t[max(0, m.start() - 12):m.start()], re.I) and re.search(r"bachelor", t[max(0, m.start() - 30):m.start()], re.I):
            continue
        masters_hit = True
        evidence.append({"track": "masters", "excerpt": _snippet(t, m.start())})
        break

    # 3. Postdoc target signals (note: "postdoc" alone is not PhD-student or MSc)
    m_pd = _POSTDOC_TARGET_RE.search(t)
    if m_pd and not _is_prerequisite_mention(t, m_pd.start(), m_pd.end()):
        postdoc_hit = True
        evidence.append({"track": "postdoc", "excerpt": _snippet(t, m_pd.start())})

    # 4. Undergraduate target signals
    for m in _UNDERGRAD_TARGET_RE.finditer(t):
        if _is_prerequisite_mention(t, m.start(), m.end()):
            continue
        undergrad_hit = True
        break

    if masters_hit and phd_hit:
        track = "both"
        status = "mentions_masters_and_phd"
    elif phd_hit:
        track = "phd"
        status = "mentions_phd"
    elif masters_hit:
        track = "masters"
        status = "mentions_masters"
    elif postdoc_hit:
        track = "postdoc"
        status = "mentions_postdoc"
    elif undergrad_hit:
        track = "undergrad"
        status = "mentions_undergrad"
    else:
        track = "unknown"
        status = "unknown"

    return {
        "track": track,
        "masters": masters_hit,
        "phd": phd_hit,
        "postdoc": postdoc_hit,
        "undergrad": undergrad_hit,
        "status": status,
        "evidence": evidence,
        "confidence": "explicit" if evidence else "unknown",
    }


def extract_eligibility(text: str) -> dict[str, Any]:
    t = norm_text(text)
    low = t.lower()
    iran: dict[str, Any] = {"status": "unknown", "evidence": None}
    if re.search(r"\b(iranian|iran)\b[^.]{0,80}\b(not eligible|ineligible|excluded|not open|not accepted)\b", low):
        iran = {"status": "likely_ineligible", "evidence": _snippet(t, re.search(r"\biran", low).start())}
    elif re.search(r"\b(except|excluding)\b[^.]{0,40}\b(iranian|iran)\b", low):
        iran = {"status": "likely_ineligible", "evidence": _snippet(t, re.search(r"\biran", low).start())}
    elif re.search(r"\bnot\s+(?:open|available|eligible)\s+to\b[^.]{0,40}\b(iranian|iran)\b", low):
        iran = {"status": "likely_ineligible", "evidence": _snippet(t, re.search(r"\biran", low).start())}
    elif re.search(r"\b(iranian|iran)\b[^.]{0,80}\b(eligible|welcome|accepted|can apply|nationals?)\b", low):
        iran = {"status": "likely_eligible", "evidence": _snippet(t, re.search(r"\biran", low).start())}
    elif re.search(r"\b(all nationalities|any nationality|international students? (?:are )?(?:eligible|welcome)|open to (?:all|international))\b", low):
        iran = {"status": "likely_eligible_all_nationalities", "evidence": _snippet(t, re.search(r"\b(all nationalities|any nationality|international students|open to)", low).start())}
    elif re.search(r"\b(nationals? of|citizens? of|only .{0,40} citizens?|restricted to residents?)\b", low):
        iran = {"status": "restricted_other_group", "evidence": _snippet(t, re.search(r"\b(nationals? of|citizens? of|restricted to)", low).start())}
    level = extract_degree_levels(t)
    return {"iranian_eligibility": iran, "degree_level": level}


def _snippet(text: str, start: int, radius: int = 120) -> str:
    return text[max(0, start - radius // 2): start + radius]


def normalize_tracks(tracks: Any) -> tuple[str, ...]:
    """Normalize target track selection to a canonical tuple subset of ('masters', 'phd')."""
    if not tracks:
        return ("masters", "phd")
    items = [tracks] if isinstance(tracks, str) else list(tracks)
    out: list[str] = []
    for raw in items:
        v = str(raw or "").strip().lower()
        if v == "both":
            for t in ("masters", "phd"):
                if t not in out:
                    out.append(t)
        elif v in ("msc", "master", "masters"):
            if "masters" not in out:
                out.append("masters")
        elif v in ("phd", "doctoral", "doctorate"):
            if "phd" not in out:
                out.append("phd")
    return tuple(out) if out else ("masters", "phd")


def _degree_fit_score(detected_track: str, target_tracks: tuple[str, ...]) -> tuple[float | None, str]:
    if detected_track == "unknown":
        return None, "degree track not stated in source text"
    target_set = set(target_tracks)
    if detected_track == "both":
        return 1.0, f"matches both MSc and PhD (target: {', '.join(target_tracks)})"
    if detected_track in target_set:
        return 1.0, f"matches target track '{detected_track}' (target: {', '.join(target_tracks)})"
    if detected_track == "undergrad":
        return 0.0, f"undergraduate level does not match target ({', '.join(target_tracks)})"
    if detected_track == "postdoc":
        return 0.2, f"postdoctoral level differs from target ({', '.join(target_tracks)})"
    return 0.2, f"track '{detected_track}' does not match target ({', '.join(target_tracks)})"


def score_relevance(entity_type: str, text: str, meta: dict[str, Any] | None = None,
                    *, target_tracks: tuple[str, ...] | list[str] | str | None = None) -> dict[str, Any]:
    """Separate, explainable dimensions. Missing data stays null; it is not scored as zero."""
    meta = meta or {}
    text = norm_text(text)
    tracks = normalize_tracks(target_tracks if target_tracks is not None else meta.get("target_tracks"))
    research = classify_research(text)
    eligibility = extract_eligibility(text)
    funding = extract_funding(text)
    deadlines = extract_deadlines(text)
    explicit_track = str(meta.get("degree_track") or "").strip().lower()
    if explicit_track in ("masters", "phd", "both", "postdoc", "undergrad"):
        detected_track = explicit_track
    else:
        detected_track = eligibility["degree_level"]["track"]
    country = canonical_country(meta.get("country"))

    def seal(name: str, raw: float | None, reason: str) -> dict[str, Any]:
        return {"score": None if raw is None else round(max(0.0, min(1.0, raw)), 2), "reason": reason}

    dims: dict[str, Any] = {}
    dims["research_area_relevance"] = seal("research_area_relevance", research["weighted_score"],
        f"primary tags: {', '.join(research['primary']) or 'none'}; secondary: {', '.join(research['secondary']) or 'none'}")
    if research["unknown"] and entity_type in ("university", "professor", "programme", "research_position", "research_output"):
        dims["research_area_relevance"] = seal("research_area_relevance", None, "no research-area text available")

    if entity_type in ("programme", "scholarship", "funding", "internship", "research_position"):
        df_score, df_reason = _degree_fit_score(detected_track, tracks)
        dims["degree_fit"] = seal("degree_fit", df_score, df_reason)

    if entity_type in ("scholarship", "funding", "internship", "research_position"):
        fund_raw = {"full": 1.0, "partial": 0.6, "tuition_only": 0.4, "unknown": None}[funding["funding_level"]]
        dims["funding_attractiveness"] = seal("funding_attractiveness", fund_raw,
            f"funding level: {funding['funding_level']}; components: {', '.join(c['key'] for c in funding['components']) or 'none detected'}")
        dims["nationality_eligibility_confidence"] = seal("nationality_eligibility_confidence", None,
            f"Iranian eligibility: {eligibility['iranian_eligibility']['status']} (unverified)")
        if deadlines:
            try:
                days = (date.fromisoformat(min(d["date"] for d in deadlines)) - date.today()).days
                urgency = 1.0 if 0 <= days <= 14 else 0.7 if 0 <= days <= 45 else 0.4 if days > 45 else 0.1
                dims["deadline_urgency"] = seal("deadline_urgency", urgency, f"earliest extracted date {min(d['date'] for d in deadlines)} ({days} days)")
            except Exception:
                dims["deadline_urgency"] = seal("deadline_urgency", None, "deadline date could not be compared with today")
        else:
            dims["deadline_urgency"] = seal("deadline_urgency", None, "no deadline found in source text")
    if entity_type in ("internship", "research_position"):
        low = text.lower()
        remote = "remote" if re.search(r"\bremote\b", low) else "hybrid" if re.search(r"\bhybrid\b", low) else "unknown"
        dims["geographic_feasibility"] = seal("geographic_feasibility", 1.0 if remote == "remote" else 0.6 if remote == "hybrid" else None,
            f"work mode text: {remote}")
    if country:
        dims["geographic_feasibility"] = dims.get("geographic_feasibility") or seal("geographic_feasibility", None, f"country: {country}")
    if entity_type == "professor":
        dims["supervisor_availability"] = seal("supervisor_availability", None, "not stated by metadata source; verify separately")
        dims["funding_availability"] = seal("funding_availability", None, "not stated by metadata source; verify separately")
    if entity_type == "university":
        dims["institutional_affiliation_confidence"] = seal("institutional_affiliation_confidence", 0.9, "institution registry/API record")
    dims["identity_confidence"] = seal("identity_confidence", None, "set by entity-resolution check (ORCID/id/name)")

    available = [v["score"] for v in dims.values() if v["score"] is not None]
    priority = round(sum(available) / len(available), 2) if available else None
    mandatory_block = eligibility["iranian_eligibility"]["status"] == "likely_ineligible"
    return {
        "dimensions": dims,
        "priority_score": priority,
        "degree_track": detected_track,
        "target_tracks": list(tracks),
        "mandatory_restriction": mandatory_block,
        "mandatory_restriction_reason": eligibility["iranian_eligibility"]["evidence"] if mandatory_block else None,
        "research_tags": research,
        "funding_signals": funding,
        "eligibility_signals": eligibility,
        "deadline_signals": deadlines,
    }


def build_claim_records(candidate: dict[str, Any], source_id: str, source_url: str, access_date: str) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    name = candidate.get("name") or ""
    claims.append({
        "field_name": "record_exists",
        "claim_text": f"{source_id} lists '{name}'",
        "source_url": source_url,
        "excerpt": (candidate.get("summary") or name)[:600],
        "access_date": access_date,
        "verification_status": "unverified",
    })
    for ev in candidate.get("evidence") or []:
        u = ev.get("url") or source_url
        ex = (ev.get("excerpt") or "")[:800]
        if ex:
            claims.append({
                "field_name": ev.get("field_name") or "source_excerpt",
                "claim_text": f"Source text mentions: {ex[:240]}",
                "source_url": u,
                "excerpt": ex,
                "access_date": ev.get("access_date") or access_date,
                "verification_status": "unverified",
            })
    rel = candidate.get("relevance") or {}
    for comp in (rel.get("funding_signals") or {}).get("components") or []:
        claims.append({
            "field_name": "funding",
            "claim_text": f"Funding signal: {comp['label']}",
            "source_url": source_url,
            "excerpt": comp.get("excerpt", "")[:800],
            "access_date": access_date,
            "verification_status": "unverified",
        })
    for dl in rel.get("deadline_signals") or []:
        claims.append({
            "field_name": "deadline",
            "claim_text": f"Deadline mentioned: {dl['date']} {dl.get('time') or ''} {dl.get('timezone') or ''}".strip(),
            "source_url": source_url,
            "excerpt": dl.get("excerpt", "")[:800],
            "access_date": access_date,
            "verification_status": "unverified",
        })
    deg = ((rel.get("eligibility_signals") or {}).get("degree_level") or {})
    for ev in deg.get("evidence") or []:
        claims.append({
            "field_name": "degree_track",
            "claim_text": f"Degree track signal: {ev.get('track')}",
            "source_url": source_url,
            "excerpt": (ev.get("excerpt") or "")[:800],
            "access_date": access_date,
            "verification_status": "unverified",
        })
    return claims
