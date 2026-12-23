"""Minimal in-process receiver implementing the SYNC.md v1 wire contract.

This is test-only.  It is intentionally small and lives in ``tests/``; it is not
the production ingestion service.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import ssl
import tempfile
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from _bootstrap import SRC  # noqa: F401

from gochujang.sync.canonical import (GENERATION_RE, canonical_bytes,
                                  manifest_sha256, verify)
from gochujang.sync.snapshot import COUNT_TABLES, REQUIRED_TABLES

TOKEN = "test-ingest-token-0123456789abcdef"


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class FakeIngest:
    def __init__(self, root: Path, *, token: str = TOKEN,
                 source_id: str | None = None, current_sequence: int = 0):
        self.root = Path(root)
        self.token = token
        self.source_id = source_id
        self.current_sequence = int(current_sequence)
        self.generations: dict[str, dict[str, Any]] = {}
        self.active_gid: str | None = None
        self.lock = threading.Lock()
        self.host_headers: list[str] = []
        self.sni_names: list[str | None] = []
        self.artifact_puts = 0
        self.snapshot_puts = 0
        self.status_puts = 0
        self.begin_calls = 0
        self.commit_calls = 0
        self.get_calls = 0
        self.fail_next_commit = 0
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.tls = False
        self.port = 0
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "artifacts").mkdir(exist_ok=True)
        (self.root / "generations").mkdir(exist_ok=True)
        (self.root / "pending").mkdir(exist_ok=True)

    # ------------------------------------------------------------- lifecycle
    def start(self, *, tls: bool = False, certfile: str | None = None,
              keyfile: str | None = None) -> "FakeIngest":
        fake = self

        class Handler(_Handler):
            pass

        Handler.fake = fake
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        if tls:
            if not certfile or not keyfile:
                raise RuntimeError("TLS requires certfile and keyfile")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile, keyfile)

            def _sni(sslobj: Any, server_name: Any, _ctx: Any) -> None:
                fake.sni_names.append(server_name)

            context.sni_callback = _sni
            self.httpd.socket = context.wrap_socket(
                self.httpd.socket, server_side=True)
            self.tls = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(5)

    def base_url(self, host: str = "127.0.0.1") -> str:
        scheme = "https" if self.tls else "http"
        return f"{scheme}://{host}:{self.port}/v1/ingest"

    # ------------------------------------------------------------- helpers
    def generation_dir(self, gid: str) -> Path:
        return self.root / "generations" / gid

    def pending_dir(self, gid: str) -> Path:
        return self.root / "pending" / gid

    def _artifact_present(self, sha: str) -> bool:
        return (self.root / "artifacts" / sha).is_file()

    def _classify_artifacts(self, manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
        missing: list[str] = []
        existing: list[str] = []
        for entry in manifest.get("artifacts", []):
            if entry.get("missing"):
                continue
            sha = str(entry.get("sha256") or "")
            if not sha:
                continue
            (existing if self._artifact_present(sha) else missing).append(sha)
        return missing, existing

    def _write_current(self, gid: str, manifest: dict[str, Any]) -> None:
        now = _now()
        payload = {
            "generation_id": gid,
            "sequence": manifest["sequence"],
            "source_id": manifest["source_id"],
            "schema_version": manifest["schema_version"],
            "snapshot_created_at": manifest["created_at"],
            "activated_at": now,
            "received_at": now,
            "artifact_count": manifest["counts"]["artifacts"],
        }
        target = self.root / "current.json"
        tmp = target.with_name(f".current.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
        os.replace(tmp, target)


class _Handler(BaseHTTPRequestHandler):
    fake: FakeIngest
    protocol_version = "HTTP/1.1"
    server_version = "fake-ingest/1"

    # -------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        pieces = header.split(None, 1)
        return (len(pieces) == 2 and pieces[0].lower() == "bearer"
                and pieces[1].strip() == self.fake.token)

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length else b""

    def _json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, code: str, message: str, **extra: Any) -> None:
        body = {"error": code, "message": message, "request_id": "fake",
                **extra}
        self._json(status, body)

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._error(401, "unauthorized", "token required")
            return
        path = urlsplit(self.path).path
        parts = [part for part in path.split("/") if part]
        fake = self.fake
        if parts == ["v1", "ingest", "health"]:
            self._json(200, {"status": "ok", "time": _now()})
            return
        if parts == ["v1", "ingest", "status"]:
            self._json(200, {
                "active_generation_id": fake.active_gid,
                "current_sequence": fake.current_sequence,
                "protocol_version": 1,
                "server_time": _now(),
            })
            return
        if len(parts) == 4 and parts[:3] == ["v1", "ingest", "generations"]:
            gid = parts[3]
            with fake.lock:
                fake.get_calls += 1
                state = fake.generations.get(gid)
                if state is None:
                    self._error(404, "not_found", "unknown generation")
                    return
                manifest = state["manifest"]
                missing, existing = fake._classify_artifacts(manifest)
                pending = fake.pending_dir(gid)
                body = {
                    "generation_id": gid,
                    "state": state["state"],
                    "sequence": manifest["sequence"],
                    "snapshot_present": (pending / "snapshot" / "gochujang.db").is_file(),
                    "status_present": (pending / "status" / "status.json").is_file(),
                    "missing_artifacts": missing,
                    "existing_artifacts": existing,
                    "last_error": state.get("last_error"),
                }
                self._json(200, body)
                return
        self._error(404, "not_found", "unknown endpoint")

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._error(401, "unauthorized", "token required")
            return
        path = urlsplit(self.path).path
        parts = [part for part in path.split("/") if part]
        fake = self.fake
        raw = self._body()
        if parts == ["v1", "ingest", "generations"]:
            self._begin(raw)
            return
        if (len(parts) == 5 and parts[:3] == ["v1", "ingest", "generations"]
                and parts[4] == "commit"):
            self._commit(parts[3])
            return
        self._error(404, "not_found", "unknown endpoint")

    def do_PUT(self) -> None:  # noqa: N802
        if not self._authorized():
            self._error(401, "unauthorized", "token required")
            return
        fake = self.fake
        fake.host_headers.append(self.headers.get("Host", ""))
        path = urlsplit(self.path).path
        parts = [part for part in path.split("/") if part]
        raw = self._body()
        if len(parts) == 4 and parts[:3] == ["v1", "ingest", "artifacts"]:
            sha = parts[3]
            digest = hashlib.sha256(raw).hexdigest()
            if digest != sha:
                self._error(422, "artifact_hash_mismatch", "hash mismatch")
                return
            size_header = self.headers.get("X-Gochujang-Size")
            if size_header is not None and int(size_header) != len(raw):
                self._error(422, "artifact_size_mismatch", "size mismatch")
                return
            with fake.lock:
                fake.artifact_puts += 1
                target = fake.root / "artifacts" / sha
                deduplicated = target.exists()
                if not deduplicated:
                    tmp = target.with_name(f".{sha}.tmp")
                    tmp.write_bytes(raw)
                    os.replace(tmp, target)
            self._json(200, {"sha256": sha, "size": len(raw),
                             "deduplicated": deduplicated})
            return
        if (len(parts) == 5 and parts[:3] == ["v1", "ingest", "generations"]
                and parts[4] in ("snapshot", "status")):
            gid, kind = parts[3], parts[4]
            with fake.lock:
                state = fake.generations.get(gid)
                if state is None:
                    self._error(404, "not_found", "unknown generation")
                    return
                manifest = state["manifest"]
                info = manifest[kind]
                if hashlib.sha256(raw).hexdigest() != info["sha256"]:
                    self._error(422, "checksum_mismatch", f"{kind} hash mismatch")
                    return
                if len(raw) != int(info["size"]):
                    self._error(422, "size_mismatch", f"{kind} size mismatch")
                    return
                target_dir = fake.pending_dir(gid) / kind
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / ("gochujang.db" if kind == "snapshot"
                                       else "status.json")
                target.write_bytes(raw)
                if kind == "snapshot":
                    fake.snapshot_puts += 1
                else:
                    fake.status_puts += 1
                state["state"] = "receiving"
            self._json(200, {"generation_id": gid, kind: True})
            return
        self._error(404, "not_found", "unknown endpoint")

    # ----------------------------------------------------------- generation
    def _begin(self, raw: bytes) -> None:
        fake = self.fake
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(400, "malformed_manifest", "body is not JSON")
            return
        if not isinstance(manifest, dict):
            self._error(400, "malformed_manifest", "manifest is not an object")
            return
        if manifest.get("protocol_version") != 1 or manifest.get("format_version") != 1:
            self._error(422, "unsupported_version", "only v1 is supported")
            return
        ok, digest, expected = verify(manifest)
        if not ok:
            self._error(422, "manifest_checksum_mismatch",
                        "identity does not verify")
            return
        gid = expected
        if not GENERATION_RE.fullmatch(gid):
            self._error(422, "manifest_checksum_mismatch", "bad generation id")
            return
        with fake.lock:
            fake.begin_calls += 1
            if fake.source_id is None:
                fake.source_id = manifest.get("source_id")
            elif manifest.get("source_id") != fake.source_id:
                self._error(409, "source_mismatch", "another source owns history")
                return
            existing = fake.generations.get(gid)
            if existing is not None:
                if existing["state"] == "active":
                    self._json(200, {
                        "generation_id": gid, "state": "active",
                        "sequence": manifest["sequence"], "duplicate": True,
                        "missing_artifacts": [], "existing_artifacts": [],
                        "snapshot_present": True, "status_present": True,
                    })
                    return
                if existing["manifest"].get("manifest_sha256") != manifest.get(
                        "manifest_sha256"):
                    self._error(409, "sequence_conflict",
                                "same sequence, different manifest")
                    return
                missing, existing_shas = fake._classify_artifacts(manifest)
                pending = fake.pending_dir(gid)
                self._json(200, {
                    "generation_id": gid, "state": existing["state"],
                    "sequence": manifest["sequence"],
                    "missing_artifacts": missing,
                    "existing_artifacts": existing_shas,
                    "snapshot_present": (pending / "snapshot" / "gochujang.db").is_file(),
                    "status_present": (pending / "status" / "status.json").is_file(),
                })
                return
            if int(manifest["sequence"]) < fake.current_sequence:
                self._error(409, "stale_generation", "sequence is behind",
                            current_sequence=fake.current_sequence,
                            current_generation_id=fake.active_gid)
                return
            fake.generations[gid] = {
                "manifest": manifest, "state": "pending", "last_error": None,
            }
            missing, existing_shas = fake._classify_artifacts(manifest)
            self._json(200, {
                "generation_id": gid, "state": "pending",
                "sequence": manifest["sequence"],
                "missing_artifacts": missing,
                "existing_artifacts": existing_shas,
                "snapshot_present": False, "status_present": False,
                "limits": {"artifact_bytes": 104857600,
                           "generation_bytes": 1073741824},
            })

    def _commit(self, gid: str) -> None:
        fake = self.fake
        with fake.lock:
            fake.commit_calls += 1
            state = fake.generations.get(gid)
            if state is None:
                self._error(404, "not_found", "unknown generation")
                return
            if state["state"] == "active":
                self._json(200, {"state": "active", "generation_id": gid,
                                 "duplicate": True})
                return
            if fake.fail_next_commit > 0:
                fake.fail_next_commit -= 1
                state["last_error"] = "simulated storage failure"
                self._error(503, "storage_unavailable", "try again")
                return
            manifest = state["manifest"]
            pending = fake.pending_dir(gid)
            snapshot = pending / "snapshot" / "gochujang.db"
            status = pending / "status" / "status.json"
            if not snapshot.is_file() or not status.is_file():
                self._error(422, "missing_blob", "snapshot or status missing")
                return
            if hashlib.sha256(snapshot.read_bytes()).hexdigest() != manifest[
                    "snapshot"]["sha256"]:
                self._error(422, "checksum_mismatch", "snapshot hash")
                return
            if hashlib.sha256(status.read_bytes()).hexdigest() != manifest[
                    "status"]["sha256"]:
                self._error(422, "checksum_mismatch", "status hash")
                return
            for entry in manifest.get("artifacts", []):
                if entry.get("missing"):
                    continue
                if not fake._artifact_present(str(entry.get("sha256") or "")):
                    self._error(422, "missing_blob", "artifact missing")
                    return
            try:
                conn = sqlite3.connect(
                    f"file:{snapshot}?mode=ro&immutable=1", uri=True)
                try:
                    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        self._error(422, "integrity_check_failed", "integrity")
                        return
                    tables = {row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    if any(table not in tables for table in REQUIRED_TABLES):
                        self._error(422, "schema_mismatch", "required tables")
                        return
                    version = int(conn.execute(
                        "SELECT COALESCE(MAX(version),0) FROM schema_migrations"
                    ).fetchone()[0])
                    if version != int(manifest["schema_version"]):
                        self._error(422, "schema_mismatch", "schema version")
                        return
                    for table in COUNT_TABLES:
                        count = int(conn.execute(
                            f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                        if count != int(manifest["counts"][table]):
                            self._error(422, "count_mismatch", table)
                            return
                    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        self._error(422, "foreign_key_mismatch",
                                    "snapshot contains dangling foreign keys")
                        return
                finally:
                    conn.close()
            except sqlite3.Error:
                self._error(422, "integrity_check_failed", "sqlite error")
                return
            target = fake.generation_dir(gid)
            if target.exists():
                self._error(409, "state_conflict", "generation already exists")
                return
            os.replace(pending, target)
            (target / "manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True))
            previous = fake.active_gid
            fake.active_gid = gid
            fake.current_sequence = max(fake.current_sequence,
                                        int(manifest["sequence"]))
            state["state"] = "active"
            fake._write_current(gid, manifest)
            self._json(200, {
                "state": "active", "generation_id": gid,
                "sequence": manifest["sequence"], "activated_at": _now(),
                "previous_generation_id": previous,
                "retained": [gid] + ([previous] if previous else []),
            })


def make_cert(directory: Path) -> tuple[str, str]:
    """Generate a short-lived self-signed cert valid for gochujang-ingest.test."""
    import subprocess

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / "key.pem"
    cert = directory / "cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-days", "1", "-subj", "/CN=gochujang-ingest.test",
        "-addext", "subjectAltName=DNS:gochujang-ingest.test",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    return str(cert), str(key)
