"""Manifest v1 construction (see docs/SYNC.md section 3)."""

from __future__ import annotations

from typing import Any

from . import (FORMAT, FORMAT_VERSION, PROTOCOL_VERSION, SANITIZATION_RULES,
               SANITIZATION_VERSION)
from .canonical import rfc3339_now, seal
from .snapshot import FOREIGN_KEY_TABLES, SnapshotResult


def build_manifest(result: SnapshotResult, *, source_id: str, sequence: int,
                   source_version: str) -> dict[str, Any]:
    status_doc = result.status_doc
    state = status_doc.get("state")
    manifest: dict[str, Any] = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "sequence": int(sequence),
        "source_id": source_id,
        "source_version": source_version,
        "schema_version": int(result.schema_version),
        "created_at": rfc3339_now(),
        "snapshot": {
            "path": "snapshot/gochujang.db",
            "sha256": result.snapshot_sha256,
            "size": int(result.snapshot_size),
            "integrity": "ok",
            "journal_mode": "delete",
        },
        "status": {
            "path": "status/status.json",
            "sha256": result.status_sha256,
            "size": int(result.status_size),
            "generated_at": result.status_generated_at,
            "state": str(state) if state is not None else "unknown",
            "stale_after_seconds": int(
                status_doc.get("stale_after_seconds") or 900),
        },
        "artifacts": [entry.manifest_entry() for entry in result.artifacts],
        # ``counts`` is the raw total the receiver verifies against COUNT(*)
        # in the snapshot database.  ``counts_scope`` records the research
        # view (mock/synthetic plumbing excluded) and what was hidden, so a
        # consumer never has to present raw totals as research activity.
        "counts": {key: int(value) for key, value in result.counts.items()},
        "counts_scope": {
            "research": {key: int(value)
                         for key, value in result.research_counts.items()},
            "excluded": {key: int(value)
                         for key, value in result.excluded_counts.items()},
            "excludes": [
                "sessions.trigger=mock",
                "sessions.model_meta.kind=mock",
                "sessions.mode=synthetic",
                "observations.world=synthetic",
            ],
            # Count only: withheld artifact identities stay local.  This makes
            # the absence visible without publishing ineligible metadata.
            "withheld_artifacts": int(result.withheld_artifacts),
        },
        "validation": {
            "integrity": "ok",
            "foreign_keys": "ok" if result.foreign_keys_ok else "failed",
            "foreign_key_tables": list(FOREIGN_KEY_TABLES),
        },
        "sanitization": {
            "version": SANITIZATION_VERSION,
            "rules": list(SANITIZATION_RULES),
        },
    }
    return seal(manifest)
