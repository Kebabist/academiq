"""Connector registry: maps source connector names to implementations."""
from __future__ import annotations

from .base import BaseConnector, ConnectorError, ConnectorContext
from .openalex import OpenAlexAuthorsConnector, OpenAlexInstitutionsConnector, OpenAlexWorksConnector
from .ror import RorConnector
from .semantic_scholar import SemanticScholarAuthorsConnector
from .orcid import OrcidSearchConnector
from .crossref import CrossrefWorksConnector
from .euraxess import EuraxessJobsConnector
from .official_pages import OfficialPageConnector
from .rss_feed import RssFeedConnector

CONNECTORS: dict[str, type[BaseConnector]] = {
    "ror": RorConnector,
    "openalex_institutions": OpenAlexInstitutionsConnector,
    "openalex_authors": OpenAlexAuthorsConnector,
    "openalex_works": OpenAlexWorksConnector,
    "semantic_scholar_authors": SemanticScholarAuthorsConnector,
    "orcid_search": OrcidSearchConnector,
    "crossref_works": CrossrefWorksConnector,
    "euraxess_jobs": EuraxessJobsConnector,
    "official_page": OfficialPageConnector,
    "rss_feed": RssFeedConnector,
}


def get_connector(name: str, source_id: str = "", config: dict | None = None) -> BaseConnector:
    cls = CONNECTORS.get(name)
    if cls is None:
        raise ConnectorError(f"Unknown connector: {name}")
    return cls(source_id=source_id, config=config or {})


__all__ = ["BaseConnector", "ConnectorError", "ConnectorContext", "CONNECTORS", "get_connector"]
