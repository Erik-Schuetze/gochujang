"""Immutable, content-addressed artifact preservation.

Deliberate registration copies an artifact's bytes into a harness-owned store
under ``state/artifact-store/blobs/<sha256>``.  The working file under ``lab/``
may then change or disappear without changing what was registered.  Snapshot
publication and artifact retrieval read the stored blob by its recorded hash;
they never re-read a mutable working file as a substitute.

Recovery is deliberately narrow: when a stored blob is absent, the original
recorded path is read only if it still hashes to the originally recorded
SHA-256.  A missing or modified original is reported, never silently replaced
by newer content.

Only deliberate registrations enter the store.  There is no directory-wide
scan, so this module does not widen the publication boundary to the rest of the
laboratory.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat as stat_mod
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from . import util

SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

# Registration currently accepts files up to 200 MiB.  The publisher's wire
# limit is separately capped at 100 MiB; a larger stored artifact is preserved
# internally but is not published.
MAX_ARTIFACT_BYTES = 200 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024
BLOB_DIR = "blobs"


class ArtifactStoreError(RuntimeError):
    """The protected store could not be read or written safely."""


class ArtifactMismatch(ArtifactStoreError):
    """Source bytes did not match the hash/size recorded at registration."""

    def __init__(self, *, expected: str | None, actual: str, size: int):
        self.expected = expected
        self.actual = actual
        self.size = size
        super().__init__(
            f"artifact content does not match its registration "
            f"(expected {expected or 'unknown'}, got {actual})")


@dataclass(frozen=True)
class StoredArtifact:
    sha256: str
    size: int


@dataclass
class RecoveryEntry:
    artifact_id: str
    name: str
    path: str
    sha256: str | None
    size: int | None
    status: str
    reason: str | None = None
    actual_sha256: str | None = None
    actual_size: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.artifact_id,
            "name": self.name,
            "path": self.path,
            "recorded_sha256": self.sha256,
            "recorded_size": self.size,
            "status": self.status,
        }
        if self.reason:
            out["reason"] = self.reason
        if self.actual_sha256:
            out["actual_sha256"] = self.actual_sha256
        if self.actual_size is not None:
            out["actual_size"] = self.actual_size
        return out


@dataclass
class RecoveryReport:
    entries: list[RecoveryEntry] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for entry in self.entries:
            out[entry.status] = out.get(entry.status, 0) + 1
        return dict(sorted(out.items()))

    def by_id(self) -> dict[str, RecoveryEntry]:
        return {entry.artifact_id: entry for entry in self.entries}

    def as_dict(self) -> dict[str, Any]:
        return {
            "counts": self.counts,
            "artifacts": [entry.as_dict() for entry in self.entries],
        }


def _valid_sha(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    digest = value.strip().lower()
    return digest if SHA256_RE.fullmatch(digest) else None


def _lab_relative(raw: Any, lab: Path) -> tuple[Path | None, str | None]:
    """Resolve a recorded artifact path inside ``lab`` without reading it.

    Relative paths must be ``lab/<...>``; absolute paths are accepted only when
    they are lexically inside the lab.  Traversal, control characters and
    Windows absolute paths are rejected.  Symlinks are rejected later by
    :func:`util.safe_open_regular`, which is the only reader used here.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, "artifact has no recorded path"
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        return None, "artifact path contains control characters"
    text = raw.strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:", text):
        return None, "absolute artifact path is outside the lab"
    lab_root = lab.resolve()
    candidate = Path(os.path.normpath(text))
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(lab_root)
        except ValueError:
            return None, "artifact path is outside the lab"
    else:
        parts = candidate.parts
        if not parts or parts[0] != "lab":
            return None, "artifact path is not under lab/"
        relative = Path(*parts[1:])
    if not relative.parts or any(part in ("..", "~") for part in relative.parts):
        return None, "artifact path contains a disallowed component"
    absolute = lab_root / relative
    try:
        absolute.relative_to(lab_root)
    except ValueError:
        return None, "artifact path escapes the lab"
    return absolute, None


