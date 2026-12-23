"""Confined artifact retrieval.

Artifacts are addressed by database id, never by a caller-supplied path.  Live
mode resolves the recorded content hash under ``state/artifact-store/blobs``;
replica mode resolves it under the pinned generation's ``artifacts/`` directory.
The recorded working path is metadata only.  Symlinks are rejected and the
opened descriptor is re-checked through ``/proc/self/fd`` so a concurrent
replacement cannot swap in another file.

``ArtifactRegistry`` remains for callers that explicitly want the older
path-confined live mode; the API server uses ``StoredArtifactRegistry``.
"""

from __future__ import annotations

import errno
import mimetypes
import os
import re
import stat as stat_mod
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from ..util import is_within

INLINE_TYPES = {
    "text/plain", "text/markdown", "text/csv", "application/json",
    "application/x-ndjson", "application/toml", "application/yaml",
    "image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf",
}
DANGEROUS_TYPES = {
    "text/html", "application/xhtml+xml", "image/svg+xml", "text/javascript",
    "application/javascript", "application/xml", "text/xml", "application/wasm",
}
EXTRA_TYPES = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".jsonl": "application/x-ndjson",
    ".ndjson": "application/x-ndjson",
    ".py": "text/x-python",
    ".sh": "text/x-shellscript",
    ".toml": "application/toml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".log": "text/plain",
}


SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class ArtifactError(ValueError):
    """The artifact is missing, forbidden, or not a regular file."""


class ArtifactForbidden(ArtifactError):
    """The recorded path is outside permitted roots or is not safe to serve."""


class ArtifactNotFound(ArtifactError):
    """The recorded path is permitted but no file exists right now."""


def content_type(name: str) -> tuple[str, bool]:
    """Return (media type, inline-safe)."""
    suffix = Path(name).suffix.lower()
    media = EXTRA_TYPES.get(suffix)
    if media is None:
        guessed, _ = mimetypes.guess_type(name)
        media = guessed or "application/octet-stream"
    media = media.lower()
    if media in DANGEROUS_TYPES:
        return "application/octet-stream", False
    inline = media in INLINE_TYPES or media.startswith("text/")
    # Images and PDFs are binary payloads even when they are safe to display
    # inline; only text-like media carry a charset parameter.
    text_like = media.startswith("text/") or media in {
        "application/json", "application/x-ndjson",
        "application/toml", "application/yaml",
    }
    if inline and text_like and "charset" not in media:
        media = f"{media}; charset=utf-8"
    return media, inline


def safe_filename(name: str) -> str:
    base = Path(name or "artifact").name
    cleaned = "".join(ch if ch.isprintable() and ch not in '"\\' else "_"
                      for ch in base).strip() or "artifact"
    return cleaned[:120]


def content_disposition(filename: str, inline: bool) -> str:
    cleaned = safe_filename(filename)
    ascii_name = cleaned.encode("ascii", "replace").decode("ascii")
    encoded = quote(cleaned, safe="")
    return (f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; "
            f"filename*=UTF-8''{encoded}")


