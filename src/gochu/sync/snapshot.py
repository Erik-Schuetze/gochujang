"""Consistent, sanitized research snapshot.

The canonical database is never copied file-by-file.  SQLite's online backup
API copies a transactionally consistent database even while Gochu writes.  The
copy is then sanitized in place, vacuumed (so stale page images cannot leak
redacted values), and scanned against the publication denylist.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat as stat_mod
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from .. import util
from ..paths import Paths
from . import SANITIZATION_RULES, SANITIZATION_VERSION
from .canonical import canonical_bytes, rfc3339, rfc3339_now

REQUIRED_TABLES = (
    "schema_migrations", "sessions", "steps", "observations", "questions",
    "observation_sources", "question_events", "artifacts",
)
COUNT_TABLES = (
    "sessions", "steps", "observations", "observation_sources", "questions",
    "question_events", "theories", "predictions", "experiments",
    "experiment_runs", "episodes", "artifacts", "notes", "retrieval_log",
)
# Foreign-key edges added by schema v2 that must be checked before a snapshot
# is published.  Empty result from PRAGMA foreign_key_check means "valid".
FOREIGN_KEY_TABLES = ("observation_sources", "question_events")

_SECRET_KEYS = {
    "token", "api_token", "access_token", "password", "passwd", "secret",
    "credential", "credentials", "env", "environment", "argv", "argv_hash",
    "cmdline", "command_line",
}
_STATUS_DROP_KEYS = _SECRET_KEYS | {"pid", "owned", "host", "port"}
_MODEL_DROP_KEYS = {
    "binary", "executable", "path", "template", "model_path", "cwd", "root",
    "dir", "directory", "file", "location", "frozen_dir", "entrypoint",
    "stdout_path", "stderr_path", "argv",
}
_PATHISH_KEYS = {
    "path", "paths", "binary", "executable", "template", "model_path",
    "file", "filename", "dir", "directory", "folder", "cwd", "root",
    "frozen_dir", "entrypoint", "stdout_path", "stderr_path", "location",
    "log_path", "output_path", "input_path",
}

_DENY_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("absolute-home-path", re.compile(rb"/home/")),
    ("absolute-user-path", re.compile(rb"/Users/")),
    ("api-token-file", re.compile(rb"api\.token")),
    ("private-key", re.compile(
        rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("credential-prefix", re.compile(
        rb"\b(?:sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|"
        rb"gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
        rb"AIza[0-9A-Za-z_\-]{35})")),
    ("bearer-token", re.compile(rb"Bearer[ \t]+[A-Za-z0-9._\-]{20,}")),
)

_HOST_PREFIXES = ("/home/", "/Users/", "/root/", "/tmp/", "/var/", "/opt/",
                  "/srv/", "/mnt/", "/data/")


class SnapshotError(RuntimeError):
    """The canonical database cannot produce a safe snapshot."""


class SanitizationError(SnapshotError):
    """A denylist pattern was found; publication must abort."""

    def __init__(self, hits: list[dict[str, Any]]):
        self.hits = hits
        super().__init__(
            "publication aborted: sanitized data still matches the denylist "
            f"({len(hits)} hit(s))")


@dataclass
class ArtifactEntry:
    id: str
    name: str
    kind: str
    recorded_path: str
    sha256: str | None
    size: int | None
    missing: bool = False
    source_path: Path | None = None

    def manifest_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": self.id,
            "sha256": self.sha256,
            "size": self.size,
            "name": self.name,
            "kind": self.kind,
            "recorded_path": self.recorded_path,
        }
        if self.missing:
            entry["missing"] = True
        return entry


@dataclass
class SnapshotResult:
    build_dir: Path
    db_path: Path
    status_path: Path
    status_doc: dict[str, Any]
    status_generated_at: str
    artifacts: list[ArtifactEntry]
    counts: dict[str, int]
    schema_version: int
    snapshot_sha256: str
    snapshot_size: int
    status_sha256: str
    status_size: int
    journal_mode: str
    integrity: str
    foreign_keys_ok: bool = True
    foreign_key_violations: tuple[dict[str, Any], ...] = ()
    sanitization_rules: tuple[str, ...] = SANITIZATION_RULES

    def relocated(self, build_dir: Path) -> "SnapshotResult":
        build_dir = Path(build_dir)
        return replace(self, build_dir=build_dir,
                       db_path=build_dir / "snapshot" / "gochu.db",
                       status_path=build_dir / "status" / "status.json")

    def artifact_by_sha(self) -> dict[str, ArtifactEntry]:
        out: dict[str, ArtifactEntry] = {}
        for entry in self.artifacts:
            if entry.sha256 and not entry.missing:
                out.setdefault(entry.sha256, entry)
        return out


# --------------------------------------------------------------- sanitization
def _looks_absolute_host_path(value: str) -> bool:
    if not value.startswith("/"):
        return False
    return value.startswith(_HOST_PREFIXES)


def _repo_relative(value: str, root: Path) -> str:
    """Reduce an absolute path to repo-relative, otherwise to its basename."""
    text = os.path.normpath(value)
    root_resolved = root.resolve()
    try:
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                return str(candidate.relative_to(root_resolved)).replace(os.sep, "/")
            except ValueError:
                return candidate.name
        return str(candidate).replace(os.sep, "/")
    except OSError:
        return Path(text).name


def _scrub_json(value: Any, root: Path, *, in_model: bool = False) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in _STATUS_DROP_KEYS:
                continue
            if in_model and low in _MODEL_DROP_KEYS:
                continue
            if any(token in low for token in ("secret", "password", "credential",
                                              "api_token")):
                continue
            child_in_model = in_model or low in ("model", "provenance", "model_meta")
            if isinstance(item, str) and low in _PATHISH_KEYS:
                out[key] = _repo_relative(item, root)
            else:
                out[key] = _scrub_json(item, root, in_model=child_in_model)
        return out
    if isinstance(value, list):
        return [_scrub_json(item, root, in_model=in_model) for item in value]
    if isinstance(value, tuple):
        return [_scrub_json(item, root, in_model=in_model) for item in value]
    if isinstance(value, str) and _looks_absolute_host_path(value):
        return _repo_relative(value, root)
    return value


def _sanitize_model_meta(raw: Any, root: Path) -> str:
    parsed = util.loads(raw, {}) if isinstance(raw, str) else raw
    if not isinstance(parsed, dict):
        return util.dumps({})
    kept: dict[str, Any] = {}
    for key in ("kind", "model", "stream"):
        if key in parsed:
            value = parsed[key]
            if key == "model" and isinstance(value, str) and _looks_absolute_host_path(value):
                value = _repo_relative(value, root)
            kept[key] = value
    return util.dumps(kept)


def _sanitize_config(raw: Any, root: Path) -> str | None:
    if raw is None or raw == "":
        return None
    parsed = util.loads(raw, None)
    if parsed is None:
        return None
    return util.dumps(_scrub_json(parsed, root))


def sanitize_status_doc(doc: dict[str, Any] | None, root: Path,
                        stale_after_seconds: int) -> dict[str, Any]:
    """Sanitize a status export before it enters a generation."""
    clean = _scrub_json(doc or {}, root)
    if not isinstance(clean, dict):
        clean = {}
    clean.setdefault("generated_at", rfc3339_now())
    clean["stale_after_seconds"] = int(stale_after_seconds)
    return clean


def _redact_json_paths(value: Any, root: Path) -> Any:
    """Scrub secrets and host paths without changing the JSON shape.

    Provenance and lifecycle payloads are research record, so keys are kept.
    Only secret-like keys are dropped and absolute host paths are made
    repository-relative.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in _SECRET_KEYS or any(token in low for token in
                                          ("secret", "password", "credential",
                                           "api_token")):
                continue
            if isinstance(item, str) and low in _PATHISH_KEYS:
                out[key] = _repo_relative(item, root)
            else:
                out[key] = _redact_json_paths(item, root)
        return out
    if isinstance(value, list):
        return [_redact_json_paths(item, root) for item in value]
    if isinstance(value, tuple):
        return [_redact_json_paths(item, root) for item in value]
    if isinstance(value, str) and _looks_absolute_host_path(value):
        return _repo_relative(value, root)
    return value


