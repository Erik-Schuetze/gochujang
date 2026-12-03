"""Small dependency-free helpers shared by the harness.

Everything here is deliberately boring: atomic writes, hashes, time, JSON,
and path confinement.  The agent never imports this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def epoch_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    """Short, prefixed, collision-resistant id (8 random bytes)."""
    return f"{prefix}-{secrets.token_hex(8)}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8", "replace"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def file_fingerprint(path: Path) -> dict[str, Any]:
    """Cheap identity for large files (full sha256 of a 17 GB model is slow)."""
    st = path.stat()
    return {
        "path": str(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "inode": st.st_ino,
    }


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def truncate(text: str, limit: int, note: str = "\n...[truncated]") -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(note))] + note


def atomic_write(path: Path, data: str | bytes, mode: int = 0o600) -> None:
    """Write via a sibling temp file + fsync + rename, then fsync the dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def is_within(path: Path, root: Path) -> bool:
    """True if path (after symlink resolution) is inside root."""
    try:
        resolved = path.resolve()
        base = root.resolve()
    except OSError:
        return False
    try:
        resolved.relative_to(base)
        return True
    except ValueError:
        return False


def safe_child(root: Path, relative: str) -> Path:
    """Resolve a user-supplied relative path under root, rejecting escapes."""
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("invalid path")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise ValueError("absolute paths are not allowed")
    resolved = (root / candidate).resolve()
    if not is_within(resolved, root):
        raise ValueError("path escapes the allowed root")
    return resolved


def coerce_float(value: Any, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def coerce_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
