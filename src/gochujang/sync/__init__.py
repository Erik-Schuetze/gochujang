"""Snapshot publisher for the Gochujang -> observatory synchronization bridge.

This package is deliberately stdlib-only.  It reads the canonical SQLite
database with the backup API, sanitizes a copy, describes it with the canonical
manifest from ``docs/SYNC.md`` and uploads it over authenticated HTTPS.  It is
a separate process from the research loop and never writes the canonical
database.
"""

from __future__ import annotations

PROTOCOL_VERSION = 1
FORMAT = "gochujang-research-snapshot"
FORMAT_VERSION = 1
SANITIZATION_VERSION = 2
SANITIZATION_RULES = (
    "drop-session-pid",
    "strip-model-host-port",
    "redact-absolute-paths",
    "sanitize-traversal-paths",
    "scan-all-database-text",
    "scan-manifest",
    "decode-percent-and-base64-secrets",
    "research-scoped-status",
)
SOURCE_ID_PREFIX = "src-"

__all__ = [
    "PROTOCOL_VERSION",
    "FORMAT",
    "FORMAT_VERSION",
    "SANITIZATION_VERSION",
    "SANITIZATION_RULES",
    "SOURCE_ID_PREFIX",
]