def _sanitize_tables(conn: sqlite3.Connection, root: Path) -> None:
    optional = [column for column in ("server_json", "overrides_json")
                if _has_column(conn, "sessions", column)]
    columns = ["config_json", "model_meta_json", *optional]
    rows = conn.execute(
        "SELECT id, " + ", ".join(columns) + " FROM sessions").fetchall()
    assignments = ", ".join(f"{column}=?" for column in columns)
    for row in rows:
        values: list[Any] = [_sanitize_config(row[1], root),
                             _sanitize_model_meta(row[2], root)]
        for index, column in enumerate(optional, start=3):
            raw = row[index]
            values.append(None if raw in (None, "")
                          else util.dumps(_redact_json_paths(
                              util.loads(raw, None), root)))
        conn.execute(
            f"UPDATE sessions SET pid=NULL, {assignments} WHERE id=?",
            (*values, row[0]))

    # New schema-v2 provenance/lifecycle JSON is research record.  Preserve its
    # structure, but never publish embedded secrets or absolute host paths.
    for table, column in (("observations", "provenance_json"),
                          ("question_events", "evidence_json"),
                          ("predictions", "context_json")):
        if not (_has_table(conn, table) and _has_column(conn, table, column)):
            continue
        id_column = "question_id" if table == "question_events" else "id"
        for row in conn.execute(
                f"SELECT id, {id_column}, {column} FROM {table} "
                f"WHERE {column} IS NOT NULL").fetchall():
            parsed = util.loads(row[2], None)
            if parsed is None:
                continue
            conn.execute(
                f"UPDATE {table} SET {column}=? WHERE id=?",
                (util.dumps(_redact_json_paths(parsed, root)), row[0]))

    if _has_column(conn, "theories", "model_path"):
        for row in conn.execute(
                "SELECT id, model_path FROM theories WHERE model_path IS NOT NULL"):
            conn.execute("UPDATE theories SET model_path=? WHERE id=?",
                         (_repo_relative(str(row[1]), root), row[0]))

    for table, columns in (
            ("experiments", ("frozen_dir", "entrypoint", "result_json")),
            ("experiment_runs", ("stdout_path", "stderr_path", "metrics_json",
                                 "artifacts_json")),
            ("episodes", ("artifacts_json",)),
    ):
        if not _has_table(conn, table):
            continue
        wanted = [c for c in columns if _has_column(conn, table, c)]
        if not wanted:
            continue
        select = ", ".join(("id", *wanted))
        for row in conn.execute(f"SELECT {select} FROM {table}"):
            updates: dict[str, Any] = {}
            for index, column in enumerate(wanted, start=1):
                value = row[index]
                if value is None:
                    continue
                if column.endswith("_json"):
                    parsed = util.loads(value, None)
                    updates[column] = (util.dumps(_scrub_json(parsed, root))
                                       if parsed is not None else None)
                else:
                    updates[column] = _repo_relative(str(value), root)
            if updates:
                assignments = ", ".join(f"{column}=?" for column in updates)
                conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?",
                             (*updates.values(), row[0]))


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone() is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column
               for row in conn.execute(f"PRAGMA table_info({table})"))


