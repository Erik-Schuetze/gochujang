"""Local publisher state: source identity, sequence, pending upload, cache.

Everything here lives under ``state/publish/`` (0700) and is excluded from
publication by construction: the publisher exports only the snapshot database,
the sanitized status export and registered artifact bodies.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .. import util
from ..paths import Paths
from . import SOURCE_ID_PREFIX
from .canonical import SOURCE_ID_RE, rfc3339_now

STATE_FILE = "state.json"
PENDING_FILE = "pending.json"
UPLOADED_FILE = "uploaded.json"
LOCK_FILE = "publish.lock"
PENDING_DIR = "pending"
ABANDONED_DIR = "abandoned"


class PublishLocked(RuntimeError):
    """Another publisher process holds the lock."""


def publish_root(paths: Paths) -> Path:
    root = paths.state / "publish"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"publisher state is unreadable: {path.name}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    util.atomic_write(path, json.dumps(value, indent=2, sort_keys=True) + "\n",
                      mode=0o600)


def load_state(paths: Paths) -> dict[str, Any]:
    root = publish_root(paths)
    path = root / STATE_FILE
    data = _read_json(path)
    if not isinstance(data, dict):
        data = {
            "source_id": SOURCE_ID_PREFIX + secrets.token_hex(16),
            "sequence": 0,
            "last_generation_id": None,
            "last_result": None,
            "last_attempt": None,
            "updated_at": rfc3339_now(),
        }
        _write_json(path, data)
        return data
    source_id = str(data.get("source_id") or "")
    if not SOURCE_ID_RE.fullmatch(source_id):
        raise RuntimeError(
            "publisher state has an invalid source_id; refusing to derive a new "
            "identity silently (a human must resolve this)")
    try:
        sequence = int(data.get("sequence") or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("publisher state has an invalid sequence") from exc
    data["sequence"] = max(0, sequence)
    return data


def save_state(paths: Paths, state: dict[str, Any]) -> None:
    state["updated_at"] = rfc3339_now()
    _write_json(publish_root(paths) / STATE_FILE, state)


def load_pending(paths: Paths) -> dict[str, Any] | None:
    data = _read_json(publish_root(paths) / PENDING_FILE)
    if data is None:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("manifest"), dict):
        raise RuntimeError("publisher pending state is malformed")
    return data


def save_pending(paths: Paths, pending: dict[str, Any]) -> None:
    _write_json(publish_root(paths) / PENDING_FILE, pending)


def clear_pending(paths: Paths, *, remove_files: bool = True) -> None:
    root = publish_root(paths)
    pending = None
    try:
        pending = _read_json(root / PENDING_FILE)
    except RuntimeError:
        pending = None
    if remove_files and isinstance(pending, dict):
        generation = pending.get("generation_id")
        if isinstance(generation, str) and generation:
            _remove_tree(root / PENDING_DIR / generation)
    try:
        (root / PENDING_FILE).unlink()
    except OSError:
        pass


def abandon_pending(paths: Paths, reason: str) -> Path | None:
    """Move the pending generation aside for inspection; never upload it again."""
    root = publish_root(paths)
    pending_path = root / PENDING_FILE
    data = _read_json(pending_path)
    if not isinstance(data, dict):
        return None
    generation = data.get("generation_id")
    if not isinstance(generation, str) or not generation:
        generation = "unknown"
    stamp = rfc3339_now().replace(":", "").replace("-", "")
    target = root / ABANDONED_DIR / f"{generation}-{stamp}"
    target.parent.mkdir(parents=True, exist_ok=True)
    pending_dir = root / PENDING_DIR / generation
    try:
        if pending_dir.exists():
            os.replace(pending_dir, target)
        else:
            target.mkdir(parents=True, exist_ok=True)
        _write_json(target / "reason.json", {"reason": reason,
                                             "abandoned_at": rfc3339_now()})
    except OSError:
        pass
    try:
        pending_path.unlink()
    except OSError:
        pass
    return target


def pending_generation_dir(paths: Paths, generation_id: str) -> Path:
    return publish_root(paths) / PENDING_DIR / generation_id


def load_uploaded(paths: Paths) -> dict[str, Any]:
    data = _read_json(publish_root(paths) / UPLOADED_FILE)
    return data if isinstance(data, dict) else {}


def save_uploaded(paths: Paths, cache: dict[str, Any]) -> None:
    _write_json(publish_root(paths) / UPLOADED_FILE, cache)


def remember_uploaded(cache: dict[str, Any], sha256: str, size: int | None) -> None:
    cache[sha256] = {"size": size, "uploaded_at": rfc3339_now()}


def _remove_tree(path: Path) -> None:
    import shutil

    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


@contextmanager
def publisher_lock(paths: Paths) -> Iterator[None]:
    root = publish_root(paths)
    handle = open(root / LOCK_FILE, "a+")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PublishLocked("another publisher is already running") from exc
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def lock_is_held(paths: Paths) -> bool:
    root = publish_root(paths)
    handle = open(root / LOCK_FILE, "a+")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    finally:
        handle.close()
