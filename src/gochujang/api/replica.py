"""Read-only replicated generation support.

Each request reads ``current.json`` once and pins that generation for its whole
lifetime.  Database, status export and artifact bodies then come from the same
immutable generation directory, so a concurrent activation can never produce a
mixed response.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import util
from .artifacts import HashBlobRegistry
from .serialize import age_seconds

GENERATION_RE = re.compile(r"^g-[0-9]{10}-[a-f0-9]{16}$")

# A fresh export can still describe an active harness.  A replica cannot know
# that it is active *now*, so it reports the last value instead of claiming it.
ACTIVE_STATES = {"running", "thinking", "acting", "restoring", "repairing",
                 "paused", "starting"}


class ReplicaUnavailable(RuntimeError):
    """``current.json`` or its pinned generation cannot be read."""


@dataclass(frozen=True)
class ReplicaView:
    root: Path
    generation_id: str
    generation_dir: Path
    db_path: Path
    status_path: Path
    artifacts_dir: Path
    current: dict[str, Any]
    manifest: dict[str, Any] | None
    sync_stale_seconds: int
    source_id: str | None
    sequence: int | None
    schema_version: int | None
    snapshot_created_at: str | None
    received_at: str | None
    artifact_count: int

    def sync(self) -> dict[str, Any]:
        age = age_seconds(self.received_at)
        stale = True if age is None else age > self.sync_stale_seconds
        return {
            "mode": "replica",
            "available": True,
            "source_id": self.source_id,
            "generation_id": self.generation_id,
            "sequence": self.sequence,
            "schema_version": self.schema_version,
            "snapshot_created_at": self.snapshot_created_at,
            "received_at": self.received_at,
            "age_seconds": round(age, 3) if age is not None else None,
            "stale": stale,
            "stale_after_seconds": self.sync_stale_seconds,
            "artifact_count": self.artifact_count,
        }


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None


def _first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def _mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(
            timespec="seconds")
    except OSError:
        return None


def pin(root: Path, sync_stale_seconds: int) -> ReplicaView:
    root = Path(root).expanduser()
    current_path = root / "current.json"
    if not current_path.is_file():
        raise ReplicaUnavailable(
            f"replica root has no current.json: {root}")
    current = _load_json(current_path)
    if not isinstance(current, dict):
        raise ReplicaUnavailable("current.json is not a JSON object")

    nested = current.get("generation")
    generation_id = (current.get("generation_id")
                     or (nested.get("id") if isinstance(nested, dict) else None))
    if not isinstance(generation_id, str) or not GENERATION_RE.fullmatch(generation_id):
        raise ReplicaUnavailable("current.json has an invalid generation_id")

    generation_dir = root / "generations" / generation_id
    try:
        generation_dir.resolve().relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise ReplicaUnavailable("generation directory escapes the replica root") from exc
    if not generation_dir.is_dir():
        raise ReplicaUnavailable(
            f"pinned generation directory is missing: {generation_id}")

    db_path = generation_dir / "snapshot" / "gochujang.db"
    if not db_path.is_file():
        raise ReplicaUnavailable(
            f"pinned generation has no snapshot database: {generation_id}")
    status_path = generation_dir / "status" / "status.json"
    artifacts_dir = root / "artifacts"

    manifest = _load_json(generation_dir / "manifest.json")
    if not isinstance(manifest, dict):
        manifest = None

    manifest_status = manifest.get("status") if isinstance(manifest, dict) else None
    manifest_counts = manifest.get("counts") if isinstance(manifest, dict) else None
    source_id = (_first(current, "source_id")
                 or (manifest.get("source_id") if manifest else None))
    sequence_raw = (_first(current, "sequence")
                    or (manifest.get("sequence") if manifest else None))
    try:
        sequence = int(sequence_raw) if sequence_raw is not None else None
    except (TypeError, ValueError):
        sequence = None
    schema_raw = (_first(current, "schema_version")
                  or (manifest.get("schema_version") if manifest else None))
    try:
        schema_version = int(schema_raw) if schema_raw is not None else None
    except (TypeError, ValueError):
        schema_version = None

    snapshot_created_at = (
        _first(current, "snapshot_created_at", "created_at")
        or (manifest.get("created_at") if manifest else None))
    received_at = _first(current, "received_at", "activated_at", "committed_at",
                         "updated_at")
    if received_at is None and isinstance(manifest_status, dict):
        received_at = manifest_status.get("generated_at")
    if received_at is None:
        received_at = _mtime_iso(current_path)

    artifact_count_raw = _first(current, "artifact_count")
    if artifact_count_raw is None and isinstance(manifest_counts, dict):
        artifact_count_raw = manifest_counts.get("artifacts")
    try:
        artifact_count = int(artifact_count_raw) if artifact_count_raw is not None else 0
    except (TypeError, ValueError):
        artifact_count = 0

    return ReplicaView(
        root=root,
        generation_id=generation_id,
        generation_dir=generation_dir,
        db_path=db_path,
        status_path=status_path,
        artifacts_dir=artifacts_dir,
        current=current,
        manifest=manifest,
        sync_stale_seconds=int(sync_stale_seconds),
        source_id=str(source_id) if source_id is not None else None,
        sequence=sequence,
        schema_version=schema_version,
        snapshot_created_at=(str(snapshot_created_at)
                             if snapshot_created_at is not None else None),
        received_at=str(received_at) if received_at is not None else None,
        artifact_count=artifact_count,
    )


class ReplicaArtifactRegistry(HashBlobRegistry):
    """Resolve artifacts by recorded content hash, never by recorded path.

    When a manifest entry describes why an artifact's bytes are unavailable,
    that status and reason are surfaced to API clients instead of a generic
    404.  Only released artifacts appear in a published generation at all.
    """

    def __init__(self, view: ReplicaView):
        super().__init__(view.root.resolve(), view.artifacts_dir,
                         label="artifact blob")
        self.view = view
        entries = (view.manifest or {}).get("artifacts")
        self._availability: dict[str, dict[str, Any]] = {}
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id"):
                    self._availability[str(entry["id"])] = entry

    def describe(self, row: dict[str, Any]) -> dict[str, Any]:
        out = super().describe(row)
        if not out.get("retrievable"):
            entry = self._availability.get(str(row.get("id") or ""))
            if entry:
                status = entry.get("status")
                reason = entry.get("reason")
                if status:
                    out["status"] = str(status)
                if reason:
                    out["reason"] = str(reason)
        return out
