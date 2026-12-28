"""Default discovery source registry (seed definitions; no secrets stored here)."""
from __future__ import annotations

from typing import Any

DEFAULT_SOURCES: list[dict[str, Any]] = [
    {
        "id": "ror", "organization": "Research Organization Registry (ROR)", "website": "https://ror.org/",
        "source_type": "academic_metadata", "supported_entities": ["university"], "coverage": "Global research organizations",
        "official": 0, "connector": "ror", "access_requirements": "Public API; no key required",
        "rate_limit": "1 request/sec recommended", "schedule_days": 30, "enabled": 1, "reliability": "high",
        "api_key_env": "", "config": {"default_query": "university"},
    },
    {
        "id": "openalex_institutions", "organization": "OpenAlex", "website": "https://openalex.org/",
        "source_type": "academic_metadata", "supported_entities": ["university"], "coverage": "Global institutions",
        "official": 0, "connector": "openalex_institutions", "access_requirements": "Public API; optional mailto for polite pool",
        "rate_limit": "10 requests/sec; polite pool with mailto", "schedule_days": 30, "enabled": 1, "reliability": "high",
        "api_key_env": "OPENALEX_MAILTO", "config": {"default_query": "university"},
    },
    {
        "id": "openalex_authors", "organization": "OpenAlex", "website": "https://openalex.org/",
        "source_type": "academic_metadata", "supported_entities": ["professor"], "coverage": "Global researchers",
        "official": 0, "connector": "openalex_authors", "access_requirements": "Public API; optional mailto",
        "rate_limit": "10 requests/sec; polite pool with mailto", "schedule_days": 7, "enabled": 1, "reliability": "high",
        "api_key_env": "OPENALEX_MAILTO", "config": {"default_query": "machine learning computer vision"},
    },
    {
        "id": "openalex_works", "organization": "OpenAlex", "website": "https://openalex.org/",
        "source_type": "academic_metadata", "supported_entities": ["research_output"], "coverage": "Global publications",
        "official": 0, "connector": "openalex_works", "access_requirements": "Public API; optional mailto",
        "rate_limit": "10 requests/sec", "schedule_days": 7, "enabled": 1, "reliability": "high",
        "api_key_env": "OPENALEX_MAILTO", "config": {"default_query": "machine learning computer vision"},
    },
    {
        "id": "semantic_scholar", "organization": "Semantic Scholar", "website": "https://www.semanticscholar.org/",
        "source_type": "academic_metadata", "supported_entities": ["professor"],
        "official": 0, "connector": "semantic_scholar_authors", "access_requirements": "Public API; strict rate limit; 429 possible",
        "rate_limit": "Shared unauthenticated pool; low rate", "schedule_days": 14, "enabled": 0, "reliability": "medium",
        "api_key_env": "SEMANTIC_SCHOLAR_API_KEY", "config": {"default_query": "machine learning"},
        "coverage": "Author-name lookup without API key; topic->paper->author discovery with SEMANTIC_SCHOLAR_API_KEY",
    },
    {
        "id": "orcid", "organization": "ORCID", "website": "https://orcid.org/",
        "source_type": "official_researcher", "supported_entities": ["professor"], "coverage": "Public ORCID records",
        "official": 0, "connector": "orcid_search", "access_requirements": "Public expanded search API; some records are private",
        "rate_limit": "Public API polite use", "schedule_days": 14, "enabled": 1, "reliability": "high",
        "api_key_env": "", "config": {"default_query": "machine learning"},
    },
    {
        "id": "crossref", "organization": "Crossref", "website": "https://www.crossref.org/",
        "source_type": "academic_metadata", "supported_entities": ["research_output"], "coverage": "Publication metadata and funders",
        "official": 0, "connector": "crossref_works", "access_requirements": "Public REST API; optional CROSSREF_MAILTO or OPENALEX_MAILTO for polite pool",
        "rate_limit": "Polite pool with User-Agent", "schedule_days": 14, "enabled": 1, "reliability": "high",
        "api_key_env": "", "config": {"default_query": "machine learning computer vision"},
    },
    {
        "id": "euraxess", "organization": "EURAXESS", "website": "https://euraxess.ec.europa.eu/",
        "source_type": "research_platform", "supported_entities": ["research_position"], "coverage": "European research jobs (PhD facet + client-side track/topic filtering)",
        "official": 1, "connector": "euraxess_jobs", "access_requirements": "Public website; GET keywords ignored by site (filtered locally); HTTP 403 possible",
        "rate_limit": "Low volume; no access-control bypass", "schedule_days": 2, "enabled": 1, "reliability": "medium",
        "api_key_env": "", "config": {"default_query": "machine learning"},
    },
]