# ------------------------------------------------------------------ artifacts
@dataclass
class ResolvedArtifact:
    recorded_path: str
    path: Path | None
    status: str  # "ok" | "missing" | "forbidden"
    reason: str | None = None


def _lexically_within(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def _reject_symlink_components(root: Path, relative: Path) -> str | None:
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "forbidden"
        if stat_mod.S_ISLNK(info.st_mode):
            return "forbidden"
    return None


def resolve_artifact(raw: Any, root: Path,
                     allowed_roots: Iterable[Path]) -> ResolvedArtifact:
    """Resolve a recorded artifact path without ever leaving the roots.

    Absolute paths are accepted only when they are lexically inside a permitted
    root; the result is reported repository-relative.  Any symlink component is
    forbidden.
    """
    root = Path(root).resolve()
    allowed = tuple(Path(item).resolve() for item in allowed_roots)
    if not isinstance(raw, str) or not raw.strip():
        return ResolvedArtifact("", None, "forbidden", "artifact has no recorded path")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        return ResolvedArtifact(raw, None, "forbidden",
                                "artifact path contains control characters")
    candidate = Path(os.path.normpath(raw))
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            return ResolvedArtifact(Path(raw).name, None, "forbidden",
                                    "absolute artifact path is outside the repository")
    else:
        if any(part in ("..", "~") for part in candidate.parts):
            return ResolvedArtifact(raw, None, "forbidden",
                                    "artifact path contains a disallowed component")
        relative = candidate
    absolute = root / relative
    if not any(_lexically_within(absolute, item) for item in allowed):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden",
                                "artifact path is outside the permitted roots")
    component = _reject_symlink_components(root, relative)
    if component == "forbidden":
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path traverses a symlink")
    if component == "missing":
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "missing", "artifact file is missing")
    try:
        info = absolute.lstat()
    except FileNotFoundError:
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "missing", "artifact file is missing")
    except OSError as exc:
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden",
                                f"cannot inspect artifact: {exc.strerror or exc}")
    if stat_mod.S_ISLNK(info.st_mode):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path is a symlink")
    if not stat_mod.S_ISREG(info.st_mode):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path is not a regular file")
    if not any(util.is_within(absolute, item) for item in allowed):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path escapes the permitted roots")
    return ResolvedArtifact(str(relative).replace(os.sep, "/"), absolute, "ok")


