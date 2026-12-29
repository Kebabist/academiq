"""Canonical country name normalization (ISO alpha-2/aliases -> full display name)."""
from __future__ import annotations

import csv
from functools import lru_cache
from pathlib import Path

# Built-in fallback for common academic/research countries when CSRankings countries.csv is not cached.
_BUILTIN_ISO2: dict[str, str] = {
    "AE": "United Arab Emirates", "AR": "Argentina", "AT": "Austria", "AU": "Australia",
    "BE": "Belgium", "BG": "Bulgaria", "BR": "Brazil", "CA": "Canada", "CH": "Switzerland",
    "CL": "Chile", "CN": "China", "CO": "Colombia", "CY": "Cyprus", "CZ": "Czechia",
    "DE": "Germany", "DK": "Denmark", "EE": "Estonia", "EG": "Egypt", "ES": "Spain",
    "FI": "Finland", "FR": "France", "GB": "United Kingdom", "GR": "Greece", "HK": "Hong Kong",
    "HR": "Croatia", "HU": "Hungary", "ID": "Indonesia", "IE": "Ireland", "IL": "Israel",
    "IN": "India", "IR": "Iran", "IS": "Iceland", "IT": "Italy", "JP": "Japan",
    "KR": "South Korea", "LT": "Lithuania", "LU": "Luxembourg", "LV": "Latvia", "MA": "Morocco",
    "MX": "Mexico", "MY": "Malaysia", "NL": "Netherlands", "NO": "Norway", "NZ": "New Zealand",
    "PK": "Pakistan", "PL": "Poland", "PT": "Portugal", "QA": "Qatar", "RO": "Romania",
    "RS": "Serbia", "RU": "Russia", "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore",
    "SI": "Slovenia", "SK": "Slovakia", "TH": "Thailand", "TR": "Turkey", "TW": "Taiwan",
    "UA": "Ukraine", "UK": "United Kingdom", "US": "United States", "VN": "Vietnam",
    "ZA": "South Africa",
}

_ALIASES: dict[str, str] = {
    "usa": "United States",
    "u.s.a.": "United States",
    "u.s.": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "u.k.": "United Kingdom",
    "great britain": "United Kingdom",
    "england": "United Kingdom",
    "scotland": "United Kingdom",
    "wales": "United Kingdom",
    "korea, republic of": "South Korea",
    "republic of korea": "South Korea",
    "iran, islamic republic of": "Iran",
    "islamic republic of iran": "Iran",
    "czech republic": "Czechia",
    "turkiye": "Turkey",
    "türkiye": "Turkey",
    "the netherlands": "Netherlands",
    "holland": "Netherlands",
    "swiss confederation": "Switzerland",
    "federal republic of germany": "Germany",
    "people's republic of china": "China",
    "peoples republic of china": "China",
    "hong kong sar": "Hong Kong",
}


@lru_cache(maxsize=1)
def _iso2_map() -> dict[str, str]:
    mapping = dict(_BUILTIN_ISO2)
    cache_file = Path.home() / ".cache" / "academiq" / "csrankings" / "countries.csv"
    if cache_file.exists():
        try:
            with open(cache_file, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    code = (row.get("alpha_2") or "").strip().upper()
                    name = (row.get("name") or "").strip()
                    if code and name and code not in mapping:
                        # Simplify formal UN names like "Iran, Islamic Republic of"
                        mapping[code] = _ALIASES.get(name.lower(), name)
        except Exception:
            pass
    return mapping


def canonical_country(value: str | None) -> str:
    """Map ISO-2 codes and common aliases to one consistent display country name."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) == 2 and raw.isalpha():
        return _iso2_map().get(raw.upper(), raw.upper())
    low = raw.lower()
    if low in _ALIASES:
        return _ALIASES[low]
    return raw


def known_country_names() -> tuple[str, ...]:
    """Return deduplicated canonical country display names for text extraction."""
    seen: dict[str, None] = {}
    for name in _iso2_map().values():
        if name:
            seen[name] = None
    return tuple(seen.keys())
