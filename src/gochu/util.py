"""Small dependency-free helpers shared by the harness.

Everything here is deliberately boring: atomic writes, hashes, time, JSON,
and path confinement.  The agent never imports this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat as stat_mod
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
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


class UnsafePathError(OSError):
    """A harness-owned path is a symlink or is not a regular file.

    Harness-owned inputs and outputs (status exports, feeds, observation
    exports, artifacts) must never be redirected to a host file by a
    model-planted symlink.  Callers fail closed on this error instead of
    following the link.
    """


class PathTooLargeError(UnsafePathError):
    """A read was refused because the file exceeds the caller's size cap."""


def _as_absolute(path: Path) -> Path:
    """Make a path absolute lexically, without resolving symlinks."""
    return Path(os.path.abspath(os.fspath(path)))


def _open_dir_chain(path: Path, *, create: bool) -> int:
    """Open ``path`` as a directory without following any symlink component.

    Every component is lstat-ed and opened with ``O_NOFOLLOW``.  When
    ``create`` is true missing components are created with ``mkdir`` (which
    never follows a final-component symlink) and re-checked.
    """
    path = _as_absolute(path)
    parts = path.parts
    if not parts or not path.is_absolute():
        raise UnsafePathError(f"path must be absolute: {path}")
    try:
        fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise UnsafePathError(f"cannot open path root {parts[0]}: {exc}") from exc
    try:
        for part in parts[1:]:
            try:
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o777, dir_fd=fd)
                except FileExistsError:
                    pass
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if stat_mod.S_ISLNK(info.st_mode):
                raise UnsafePathError(
                    f"refusing symlinked path component: {path}")
            if not stat_mod.S_ISDIR(info.st_mode):
                raise UnsafePathError(
                    f"path component is not a directory: {path}")
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                # ELOOP/ENOTDIR here means the component was swapped after the
                # lstat check; never fall back to following it.
                raise UnsafePathError(
                    f"refusing unsafe path component in {path}: {exc}") from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _open_parent(path: Path, *, create: bool) -> tuple[int, str]:
    absolute = _as_absolute(path)
    name = absolute.name
    if not name:
        raise UnsafePathError(f"path has no final component: {absolute}")
    return _open_dir_chain(absolute.parent, create=create), name


def safe_mkdir(path: Path) -> None:
    """Create ``path`` (and parents) while rejecting symlinked components."""
    fd = _open_dir_chain(_as_absolute(path), create=True)
    os.close(fd)


@contextmanager
def safe_open_regular(path: Path, *, max_bytes: int | None = None
                      ) -> Iterator[tuple[int, int]]:
    """Yield ``(fd, size)`` for a validated regular file.

    The path and every parent component are opened without following symlinks.
    The target is opened with ``O_NONBLOCK`` so a stat-to-open swap to a FIFO
    (or another blocking special file) cannot hang the process; the opened
    descriptor is then ``fstat``-ed and rejected unless it is a regular file.
    Raises :class:`FileNotFoundError`, :class:`UnsafePathError` or
    :class:`PathTooLargeError` exactly like :func:`safe_read_bytes`.
    """
    parent_fd, name = _open_parent(path, create=False)
    fd = -1
    try:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise
        if stat_mod.S_ISLNK(info.st_mode):
            raise UnsafePathError(f"refusing symlinked file: {path}")
        if not stat_mod.S_ISREG(info.st_mode):
            raise UnsafePathError(f"file is not regular: {path}")
        if max_bytes is not None and info.st_size > max_bytes:
            raise PathTooLargeError(
                f"file exceeds size limit ({info.st_size} > {max_bytes}): {path}")
        try:
            fd = os.open(
                name,
                (os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK),
                dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            # ELOOP means the file was swapped for a symlink after the lstat.
            raise UnsafePathError(
                f"cannot safely open {path}: {exc}") from exc
        opened = os.fstat(fd)
        if not stat_mod.S_ISREG(opened.st_mode):
            raise UnsafePathError(f"file is not regular: {path}")
        if max_bytes is not None and opened.st_size > max_bytes:
            raise PathTooLargeError(
                f"file exceeds size limit ({opened.st_size} > "
                f"{max_bytes}): {path}")
        yield fd, opened.st_size
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)


def safe_read_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read a regular harness-owned file without following symlinks.

    Raises :class:`FileNotFoundError` when the file is absent,
    :class:`UnsafePathError` when any component is a symlink or the target is
    not a regular file, and :class:`PathTooLargeError` when ``max_bytes`` is
    exceeded.  ``lstat`` is never trusted on its own: the opened descriptor is
    opened non-blocking and ``fstat``-ed again to catch a swap between the check
    and the open.
    """
    with safe_open_regular(path, max_bytes=max_bytes) as (fd, _size):
        chunks: list[bytes] = []
        total = 0
        while True:
            want = 1024 * 1024
            if max_bytes is not None:
                want = min(want, max_bytes + 1 - total)
            chunk = os.read(fd, want)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise PathTooLargeError(
                    f"file exceeds size limit ({max_bytes}): {path}")
        return b"".join(chunks)


def safe_read_text(path: Path, encoding: str = "utf-8", *,
                   max_bytes: int | None = None) -> str:
    """Decode :func:`safe_read_bytes`; symlinks are rejected."""
    return safe_read_bytes(path, max_bytes=max_bytes).decode(encoding)


def safe_write_atomic(path: Path, data: str | bytes, mode: int = 0o600) -> None:
    """Atomically write a file without following model-planted symlinks.

    The parent directory is validated component by component.  The temporary
    file is created with ``O_CREAT|O_EXCL|O_NOFOLLOW`` in that directory and
    renamed into place; an existing symlink or non-regular target is rejected
    before any bytes are written.
    """
    payload = data.encode("utf-8") if isinstance(data, str) else data
    parent_fd, name = _open_parent(path, create=True)
    tmp_name = f".{name}.{secrets.token_hex(8)}"
    tmp_present = False
    try:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None:
            if stat_mod.S_ISLNK(info.st_mode):
                raise UnsafePathError(f"refusing to write through symlink: {path}")
            if not stat_mod.S_ISREG(info.st_mode):
                raise UnsafePathError(
                    f"refusing to replace non-regular file: {path}")
        try:
            fd = os.open(
                tmp_name,
                (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                 | os.O_CLOEXEC),
                mode, dir_fd=parent_fd)
        except OSError as exc:
            raise UnsafePathError(
                f"cannot safely create temporary file for {path}: {exc}") from exc
        tmp_present = True
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fchmod(fh.fileno(), mode)
                os.fsync(fh.fileno())
            os.replace(tmp_name, name, src_dir_fd=parent_fd,
                       dst_dir_fd=parent_fd)
            tmp_present = False
            try:
                os.fsync(parent_fd)
            except OSError:
                pass
        finally:
            if fd >= 0:
                os.close(fd)
    finally:
        if tmp_present:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        os.close(parent_fd)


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
