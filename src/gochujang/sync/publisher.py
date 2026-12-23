"""Publication orchestration: snapshot -> manifest -> idempotent upload."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import util
from ..artifact_store import ArtifactStore, ArtifactStoreError
from ..paths import Paths
from .canonical import rfc3339_now, verify
from .client import IngestClient, IngestError
from .config import PublishSettings
from .manifest import build_manifest
from .snapshot import (SanitizationError, SnapshotError, build_snapshot,
                       remove_build_dir, scan_manifest)
from .state import (PublishLocked, abandon_pending, clear_pending,
                    load_pending, load_state, load_uploaded,
                    pending_generation_dir, publish_root, publisher_lock,
                    remember_uploaded, save_pending, save_state, save_uploaded)


class PendingChanged(RuntimeError):
    """A staged pending generation no longer matches its manifest."""


@dataclass
class PublishOutcome:
    ok: bool
    state: str
    dry_run: bool = False
    generation_id: str | None = None
    sequence: int | None = None
    manifest_sha256: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    uploaded_artifacts: list[str] = field(default_factory=list)
    skipped_artifacts: list[str] = field(default_factory=list)
    missing_artifacts: list[str] = field(default_factory=list)
    error: str | None = None
    code: str | None = None
    retryable: bool = False
    hits: list[dict[str, Any]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "state": self.state,
            "dry_run": self.dry_run,
            "generation_id": self.generation_id,
            "sequence": self.sequence,
            "manifest_sha256": self.manifest_sha256,
            "counts": self.counts,
            "artifacts": {
                "uploaded": self.uploaded_artifacts,
                "skipped": self.skipped_artifacts,
                "missing": self.missing_artifacts,
            },
            "error": self.error,
            "code": self.code,
            "retryable": self.retryable,
            "denylist_hits": self.hits,
            "detail": self.detail,
        }


def _as_set(value: Any) -> set[str]:
    if isinstance(value, dict):
        value = list(value.keys())
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(item) for item in value if item}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class Publisher:
    def __init__(self, paths: Paths, settings: PublishSettings):
        self.paths = paths
        self.settings = settings

    # ----------------------------------------------------------------- entry
    def publish(self, *, dry_run: bool = False, force: bool = False,
                trigger: str = "manual") -> PublishOutcome:
        if dry_run:
            return self._dry_run(trigger=trigger)
        try:
            with publisher_lock(self.paths):
                outcome = self._publish_locked(force=force, trigger=trigger)
        except PublishLocked as exc:
            return PublishOutcome(ok=True, state="busy", detail={"reason": str(exc)})
        self._record_attempt(outcome, trigger)
        return outcome

    def _record_attempt(self, outcome: PublishOutcome, trigger: str) -> None:
        """Persist the latest attempt so a detached failure is not invisible.

        ``last_result`` records the last *successful* generation.  Without this
        separate field a denylist or snapshot abort left ``state.json`` frozen
        at the last success, which looked like publication had simply stopped.
        """
        try:
            state = load_state(self.paths)
            state["last_attempt"] = {
                "at": rfc3339_now(),
                "ok": outcome.ok,
                "state": outcome.state,
                "code": outcome.code,
                "trigger": trigger,
                "error": (outcome.error or "")[:500] or None,
                "denylist_hits": len(outcome.hits),
            }
            save_state(self.paths, state)
        except Exception:  # noqa: BLE001 - diagnostics must not mask the result
            pass

    def _publish_locked(self, *, force: bool, trigger: str) -> PublishOutcome:
        state = load_state(self.paths)
        pending = None
        if force:
            abandon_pending(self.paths, "forced fresh generation")
        else:
            pending = load_pending(self.paths)
            if pending is not None:
                try:
                    self._validate_pending(pending)
                except PendingChanged as exc:
                    abandon_pending(self.paths, str(exc))
                    pending = None
        if pending is not None:
            return self._upload_pending(pending, state, trigger=trigger)
        return self._create_generation(state, trigger=trigger)

    # --------------------------------------------------------------- staging
    def _validate_pending(self, pending: dict[str, Any]) -> None:
        manifest = pending.get("manifest")
        if not isinstance(manifest, dict):
            raise PendingChanged("pending manifest is missing")
        ok, _digest, _expected = verify(manifest)
        if not ok:
            raise PendingChanged("pending manifest identity does not verify")
        generation = str(pending.get("generation_id") or "")
        if manifest.get("generation_id") != generation:
            raise PendingChanged("pending generation id does not match manifest")
        staging = pending_generation_dir(self.paths, generation)
        for key, relative in (("snapshot", "snapshot/gochujang.db"),
                              ("status", "status/status.json")):
            info = manifest.get(key) or {}
            path = staging / relative
            if not path.exists():
                raise PendingChanged(f"pending {key} file is missing")
            if int(info.get("size", -1)) != path.stat().st_size:
                raise PendingChanged(f"pending {key} size does not match manifest")
            if util.sha256_file(path) != info.get("sha256"):
                raise PendingChanged(f"pending {key} hash does not match manifest")

    def _create_generation(self, state: dict[str, Any],
                           *, trigger: str) -> PublishOutcome:
        root = publish_root(self.paths)
        build_dir = Path(tempfile.mkdtemp(prefix="build-", dir=root))
        try:
            result = build_snapshot(
                self.paths, artifact_roots=self.settings.artifact_roots,
                status_stale_seconds=self.settings.status_stale_seconds,
                build_dir=build_dir)
        except SanitizationError as exc:
            remove_build_dir(build_dir)
            return PublishOutcome(ok=False, state="denylist_abort",
                                  error=str(exc), code="denylist_hit",
                                  hits=exc.hits)
        except SnapshotError as exc:
            remove_build_dir(build_dir)
            return PublishOutcome(ok=False, state="snapshot_failed",
                                  error=str(exc), code="snapshot_failed")

        sequence = int(state.get("sequence") or 0) + 1
        manifest = build_manifest(
            result, source_id=str(state["source_id"]), sequence=sequence,
            source_version=self.settings.source_version)
        ok, digest, _expected = verify(manifest)
        if not ok:
            remove_build_dir(build_dir)
            return PublishOutcome(ok=False, state="manifest_invalid",
                                  error="manifest identity did not verify",
                                  code="manifest_invalid")
        manifest_hits = scan_manifest(manifest)
        if manifest_hits:
            remove_build_dir(build_dir)
            return PublishOutcome(
                ok=False, state="denylist_abort",
                error=("publication aborted: manifest still matches the "
                       f"denylist ({len(manifest_hits)} hit(s))"),
                code="denylist_hit", hits=manifest_hits)
        generation = str(manifest["generation_id"])
        staging = pending_generation_dir(self.paths, generation)
        staging.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(build_dir, staging)
        except OSError:
            import shutil

            shutil.move(str(build_dir), str(staging))
        result = result.relocated(staging)

        state["sequence"] = sequence
        save_state(self.paths, state)
        pending = {
            "manifest": manifest,
            "generation_id": generation,
            "sequence": sequence,
            "begun": False,
            "created_at": rfc3339_now(),
            "trigger": trigger,
        }
        save_pending(self.paths, pending)
        outcome = self._upload_pending(pending, state, trigger=trigger)
        outcome.manifest_sha256 = outcome.manifest_sha256 or digest
        outcome.detail = dict(outcome.detail or {})
        outcome.detail["artifact_recovery"] = result.artifact_recovery
        return outcome

    # ---------------------------------------------------------------- upload
    def _artifact_source(self, entry: dict[str, Any]) -> Path:
        """Return the immutable stored blob for a manifest artifact.

        Uploads never read the mutable recorded path.  The hash and size in the
        manifest identify the exact protected blob produced by the snapshot.
        """
        sha = str(entry.get("sha256") or "")
        expected_size = _as_int(entry.get("size"))
        store = ArtifactStore(self.paths.artifact_store)
        try:
            state = store.blob_status(sha, expected_size)
            if state != "present":
                raise PendingChanged(
                    f"artifact {entry.get('id')} is no longer uploadable: "
                    f"protected blob is {state}")
            return store.blob_path(sha)
        except ArtifactStoreError as exc:
            raise PendingChanged(
                f"artifact {entry.get('id')} is no longer uploadable: {exc}") from exc

    def _upload_pending(self, pending: dict[str, Any], state: dict[str, Any],
                        *, trigger: str) -> PublishOutcome:
        try:
            self._validate_pending(pending)
        except PendingChanged as exc:
            abandon_pending(self.paths, str(exc))
            return PublishOutcome(ok=False, state="pending_invalid",
                                  error=str(exc), code="pending_invalid",
                                  retryable=True)

        manifest = pending["manifest"]
        generation = str(pending["generation_id"])
        sequence = int(manifest["sequence"])
        manifest_sha = manifest.get("manifest_sha256")
        staging = pending_generation_dir(self.paths, generation)
        client = IngestClient(self.settings)

        try:
            remote: dict[str, Any] | None = None
            if pending.get("begun"):
                remote = client.get_generation(generation)
            if remote is None:
                remote = client.begin(manifest)
                pending["begun"] = True
                save_pending(self.paths, pending)

            remote_state = str(remote.get("state") or "")
            if remote.get("duplicate") or remote_state == "active":
                return self._finalize(pending, state, sequence=sequence,
                                      uploaded=[], skipped=[], trigger=trigger,
                                      commit=remote)
            if remote_state == "failed":
                abandon_pending(self.paths, "receiver marked the generation failed")
                return PublishOutcome(
                    ok=False, state="remote_failed", generation_id=generation,
                    sequence=sequence, manifest_sha256=manifest_sha,
                    code="remote_generation_failed",
                    error="receiver marked the pending generation failed",
                    detail={"remote": remote})

            present = remote.get("present") if isinstance(remote.get("present"), dict) else {}
            snapshot_present = bool(remote.get("snapshot_present")
                                    or present.get("snapshot"))
            status_present = bool(remote.get("status_present")
                                  or present.get("status"))
            missing = _as_set(remote.get("missing_artifacts"))
            existing = _as_set(remote.get("existing_artifacts"))

            if not snapshot_present:
                client.upload_snapshot(generation,
                                       staging / "snapshot" / "gochujang.db",
                                       int(manifest["snapshot"]["size"]))
            if not status_present:
                client.upload_status(generation,
                                     staging / "status" / "status.json",
                                     int(manifest["status"]["size"]))

            cache = load_uploaded(self.paths)
            uploaded: list[str] = []
            skipped: list[str] = []
            missing_manifest: list[str] = []
            for entry in manifest.get("artifacts", []):
                if entry.get("missing"):
                    missing_manifest.append(str(entry.get("id")))
                    continue
                sha = str(entry.get("sha256") or "")
                if not sha:
                    continue
                if sha in existing:
                    skipped.append(sha)
                    remember_uploaded(cache, sha, _as_int(entry.get("size")))
                    continue
                if sha in missing:
                    source = self._artifact_source(entry)
                    client.upload_artifact(sha, source, int(entry["size"]))
                    remember_uploaded(cache, sha, _as_int(entry.get("size")))
                    uploaded.append(sha)
                    continue
                if sha in cache:
                    # The local cache says the receiver already has this blob.
                    skipped.append(sha)
                    continue
                source = self._artifact_source(entry)
                client.upload_artifact(sha, source, int(entry["size"]))
                remember_uploaded(cache, sha, _as_int(entry.get("size")))
                uploaded.append(sha)
            save_uploaded(self.paths, cache)

            commit = client.commit(generation)
            return self._finalize(pending, state, sequence=sequence,
                                  uploaded=uploaded, skipped=skipped,
                                  missing=missing_manifest, trigger=trigger,
                                  commit=commit)
        except PendingChanged as exc:
            abandon_pending(self.paths, str(exc))
            return PublishOutcome(ok=False, state="artifact_changed",
                                  generation_id=generation, sequence=sequence,
                                  manifest_sha256=manifest_sha,
                                  error=str(exc), code="artifact_changed",
                                  retryable=True)
        except IngestError as exc:
            return self._handle_ingest_error(exc, pending, state,
                                             generation=generation,
                                             sequence=sequence,
                                             manifest_sha=manifest_sha)
        except OSError as exc:
            return PublishOutcome(ok=False, state="upload_failed",
                                  generation_id=generation, sequence=sequence,
                                  manifest_sha256=manifest_sha,
                                  error=f"{type(exc).__name__}: {exc}",
                                  code="upload_failed", retryable=True)

    def _handle_ingest_error(self, exc: IngestError, pending: dict[str, Any],
                             state: dict[str, Any], *, generation: str,
                             sequence: int,
                             manifest_sha: str | None = None) -> PublishOutcome:
        body = exc.body if isinstance(exc.body, dict) else {}
        current_sequence = _as_int(body.get("current_sequence"))
        code = exc.code or ""
        detail = {
            "status": exc.status, "code": exc.code,
            "request_id": exc.request_id,
            "current_sequence": current_sequence,
            "current_generation_id": body.get("current_generation_id"),
        }
        if exc.status == 409 and code in ("stale_generation", "sequence_conflict"):
            if current_sequence is not None:
                state["sequence"] = max(int(state.get("sequence") or 0),
                                        current_sequence)
                save_state(self.paths, state)
            abandon_pending(self.paths, f"{code}: {exc}")
            return PublishOutcome(
                ok=False, state=code, generation_id=generation,
                sequence=sequence, manifest_sha256=manifest_sha,
                error=str(exc), code=code,
                retryable=False, detail=detail)
        if exc.status == 409 and code == "source_mismatch":
            # Never replace another installation's history silently.  Human
            # resolution is required; keep the pending generation for inspection.
            return PublishOutcome(
                ok=False, state="source_mismatch", generation_id=generation,
                sequence=sequence, manifest_sha256=manifest_sha,
                error=str(exc), code=code,
                retryable=False, detail=detail)
        state["last_result"] = {
            "ok": False, "code": code, "status": exc.status,
            "generation_id": generation, "sequence": sequence,
            "at": rfc3339_now(), "retryable": exc.retryable,
        }
        save_state(self.paths, state)
        return PublishOutcome(
            ok=False, state="retryable_error" if exc.retryable else "rejected",
            generation_id=generation, sequence=sequence,
            manifest_sha256=manifest_sha, error=str(exc),
            code=code or "ingest_error", retryable=bool(exc.retryable),
            detail=detail)

    def _finalize(self, pending: dict[str, Any], state: dict[str, Any], *,
                  sequence: int, uploaded: list[str], skipped: list[str],
                  trigger: str,
                  missing: list[str] | None = None,
                  commit: dict[str, Any] | None = None) -> PublishOutcome:
        generation = str(pending["generation_id"])
        state["sequence"] = max(int(state.get("sequence") or 0), sequence)
        state["last_generation_id"] = generation
        state["last_result"] = {
            "ok": True, "generation_id": generation, "sequence": sequence,
            "state": "active", "uploaded_artifacts": len(uploaded),
            "skipped_artifacts": len(skipped), "trigger": trigger,
            "at": rfc3339_now(),
        }
        save_state(self.paths, state)
        cache = load_uploaded(self.paths)
        if isinstance(pending.get("manifest"), dict):
            for entry in pending["manifest"].get("artifacts", []):
                sha = entry.get("sha256")
                if sha and not entry.get("missing"):
                    remember_uploaded(cache, str(sha), _as_int(entry.get("size")))
        save_uploaded(self.paths, cache)
        clear_pending(self.paths)
        return PublishOutcome(
            ok=True, state="active", generation_id=generation,
            sequence=sequence, manifest_sha256=pending["manifest"].get("manifest_sha256"),
            uploaded_artifacts=uploaded, skipped_artifacts=skipped,
            missing_artifacts=missing or [],
            detail={"commit": commit or {}})

    # --------------------------------------------------------------- dry run
    def _dry_run(self, *, trigger: str) -> PublishOutcome:
        state = load_state(self.paths)
        build_dir = Path(tempfile.mkdtemp(prefix="dry-run-",
                                          dir=publish_root(self.paths)))
        try:
            result = build_snapshot(
                self.paths, artifact_roots=self.settings.artifact_roots,
                status_stale_seconds=self.settings.status_stale_seconds,
                build_dir=build_dir)
            sequence = int(state.get("sequence") or 0) + 1
            manifest = build_manifest(
                result, source_id=str(state["source_id"]), sequence=sequence,
                source_version=self.settings.source_version)
            ok, _digest, _expected = verify(manifest)
            if not ok:
                return PublishOutcome(ok=False, state="manifest_invalid",
                                      error="manifest identity did not verify",
                                      code="manifest_invalid")
            manifest_hits = scan_manifest(manifest)
            if manifest_hits:
                return PublishOutcome(
                    ok=False, state="denylist_abort", dry_run=True,
                    error=("publication aborted: manifest still matches the "
                           f"denylist ({len(manifest_hits)} hit(s))"),
                    code="denylist_hit", hits=manifest_hits)
            return PublishOutcome(
                ok=True, state="dry_run", dry_run=True,
                generation_id=str(manifest["generation_id"]),
                sequence=sequence,
                manifest_sha256=str(manifest["manifest_sha256"]),
                counts=dict(result.counts),
                missing_artifacts=[entry.id for entry in result.artifacts
                                   if entry.missing],
                detail={"trigger": trigger, "manifest": manifest,
                        "artifact_recovery": result.artifact_recovery})
        except SanitizationError as exc:
            return PublishOutcome(ok=False, state="denylist_abort",
                                  dry_run=True, error=str(exc),
                                  code="denylist_hit", hits=exc.hits)
        except SnapshotError as exc:
            return PublishOutcome(ok=False, state="snapshot_failed",
                                  dry_run=True, error=str(exc),
                                  code="snapshot_failed")
        finally:
            remove_build_dir(build_dir)


def local_status(paths: Paths) -> dict[str, Any]:
    state = load_state(paths)
    pending = load_pending(paths)
    cache = load_uploaded(paths)
    from .state import lock_is_held

    pending_view = None
    if pending is not None:
        pending_view = {
            "generation_id": pending.get("generation_id"),
            "sequence": pending.get("sequence"),
            "begun": bool(pending.get("begun")),
            "created_at": pending.get("created_at"),
            "trigger": pending.get("trigger"),
        }
    return {
        "source_id": state.get("source_id"),
        "sequence": int(state.get("sequence") or 0),
        "last_generation_id": state.get("last_generation_id"),
        "last_result": state.get("last_result"),
        "last_attempt": state.get("last_attempt"),
        "pending": pending_view,
        "uploaded_cache_entries": len(cache),
        "publisher_running": lock_is_held(paths),
    }
