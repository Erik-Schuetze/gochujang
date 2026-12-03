"""Read-only replicated generation support.

Each request reads ``current.json`` once and pins that generation for its whole
lifetime.  Database, status export and artifact bodies then come from the same
immutable generation directory, so a concurrent activation can never produce a
mixed response.
"""

from __future__ import annotations

import json
import os
import re
import stat as stat_mod
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from .. import util
from .artifacts import (ArtifactError, ArtifactForbidden, ArtifactHandle,
                        ArtifactNotFound, content_type, iso_mtime)
from .serialize import age_seconds

GENERATION_RE = re.compile(r"^g-[0-9]{10}-[a-f0-9]{16}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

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

    db_path = generation_dir / "snapshot" / "gochu.db"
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


class ReplicaArtifactRegistry:
    """Resolve artifacts by recorded content hash, never by recorded path."""

    def __init__(self, view: ReplicaView):
        self.view = view
        self.root = view.root.resolve()
        self.artifacts_dir = view.artifacts_dir

    def _sha(self, row: dict[str, Any]) -> str:
        raw = row.get("hash")
        if not isinstance(raw, str):
            raise ArtifactForbidden("artifact has no recorded content hash")
        digest = raw.strip().lower()
        if not SHA256_RE.fullmatch(digest):
            raise ArtifactForbidden("artifact content hash is not a SHA-256 hex value")
        return digest

    def _path(self, row: dict[str, Any]) -> Path:
        path = self.artifacts_dir / self._sha(row)
        if not util.is_within(path, self.root):
            raise ArtifactForbidden("artifact blob escapes the replica root")
        return path

    def describe(self, row: dict[str, Any]) -> dict[str, Any]:
        name = str(row.get("name") or row.get("id") or "artifact")
        media, inline = content_type(name)
        out: dict[str, Any] = {
            "content_type": media,
            "inline": inline,
            "content_url": f"/v1/artifacts/{row.get('id')}/content",
            "retrievable": False,
        }
        try:
            path = self._path(row)
            info = path.lstat()
            if stat_mod.S_ISLNK(info.st_mode):
                out["reason"] = "artifact blob is a symlink"
                return out
            if not stat_mod.S_ISREG(info.st_mode):
                out["reason"] = "artifact blob is not a regular file"
                return out
            if not os.access(path, os.R_OK):
                out["reason"] = "artifact blob is not readable"
                return out
            out.update({
                "retrievable": True,
                "size_on_disk": info.st_size,
                "modified_at": iso_mtime(path),
            })
        except ArtifactError as exc:
            out["reason"] = str(exc)
        except OSError as exc:
            out["reason"] = ("artifact blob is unavailable: "
                             f"{exc.strerror or type(exc).__name__}")
        return out

    def etag(self, row: dict[str, Any], handle: ArtifactHandle) -> str:
        return f'W/"{handle.size}-{handle.st_mtime_ns}"'

    @contextmanager
    def open(self, row: dict[str, Any]) -> Iterator[ArtifactHandle]:
        path = self._path(row)
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            message = f"cannot open artifact blob: {exc.strerror or exc}"
            if getattr(exc, "errno", None) == 2:
                raise ArtifactNotFound(message) from exc
            raise ArtifactForbidden(message) from exc
        try:
            info = os.fstat(fd)
            if not stat_mod.S_ISREG(info.st_mode):
                raise ArtifactForbidden("artifact blob is not a regular file")
            try:
                actual = Path(os.readlink(f"/proc/self/fd/{fd}")).resolve()
                if not util.is_within(actual, self.root):
                    raise ArtifactForbidden(
                        "opened artifact blob is outside the replica root")
            except OSError:
                pass
            handle = ArtifactHandle(fd=fd, size=info.st_size,
                                    st_mtime_ns=info.st_mtime_ns)
            try:
                yield handle
            finally:
                handle.close()
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