def _collect_artifacts(conn: sqlite3.Connection, root: Path,
                       allowed_roots: Iterable[Path]) -> list[ArtifactEntry]:
    rows = conn.execute(
        "SELECT id, name, kind, path FROM artifacts ORDER BY created_at, id"
    ).fetchall()
    entries: list[ArtifactEntry] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            resolved = resolve_artifact(row[3], root, allowed_roots)
            name = str(row[1] or Path(str(row[3] or "")).name or "artifact")
            kind = str(row[2] or "file")
            if resolved.status == "forbidden":
                conn.execute(
                    "UPDATE artifacts SET path=?, hash=NULL, size=NULL WHERE id=?",
                    (resolved.recorded_path or name, row[0]))
                continue
            if resolved.status == "missing":
                conn.execute(
                    "UPDATE artifacts SET path=?, hash=NULL, size=NULL WHERE id=?",
                    (resolved.recorded_path, row[0]))
                entries.append(ArtifactEntry(
                    id=str(row[0]), name=name, kind=kind,
                    recorded_path=resolved.recorded_path, sha256=None, size=None,
                    missing=True))
                continue
            assert resolved.path is not None
            digest = util.sha256_file(resolved.path)
            size = resolved.path.stat().st_size
            conn.execute(
                "UPDATE artifacts SET path=?, hash=?, size=? WHERE id=?",
                (resolved.recorded_path, digest, size, row[0]))
            entries.append(ArtifactEntry(
                id=str(row[0]), name=name, kind=kind,
                recorded_path=resolved.recorded_path, sha256=digest, size=size,
                source_path=resolved.path))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return entries


# ------------------------------------------------------------------- status
def _read_status_file(paths: Paths) -> tuple[Path, dict[str, Any]] | None:
    for path in (paths.status_json, paths.lab_out / "status.json"):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return path, data
    return None


def _derive_status(conn: sqlite3.Connection) -> dict[str, Any]:
    session = conn.execute(
        "SELECT * FROM sessions ORDER BY started_at DESC, id DESC LIMIT 1"
    ).fetchone()
    counts = _counts(conn)
    evidence = {str(row[0]): int(row[1]) for row in conn.execute(
        "SELECT trust, COUNT(*) FROM observations GROUP BY trust")}
    return {
        "generated_at": rfc3339_now(),
        "state": str(session["status"]) if session is not None else "unknown",
        "session": ({"id": session["id"], "status": session["status"],
                     "mode": session["mode"], "started_at": session["started_at"],
                     "last_step": session["last_step"]}
                    if session is not None else None),
        "counts": counts,
        "evidence_balance": evidence,
        "source": "derived-from-snapshot",
    }


