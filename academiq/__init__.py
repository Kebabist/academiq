"""academiq — self-hosted professor outreach tracker (Academiq)."""

from importlib import metadata as _metadata

try:
    __version__ = _metadata.version("academiq")
except _metadata.PackageNotFoundError:  # source checkout without installed metadata
    __version__ = "0.2.0"