class ArtifactStore:
    """Content-addressed, append-only storage for registered artifacts."""

    def __init__(self, root: Path, *, max_bytes: int = MAX_ARTIFACT_BYTES):
        self.root = Path(root)
        self.blobs = self.root / BLOB_DIR
        self.max_bytes = int(max_bytes)

    # ------------------------------------------------------------- layout
    def ensure(self) -> None:
        util.safe_mkdir(self.root)
        util.safe_mkdir(self.blobs)
        for directory in (self.root, self.blobs):
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass

    def blob_path(self, sha256: str) -> Path:
        digest = _valid_sha(sha256)
        if digest is None:
            raise ArtifactStoreError("artifact hash is not a SHA-256 hex value")
        return self.blobs / digest

    def _open_blob_dir(self) -> int:
        self.ensure()
        try:
            return os.open(
                self.blobs,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0))
        except OSError as exc:
            raise ArtifactStoreError(
                f"cannot open artifact store directory: {exc}") from exc

    # -------------------------------------------------------------- status
    def blob_status(self, sha256: str,
                    expected_size: int | None = None) -> str:
        """Return ``present``, ``missing``, ``unsafe`` or ``corrupt``.

        This is a metadata check only; callers that need content identity hash
        the blob while reading it.
        """
        path = self.blob_path(sha256)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unsafe"
        if stat_mod.S_ISLNK(info.st_mode) or not stat_mod.S_ISREG(info.st_mode):
            return "unsafe"
        if expected_size is not None and info.st_size != expected_size:
            return "corrupt"
        return "present"

    def has(self, sha256: str, expected_size: int | None = None) -> bool:
        return self.blob_status(sha256, expected_size) == "present"

    def size(self, sha256: str) -> int:
        path = self.blob_path(sha256)
        info = path.lstat()
        if stat_mod.S_ISLNK(info.st_mode) or not stat_mod.S_ISREG(info.st_mode):
            raise ArtifactStoreError("artifact blob is not a regular file")
        return info.st_size

    # --------------------------------------------------------------- write
    def put(self, source: Path, *, expected_sha256: str | None = None,
            expected_size: int | None = None,
            max_bytes: int | None = None) -> StoredArtifact:
        """Copy ``source`` into the store, verifying an expected identity.

        The copy is written to a temporary file, hashed in the same pass, and
        only renamed into place if it matches ``expected_sha256`` and
        ``expected_size``.  A mismatch raises :class:`ArtifactMismatch` with the
        actual values and leaves no blob behind.
        """
        limit = self.max_bytes if max_bytes is None else int(max_bytes)
        expected = _valid_sha(expected_sha256) if expected_sha256 else None
        if expected_sha256 and expected is None:
            raise ArtifactStoreError("expected artifact hash is not valid SHA-256")
        self.ensure()
        dir_fd = self._open_blob_dir()
        tmp_name = f".{secrets.token_hex(8)}.tmp"
        tmp_present = False
        fd = -1
        try:
            with util.safe_open_regular(source, max_bytes=limit) as (src, opened):
                if expected_size is not None and opened != expected_size:
                    # Do not read a file whose recorded size is already wrong.
                    raise ArtifactMismatch(expected=expected, actual="",
                                           size=opened)
                try:
                    fd = os.open(
                        tmp_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                        | getattr(os, "O_CLOEXEC", 0),
                        0o600, dir_fd=dir_fd)
                except OSError as exc:
                    raise ArtifactStoreError(
                        f"cannot create temporary artifact blob: {exc}") from exc
                tmp_present = True
                hasher = hashlib.sha256()
                total = 0
                while True:
                    chunk = os.read(src, _CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise util.PathTooLargeError(
                            f"artifact exceeds size limit ({limit} bytes)")
                    hasher.update(chunk)
                    _write_all(fd, chunk)
                digest = hasher.hexdigest()
                if expected is not None and digest != expected:
                    raise ArtifactMismatch(expected=expected, actual=digest,
                                           size=total)
                if expected_size is not None and total != expected_size:
                    raise ArtifactMismatch(expected=expected, actual=digest,
                                           size=total)
                os.fchmod(fd, 0o444)
                os.fsync(fd)
                os.close(fd)
                fd = -1
                os.replace(tmp_name, digest, src_dir_fd=dir_fd,
                           dst_dir_fd=dir_fd)
                tmp_present = False
                try:
                    os.fsync(dir_fd)
                except OSError:
                    pass
                return StoredArtifact(sha256=digest, size=total)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_present:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            os.close(dir_fd)

    # ---------------------------------------------------------------- read
    @contextmanager
    def open_blob(self, sha256: str,
                  *, expected_size: int | None = None
                  ) -> Iterator[tuple[int, int]]:
        """Yield ``(fd, size)`` for a validated, regular stored blob."""
        path = self.blob_path(sha256)
        try:
            fd = os.open(
                path, os.O_RDONLY | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0))
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise util.UnsafePathError(
                f"cannot safely open artifact blob: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat_mod.S_ISREG(info.st_mode):
                raise util.UnsafePathError("artifact blob is not a regular file")
            if expected_size is not None and info.st_size != expected_size:
                raise ArtifactStoreError(
                    "artifact blob size does not match its registration")
            yield fd, info.st_size
        finally:
            os.close(fd)

    def verify_blob(self, sha256: str,
                    expected_size: int | None = None) -> bool:
        """Hash the stored blob and confirm it matches its address/size."""
        digest = self.blob_path(sha256).name
        try:
            with self.open_blob(digest) as (fd, size):
                if expected_size is not None and size != expected_size:
                    return False
                hasher = hashlib.sha256()
                while True:
                    chunk = os.read(fd, _CHUNK_BYTES)
                    if not chunk:
                        break
                    hasher.update(chunk)
                return hasher.hexdigest() == digest
        except (FileNotFoundError, OSError, ArtifactStoreError,
                util.UnsafePathError):
            return False

    def read_bytes(self, sha256: str, *, max_bytes: int) -> bytes:
        out: list[bytes] = []
        total = 0
        with self.open_blob(sha256) as (fd, _size):
            while True:
                chunk = os.read(fd, min(_CHUNK_BYTES, max_bytes + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise util.PathTooLargeError(
                        f"artifact exceeds preview limit ({max_bytes} bytes)")
                out.append(chunk)
        return b"".join(out)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _digest_source(source: Path, *, max_bytes: int
                   ) -> tuple[str, int] | tuple[None, str]:
    """Hash a regular file without following symlinks.

    Returns ``(sha256, size)`` on success or ``(None, reason)`` when the file
    is missing, unsafe or too large.
    """
    try:
        with util.safe_open_regular(source, max_bytes=max_bytes) as (fd, size):
            hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(fd, _CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None, "too_large"
                hasher.update(chunk)
            if total != size:
                return None, "read_error"
            return hasher.hexdigest(), total
    except FileNotFoundError:
        return None, "missing"
    except util.PathTooLargeError:
        return None, "too_large"
    except util.UnsafePathError:
        return None, "unsafe"
    except OSError:
        return None, "read_error"


def recover_registered_artifacts(
        rows: Iterable[Mapping[str, Any]], *, lab: Path, store: ArtifactStore,
        recover: bool = True) -> RecoveryReport:
    """Verify registered rows against the protected store and originals.

    A stored blob is authoritative and is never replaced from the working tree.
    If it is absent, the recorded original is read only under ``lab`` and only
    committed when its content still matches the recorded hash and size.  A
    missing or modified original is reported, not substituted.
    """
    report = RecoveryReport()
    for row in rows:
        artifact_id = str(row.get("id") or "")
        name = str(row.get("name") or artifact_id or "artifact")
        recorded_path = str(row.get("path") or "")
        recorded_sha = _valid_sha(row.get("hash"))
        raw_size = row.get("size")
        try:
            recorded_size = int(raw_size) if raw_size is not None else None
        except (TypeError, ValueError):
            recorded_size = None
        if recorded_sha is None:
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=None, size=recorded_size, status="unverified",
                reason="registration recorded no content hash"))
            continue

        blob_state = store.blob_status(recorded_sha, recorded_size)
        if blob_state == "present":
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="present"))
            continue
        if blob_state == "unsafe":
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="unsafe",
                reason="protected artifact blob is a symlink or non-regular file"))
            continue
        if blob_state == "corrupt":
            actual_size = None
            try:
                actual_size = store.size(recorded_sha)
            except (ArtifactStoreError, OSError):
                pass
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="corrupt",
                reason="protected artifact blob size does not match the record",
                actual_size=actual_size))
            continue

        source, problem = _lab_relative(recorded_path, lab)
        if source is None:
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="unsafe",
                reason=problem or "artifact path is not safely readable"))
            continue
        if recover:
            try:
                stored = store.put(
                    source, expected_sha256=recorded_sha,
                    expected_size=recorded_size)
            except ArtifactMismatch as exc:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size,
                    status="modified",
                    reason=("original file changed after registration"
                            if exc.actual else
                            "original file size changed after registration"),
                    actual_sha256=exc.actual or None, actual_size=exc.size))
                continue
            except FileNotFoundError:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size, status="missing",
                    reason="no protected copy and the original file is missing"))
                continue
            except util.PathTooLargeError:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size, status="too_large",
                    reason="original file is larger than the registration limit"))
                continue
            except util.UnsafePathError as exc:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size, status="unsafe",
                    reason=str(exc)))
                continue
            except ArtifactStoreError as exc:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size,
                    status="store_error",
                    reason=f"cannot write the protected store: {exc}"))
                continue
            except OSError as exc:
                report.entries.append(RecoveryEntry(
                    artifact_id=artifact_id, name=name, path=recorded_path,
                    sha256=recorded_sha, size=recorded_size, status="read_error",
                    reason=f"cannot read original file: {exc.strerror or exc}"))
                continue
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="recovered",
                reason="recovered from an original that still matches its hash",
                actual_sha256=stored.sha256, actual_size=stored.size))
            continue

        digest, detail = _digest_source(source, max_bytes=store.max_bytes)
        if digest is None:
            status = detail if detail in ("missing", "unsafe", "too_large") else "read_error"
            reasons = {
                "missing": "no protected copy and the original file is missing",
                "unsafe": "original path is a symlink or not a regular file",
                "too_large": "original file is larger than the registration limit",
                "read_error": "original file could not be read",
            }
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status=status,
                reason=reasons[status]))
            continue
        actual_sha, actual_size = digest
        if actual_sha == recorded_sha and (
                recorded_size is None or actual_size == recorded_size):
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="recoverable",
                reason="original still matches; no protected copy yet",
                actual_sha256=actual_sha, actual_size=actual_size))
        else:
            report.entries.append(RecoveryEntry(
                artifact_id=artifact_id, name=name, path=recorded_path,
                sha256=recorded_sha, size=recorded_size, status="modified",
                reason="original file no longer matches its recorded hash",
                actual_sha256=actual_sha, actual_size=actual_size))
    return report