def _status_document(paths: Paths, conn: sqlite3.Connection, root: Path,
                     stale_after_seconds: int) -> dict[str, Any]:
    found = _read_status_file(paths)
    if found is not None:
        doc = sanitize_status_doc(found[1], root, stale_after_seconds)
        doc.setdefault("source", str(found[0].relative_to(paths.root))
                       if util.is_within(found[0], paths.root) else found[0].name)
        return doc
    return sanitize_status_doc(_derive_status(conn), root, stale_after_seconds)


# ------------------------------------------------------------------ scanning
def _find_patterns(data: bytes) -> list[tuple[str, int]]:
    hits: list[tuple[str, int]] = []
    for name, pattern in _DENY_PATTERNS:
        for match in pattern.finditer(data):
            hits.append((name, match.start()))
    return hits


def _excerpt(data: bytes, offset: int, width: int = 40) -> str:
    start = max(0, offset - width)
    end = min(len(data), offset + width)
    return data[start:end].decode("utf-8", "replace").replace("\n", " ")[:140]


def _json_string_paths(value: Any, prefix: str = "$") -> Iterable[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _json_string_paths(item, f"{prefix}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _json_string_paths(item, f"{prefix}[{index}]")
    elif isinstance(value, str):
        yield prefix, value


def _scan_bytes(data: bytes, location: str,
                hits: list[dict[str, Any]]) -> None:
    for name, offset in _find_patterns(data):
        hits.append({"pattern": name, "location": location,
                     "excerpt": _excerpt(data, offset)})


def _scan_database(conn: sqlite3.Connection, db_path: Path,
                   hits: list[dict[str, Any]]) -> None:
    raw = db_path.read_bytes()
    if not _find_patterns(raw):
        return
    localized = 0
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if not columns:
            continue
        id_column = "id" if "id" in columns else None
        for row in conn.execute(f"SELECT * FROM {table}"):
            for index, column in enumerate(columns):
                value = row[index]
                if not isinstance(value, str):
                    continue
                payload = value.encode("utf-8", "replace")
                if not _find_patterns(payload):
                    continue
                row_id = row[columns.index(id_column)] if id_column else "?"
                for name, offset in _find_patterns(payload):
                    hits.append({
                        "pattern": name,
                        "location": f"database:{table}.{column} id={row_id}",
                        "excerpt": _excerpt(payload, offset),
                    })
                    localized += 1
                if len(hits) >= 50:
                    return
    if localized == 0:
        for name, offset in _find_patterns(raw):
            hits.append({"pattern": name, "location": "snapshot bytes",
                         "excerpt": _excerpt(raw, offset)})


def _scan_status(doc: dict[str, Any], payload: bytes,
                 hits: list[dict[str, Any]]) -> None:
    for path, text in _json_string_paths(doc):
        data = text.encode("utf-8", "replace")
        for name, offset in _find_patterns(data):
            hits.append({"pattern": name, "location": f"status:{path}",
                         "excerpt": _excerpt(data, offset)})
    _scan_bytes(payload, "status bytes", hits)


def _scan_artifacts(entries: Iterable[ArtifactEntry],
                    hits: list[dict[str, Any]]) -> None:
    for entry in entries:
        if entry.missing or entry.source_path is None:
            continue
        try:
            data = entry.source_path.read_bytes()
        except OSError:
            continue
        if _find_patterns(data):
            _scan_bytes(data, f"artifact:{entry.id} sha256={entry.sha256}", hits)


# ---------------------------------------------------------------- snapshot
def _backup(source: Path, destination: Path) -> None:
    if not source.exists():
        raise SnapshotError(f"canonical database not found: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        destination.unlink()
    except FileNotFoundError:
        pass
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        src.execute("PRAGMA busy_timeout=30000")
        dst = sqlite3.connect(str(destination), timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as exc:
        raise SnapshotError(f"SQLite backup failed: {exc}") from exc
    finally:
        src.close()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in COUNT_TABLES:
        if not _has_table(conn, table):
            raise SnapshotError(f"required research table is missing: {table}")
        out[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return out


def _foreign_key_check(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every dangling foreign-key edge in the snapshot.

    Schema v2 adds ``observation_sources.observation_id`` and
    ``question_events.question_id``.  A dangling edge means the snapshot must
    not be published: the observatory could not reconstruct the record.
    """
    violations: list[dict[str, Any]] = []
    for row in conn.execute("PRAGMA foreign_key_check").fetchall():
        violations.append({
            "table": str(row[0]),
            "rowid": row[1],
            "parent": str(row[2]),
            "fkid": row[3],
        })
    return violations


def _schema_version(conn: sqlite3.Connection) -> int:
    if not _has_table(conn, "schema_migrations"):
        raise SnapshotError("schema_migrations table is missing")
    version = int(conn.execute(
        "SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0])
    if version <= 0:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return version


def build_snapshot(paths: Paths, *, artifact_roots: Iterable[Path],
                   status_stale_seconds: int, build_dir: Path) -> SnapshotResult:
    """Create a sanitized generation staging directory under ``build_dir``."""
    root = paths.root.resolve()
    build_dir = Path(build_dir)
    snapshot_dir = build_dir / "snapshot"
    status_dir = build_dir / "status"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    status_dir.mkdir(parents=True, exist_ok=True)
    db_out = snapshot_dir / "gochu.db"

    try:
        _backup(paths.db, db_out)
    except SnapshotError:
        raise
    except Exception as exc:  # noqa: BLE001 - boundary
        raise SnapshotError(f"cannot create a consistent snapshot: {exc}") from exc

    conn = sqlite3.connect(str(db_out), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA secure_delete=ON")
        missing = [table for table in REQUIRED_TABLES if not _has_table(conn, table)]
        if missing:
            raise SnapshotError(
                "canonical database is missing required tables: "
                + ", ".join(missing))
        conn.execute("BEGIN IMMEDIATE")
        try:
            _sanitize_tables(conn, root)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        artifacts = _collect_artifacts(conn, root, artifact_roots)
        counts = _counts(conn)
        fk_violations = _foreign_key_check(conn)
        if fk_violations:
            tables = ", ".join(sorted({str(item["table"])
                                       for item in fk_violations}))
            raise SnapshotError(
                f"snapshot foreign-key check failed for: {tables}")
        schema_version = _schema_version(conn)
        status_doc = _status_document(paths, conn, root, status_stale_seconds)

        status_path = status_dir / "status.json"
        status_bytes = canonical_bytes(status_doc)
        status_path.write_bytes(status_bytes)

        conn.execute("VACUUM")
        conn.execute("PRAGMA journal_mode=DELETE")
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if integrity != "ok":
            raise SnapshotError(f"snapshot integrity_check failed: {integrity}")
        if journal_mode != "delete":
            conn.execute("PRAGMA journal_mode=DELETE")
            journal_mode = str(
                conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        for suffix in ("-wal", "-shm"):
            try:
                Path(str(db_out) + suffix).unlink()
            except FileNotFoundError:
                pass
    finally:
        conn.close()

    snapshot_sha = util.sha256_file(db_out)
    status_sha = util.sha256_bytes(status_bytes)
    status_generated_at = (rfc3339(status_doc.get("generated_at"))
                           or rfc3339_now())

    result = SnapshotResult(
        build_dir=build_dir,
        db_path=db_out,
        status_path=status_path,
        status_doc=status_doc,
        status_generated_at=status_generated_at,
        artifacts=artifacts,
        counts=counts,
        schema_version=schema_version,
        snapshot_sha256=snapshot_sha,
        snapshot_size=db_out.stat().st_size,
        status_sha256=status_sha,
        status_size=len(status_bytes),
        journal_mode=journal_mode,
        integrity=integrity,
        foreign_keys_ok=not fk_violations,
        foreign_key_violations=tuple(fk_violations),
    )

    hits: list[dict[str, Any]] = []
    scan_conn = sqlite3.connect(f"file:{db_out}?mode=ro", uri=True)
    scan_conn.row_factory = sqlite3.Row
    try:
        _scan_database(scan_conn, db_out, hits)
    finally:
        scan_conn.close()
    _scan_status(status_doc, status_bytes, hits)
    _scan_artifacts(result.artifacts, hits)
    if hits:
        raise SanitizationError(hits)
    return result


def remove_build_dir(build_dir: Path) -> None:
    try:
        shutil.rmtree(build_dir)
    except FileNotFoundError:
        pass
    except OSError:
        pass