def iso_mtime(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(
            timespec="seconds")
    except OSError:
        return None


class ArtifactRegistry:
    def __init__(self, root: Path, allowed_roots: tuple[Path, ...]):
        self.root = Path(root).resolve()
        self.allowed_roots = tuple(Path(p).resolve() for p in allowed_roots)

    # -------------------------------------------------------------- resolution
    def _relative(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise ArtifactForbidden("artifact has no recorded path")
        if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
            raise ArtifactForbidden("artifact path contains control characters")
        candidate = Path(raw)
        if candidate.is_absolute():
            raise ArtifactForbidden("absolute artifact paths are not allowed")
        if any(part in ("..", "~") for part in candidate.parts):
            raise ArtifactForbidden("artifact path contains a disallowed component")
        return candidate

    def _reject_symlinks(self, relative: Path) -> None:
        current = self.root
        for part in relative.parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return
            except OSError as exc:
                raise ArtifactForbidden(
                    "cannot inspect artifact path: "
                    f"{exc.strerror or type(exc).__name__}") from exc
            if stat_mod.S_ISLNK(info.st_mode):
                raise ArtifactForbidden("artifact path traverses a symlink")

    def resolve(self, raw: Any) -> tuple[Path, Path]:
        """Return (resolved path, allowed root) or raise ArtifactError."""
        relative = self._relative(raw)
        self._reject_symlinks(relative)
        candidate = (self.root / relative).resolve()
        if candidate == self.root or not is_within(candidate, self.root):
            raise ArtifactForbidden("artifact path escapes the repository")
        for allowed in self.allowed_roots:
            if is_within(candidate, allowed):
                return candidate, allowed
        raise ArtifactForbidden("artifact path is outside the permitted artifact roots")

    # ---------------------------------------------------------------- metadata
    def describe(self, row: dict[str, Any]) -> dict[str, Any]:
        name = str(row.get("name") or Path(str(row.get("path") or "")).name)
        media, inline = content_type(name)
        out: dict[str, Any] = {
            "content_type": media,
            "inline": inline,
            "content_url": f"/v1/artifacts/{quote(str(row.get('id') or ''), safe='')}/content",
            "retrievable": False,
        }
        try:
            resolved, _allowed = self.resolve(row.get("path"))
            info = resolved.lstat()
            if stat_mod.S_ISLNK(info.st_mode):
                out["reason"] = "artifact path is a symlink"
                return out
            if not stat_mod.S_ISREG(info.st_mode):
                out["reason"] = "artifact path is not a regular file"
                return out
            if not os.access(resolved, os.R_OK):
                out["reason"] = "artifact file is not readable"
                return out
            out.update({
                "retrievable": True,
                "size_on_disk": info.st_size,
                "modified_at": iso_mtime(resolved),
            })
        except ArtifactError as exc:
            out["reason"] = str(exc)
        except OSError as exc:
            out["reason"] = ("artifact file is unavailable: "
                             f"{exc.strerror or type(exc).__name__}")
        return out

    def etag(self, row: dict[str, Any], handle: "ArtifactHandle") -> str:
        # A weak change detector over the actual file, not the hash recorded at
        # registration: the file may have changed since it was registered.
        return f'W/"{handle.size}-{handle.st_mtime_ns}"'

    # ------------------------------------------------------------------ open
    @contextmanager
    def open(self, row: dict[str, Any]) -> Iterator["ArtifactHandle"]:
        resolved, _allowed = self.resolve(row.get("path"))
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(resolved, flags)
        except OSError as exc:
            message = f"cannot open artifact: {exc.strerror or exc}"
            if getattr(exc, "errno", None) == errno.ENOENT:
                raise ArtifactNotFound(message) from exc
            raise ArtifactForbidden(message) from exc
        try:
            info = os.fstat(fd)
            if not stat_mod.S_ISREG(info.st_mode):
                raise ArtifactForbidden("artifact path is not a regular file")
            # Re-check the actual opened object, not just the name we resolved.
            self._verify_fd(fd)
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

    def _verify_fd(self, fd: int) -> None:
        try:
            actual = Path(os.readlink(f"/proc/self/fd/{fd}")).resolve()
        except OSError:
            return  # /proc is unavailable; the pre-open resolve check still applies.
        if not any(is_within(actual, allowed) for allowed in self.allowed_roots):
            raise ArtifactForbidden("opened artifact is outside the permitted roots")


class HashBlobRegistry:
    """Resolve artifacts by recorded content hash inside a blob directory.

    The database record's path is metadata only.  Bytes come from
    ``<blobs_dir>/<sha256>``, so a mutable working file cannot change what is
    served and an unrelated host path can never be reached.
    """

    def __init__(self, root: Path, blobs_dir: Path, *,
                 label: str = "artifact blob"):
        self.root = Path(root).resolve()
        self.blobs_dir = Path(blobs_dir)
        self.label = label

    def _sha(self, row: dict[str, Any]) -> str:
        raw = row.get("hash")
        if not isinstance(raw, str):
            raise ArtifactForbidden("artifact has no recorded content hash")
        digest = raw.strip().lower()
        if not SHA256_RE.fullmatch(digest):
            raise ArtifactForbidden(
                "artifact content hash is not a SHA-256 hex value")
        return digest

    def _path(self, row: dict[str, Any]) -> Path:
        path = self.blobs_dir / self._sha(row)
        if not is_within(path, self.root):
            raise ArtifactForbidden(
                f"{self.label} escapes the protected store")
        return path

    def describe(self, row: dict[str, Any]) -> dict[str, Any]:
        name = str(row.get("name") or row.get("id") or "artifact")
        media, inline = content_type(name)
        out: dict[str, Any] = {
            "content_type": media,
            "inline": inline,
            "content_url": f"/v1/artifacts/{quote(str(row.get('id') or ''), safe='')}/content",
            "retrievable": False,
            "status": "unavailable",
        }
        try:
            path = self._path(row)
            info = path.lstat()
            if stat_mod.S_ISLNK(info.st_mode):
                out["reason"] = f"{self.label} is a symlink"
                out["status"] = "unsafe"
                return out
            if not stat_mod.S_ISREG(info.st_mode):
                out["reason"] = f"{self.label} is not a regular file"
                out["status"] = "unsafe"
                return out
            if not os.access(path, os.R_OK):
                out["reason"] = f"{self.label} is not readable"
                out["status"] = "unreadable"
                return out
            out.update({
                "retrievable": True,
                "status": "ok",
                "size_on_disk": info.st_size,
                "modified_at": iso_mtime(path),
            })
        except ArtifactNotFound as exc:
            out["reason"] = str(exc)
            out["status"] = "missing"
        except ArtifactForbidden as exc:
            out["reason"] = str(exc)
            out["status"] = "forbidden"
        except FileNotFoundError:
            out["reason"] = f"{self.label} is missing"
            out["status"] = "missing"
        except ArtifactError as exc:
            out["reason"] = str(exc)
        except OSError as exc:
            out["reason"] = (f"{self.label} is unavailable: "
                             f"{exc.strerror or type(exc).__name__}")
        return out

    def etag(self, row: dict[str, Any], handle: "ArtifactHandle") -> str:
        return f'W/"{handle.size}-{handle.st_mtime_ns}"'

    @contextmanager
    def open(self, row: dict[str, Any]) -> Iterator["ArtifactHandle"]:
        path = self._path(row)
        flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                 | getattr(os, "O_NOFOLLOW", 0))
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            message = f"cannot open {self.label}: {exc.strerror or exc}"
            if getattr(exc, "errno", None) == errno.ENOENT:
                raise ArtifactNotFound(message) from exc
            raise ArtifactForbidden(message) from exc
        try:
            info = os.fstat(fd)
            if not stat_mod.S_ISREG(info.st_mode):
                raise ArtifactForbidden(
                    f"{self.label} is not a regular file")
            self._verify_fd(fd)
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

    def _verify_fd(self, fd: int) -> None:
        try:
            actual = Path(os.readlink(f"/proc/self/fd/{fd}")).resolve()
        except OSError:
            return
        if not is_within(actual, self.root):
            raise ArtifactForbidden(
                f"opened {self.label} is outside the protected store")


class StoredArtifactRegistry(HashBlobRegistry):
    """Read artifacts from the harness-owned content-addressed store."""

    def __init__(self, root: Path):
        store_root = Path(root) / "state" / "artifact-store"
        super().__init__(store_root, store_root / "blobs",
                         label="protected artifact blob")


class ArtifactHandle:
    def __init__(self, *, fd: int, size: int, st_mtime_ns: int):
        self._fd = fd
        self.size = size
        self.st_mtime_ns = st_mtime_ns
        self._file = os.fdopen(os.dup(fd), "rb", closefd=True)

    def read(self, size: int = -1) -> bytes:
        return self._file.read(size)

    def close(self) -> None:
        try:
            self._file.close()
        except OSError:
            pass
