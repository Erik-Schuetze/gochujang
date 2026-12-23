"""Dependency-free HTTP/JSON service for the Gochujang Observatory.

The service is read-only: it never writes the database, never starts or stops
Gochu, never calls the model server, and never executes a command.  It is a
separate process from a research session so it remains available while Gochu is
idle or stopped.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import resource as resource_mod
import socket
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .. import util
from . import API_RELEASE, API_VERSION
from .artifacts import (ArtifactError, ArtifactForbidden, ArtifactNotFound,
                        StoredArtifactRegistry, content_disposition,
                        content_type)
from .config import ApiSettings
from .replica import (ACTIVE_STATES, ReplicaArtifactRegistry, ReplicaUnavailable,
                      pin)
from .serialize import error_body, list_body, sanitize_public, truncate_label
from .status_source import read_replica_status, read_status
from .store import (BadFilter, DatabaseUnavailable, ReadStore, probe_database)

logger = logging.getLogger("gochujang.api")

STREAM_CHUNK = 64 * 1024

ROUTE_RESOURCES = {
    "sessions": "sessions",
    "steps": "steps",
    "activity": "steps",
    "observations": "observations",
    "questions": "questions",
    "theories": "theories",
    "predictions": "predictions",
    "revisions": "revisions",
    "actions": "actions",
    "surprises": "surprises",
    "experiments": "experiments",
    "experiment-runs": "experiment_runs",
    "episodes": "episodes",
    "artifacts": "artifacts",
    "notes": "notes",
    "retrieval-log": "retrieval_log",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, *,
                 detail: Any = None, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail
        self.headers = headers or {}


class ApiApplication:
    def __init__(self, settings: ApiSettings):
        self.settings = settings
        self.started_monotonic = time.monotonic()
        self.started_at = util.now_iso()
        # Live mode reads only the protected content-addressed store.  The
        # mutable lab path recorded on the row is metadata, never a read path.
        self.artifacts = StoredArtifactRegistry(settings.root)

    # ------------------------------------------------------------- utilities
    def uptime_seconds(self) -> float:
        return round(time.monotonic() - self.started_monotonic, 3)

    def status_export(self) -> dict[str, Any]:
        return read_status(self.settings)

    def pause_flag(self) -> bool:
        if self.settings.mode == "replica":
            return False
        return (self.settings.root / "state" / "PAUSE").exists()

    def stop_flag(self) -> bool:
        if self.settings.mode == "replica":
            return False
        return (self.settings.root / "state" / "STOP").exists()

    def skills_summary(self) -> dict[str, Any]:
        if self.settings.mode == "replica":
            return {"available": False, "count": 0,
                    "reason": "replica mode does not export a skills directory"}
        directory = self.settings.skills_dir
        if directory is None or not directory.is_dir():
            return {"available": False, "count": 0,
                    "reason": "lab/skills directory not found"}
        count = 0
        for _root, dirs, files in os.walk(directory, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(_root) / d).is_symlink()]
            count += sum(1 for name in files
                         if not (Path(_root) / name).is_symlink())
            if count > 5000:
                break
        return {"available": True, "count": count, "root": "lab/skills"}

    def artifact_item(self, item: dict[str, Any]) -> dict[str, Any]:
        info = self.artifacts.describe(item)
        item = dict(item)
        item["file"] = info
        item["retrievable"] = info.get("retrievable", False)
        item["content_url"] = info.get("content_url")
        return item


# ---------------------------------------------------------------------------
class ApiHandler(BaseHTTPRequestHandler):
    server_version = f"gochujang-api/{API_RELEASE}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30

    # ---------------------------------------------------------------- methods
    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._handle_options()

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    # -------------------------------------------------------------- lifecycle
    @property
    def app(self) -> ApiApplication:
        return self.server.app  # type: ignore[attr-defined]

    @property
    def settings(self) -> ApiSettings:
        return self.app.settings

    def _handle(self, method: str) -> None:
        self._request_id = uuid.uuid4().hex
        self._started = time.monotonic()
        self._status_code = 500
        self._headers_sent = False
        self._want_pretty = False
        # BaseHTTPRequestHandler instances are reused for keep-alive requests.
        # current.json must be read once per *request*, not once per connection.
        self.__dict__.pop("_replica_pin", None)
        self.__dict__.pop("_replica_error", None)
        try:
            self._dispatch(method)
        except ApiError as exc:
            self._send_error(exc.status, exc.code, exc.message,
                             detail=exc.detail, headers=exc.headers)
        except BadFilter as exc:
            self._send_error(400, "invalid_query", str(exc))
        except DatabaseUnavailable as exc:
            self._send_error(503, "database_unavailable", str(exc))
        except ArtifactNotFound as exc:
            self._send_error(404, "artifact_not_found", str(exc))
        except ArtifactForbidden as exc:
            self._send_error(403, "artifact_forbidden", str(exc))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except sqlite3.Error as exc:
            logger.warning("request %s database error: %s", self._request_id, exc)
            self._send_error(503, "database_error", "database query failed")
        except Exception as exc:  # noqa: BLE001 - boundary
            logger.exception("request %s failed: %s", self._request_id, exc)
            self._send_error(500, "internal_error",
                             "internal error; see the API log")
        finally:
            if self.settings.log_requests:
                elapsed = (time.monotonic() - self._started) * 1000
                logger.info("%s %s %s %d %.1fms",
                            self._client_ip(), self.command,
                            urlsplit(self.path).path, self._status_code,
                            int(elapsed))

    def _dispatch(self, method: str) -> None:
        parts = urlsplit(self.path)
        raw_segments = [segment for segment in parts.path.split("/") if segment]
        segments = [unquote(segment) for segment in raw_segments]
        try:
            query = parse_qs(parts.query, keep_blank_values=True,
                             max_num_fields=100)
        except ValueError as exc:
            raise ApiError(400, "invalid_query",
                           "too many query parameters") from exc
        params: dict[str, str] = {}
        for key, values in query.items():
            if len(values) > 1:
                raise ApiError(400, "duplicate_query_parameter",
                               f"query parameter {key!r} was supplied more than once")
            params[key] = values[0]
        self._parse_pretty(params)

        if not self.settings.client_allowed(self._client_ip()):
            raise ApiError(403, "client_forbidden",
                           "client address is not in api.allowed_networks")
        if self.settings.auth_required and not self._authorized():
            raise ApiError(401, "unauthorized", "a valid bearer token is required",
                           headers={"WWW-Authenticate":
                                    'Bearer realm="gochujang-observatory"'})

        if not segments:
            self._only(params, set())
            return self._index()
        if segments[0] != "v1":
            raise ApiError(404, "not_found", "unknown endpoint; API is under /v1")
        if len(segments) == 1:
            self._only(params, set())
            return self._index()

        resource = segments[1]
        rest = segments[2:]

        if resource == "health" and not rest:
            self._only(params, set())
            return self._health()
        if resource == "capabilities" and not rest:
            self._only(params, set())
            return self._capabilities()
        if resource == "status" and not rest:
            return self._status(params)
        if resource == "current" and not rest:
            return self._current(params)
        if resource == "sync" and not rest:
            self._only(params, set())
            return self._sync()
        if resource == "metrics" and not rest:
            return self._metrics(params)
        if resource == "sources" and not rest:
            return self._sources(params)
        if resource == "graph" and not rest:
            return self._graph(params)
        if resource == "threads" and not rest:
            return self._threads(params)
        if resource == "memory":
            if not rest:
                return self._memory(params)
            if rest == ["search"]:
                return self._memory_search(params)
            raise ApiError(404, "not_found", "unknown memory endpoint")
        if resource == "skills" and not rest:
            self._only(params, set())
            return self._skills()
        if resource == "self-model" and not rest:
            self._only(params, set())
            return self._self_model()
        if resource == "openapi.json" and not rest:
            self._only(params, set())
            return self._openapi()
        if resource == "questions" and len(rest) == 2 and rest[1] == "thread":
            return self._thread(rest[0], params)
        if resource == "artifacts" and len(rest) == 2 and rest[1] == "content":
            self._only(params, set())
            return self._artifact_content(rest[0], method)

        mapped = ROUTE_RESOURCES.get(resource)
        if mapped is None:
            raise ApiError(404, "not_found", "unknown resource")
        if not rest:
            if resource == "activity":
                return self._activity(params)
            if resource == "steps":
                return self._activity(params)
            return self._list(mapped, params)
        if len(rest) == 1:
            self._only(params, set())
            return self._detail(mapped, rest[0])
        raise ApiError(404, "not_found", "unknown endpoint")

    # ----------------------------------------------------------------- auth
    def _authorized(self) -> bool:
        token = self.settings.token
        if not token:
            return True
        presented: str | None = None
        auth = self.headers.get("Authorization", "")
        if auth:
            pieces = auth.split(None, 1)
            if len(pieces) == 2 and pieces[0].lower() == "bearer":
                presented = pieces[1].strip()
        if presented is None:
            presented = (self.headers.get("X-API-Key") or "").strip() or None
        if not presented:
            return False
        return hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8"))

    def _client_ip(self) -> str:
        return str(self.client_address[0])

    # -------------------------------------------------------- replica pinning
    def _replica(self, *, required: bool = True) -> Any:
        """Read current.json once and pin the generation for this request."""
        if self.settings.mode != "replica":
            return None
        if not hasattr(self, "_replica_pin"):
            self._replica_pin = None
            self._replica_error: Exception | None = None
            try:
                self._replica_pin = pin(self.settings.replica_root,
                                        self.settings.sync_stale_seconds)
            except ReplicaUnavailable as exc:
                self._replica_error = exc
        if self._replica_pin is None and required:
            raise ApiError(503, "replica_unavailable",
                           str(self._replica_error or "replica is unavailable"))
        return self._replica_pin

    def _db_path(self) -> Path:
        if self.settings.mode == "replica":
            return self._replica(required=True).db_path
        return self.settings.db_path

    def _open_store(self) -> ReadStore:
        return ReadStore(self._db_path(),
                         immutable=self.settings.mode == "replica")

    def _probe(self) -> dict[str, Any]:
        if self.settings.mode == "replica":
            view = self._replica(required=False)
            if view is None:
                return {"available": False, "file": "gochujang.db",
                        "reason": str(self._replica_error
                                      or "replica is unavailable")}
            return probe_database(view.db_path, immutable=True)
        return probe_database(self.settings.db_path)

    def _status_export(self) -> dict[str, Any]:
        if self.settings.mode == "replica":
            view = self._replica(required=False)
            if view is None:
                return {
                    "available": False, "source": None, "generated_at": None,
                    "age_seconds": None, "stale": None,
                    "stale_after_seconds": self.settings.status_stale_seconds,
                    "status": None,
                    "reason": str(self._replica_error or "replica is unavailable"),
                }
            return read_replica_status(view, self.settings.status_stale_seconds)
        return read_status(self.settings)

    def _artifact_registry(self) -> Any:
        if self.settings.mode == "replica":
            return ReplicaArtifactRegistry(self._replica(required=True))
        return self.app.artifacts

    def _artifact_item(self, item: dict[str, Any]) -> dict[str, Any]:
        info = self._artifact_registry().describe(item)
        item = dict(item)
        item["file"] = info
        item["retrievable"] = info.get("retrievable", False)
        item["content_url"] = info.get("content_url")
        return item

    # --------------------------------------------------------------- helpers
    def _parse_pretty(self, params: dict[str, str]) -> None:
        raw = params.get("pretty")
        if raw is None:
            return
        low = raw.strip().lower()
        if low in ("", "1", "true", "yes", "on"):
            self._want_pretty = True
        elif low in ("0", "false", "no", "off"):
            self._want_pretty = False
        else:
            raise ApiError(400, "invalid_query", "pretty must be a boolean")

    @staticmethod
    def _only(params: dict[str, str], allowed: set[str]) -> None:
        unknown = set(params) - (allowed | {"pretty"})
        if unknown:
            raise ApiError(400, "unknown_query_parameter",
                           "unknown query parameter(s): " + ", ".join(sorted(unknown)))

    @staticmethod
    def _int_param(params: dict[str, str], name: str, default: int,
                   minimum: int, maximum: int) -> int:
        raw = params.get(name)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise ApiError(400, "invalid_query", f"{name} must be an integer") from exc
        if not (minimum <= value <= maximum):
            raise ApiError(400, "invalid_query",
                           f"{name} must be between {minimum} and {maximum}")
        return value

    @staticmethod
    def _bool_param(params: dict[str, str], name: str, default: bool) -> bool:
        raw = params.get(name)
        if raw is None or raw == "":
            return default
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ApiError(400, "invalid_query", f"{name} must be a boolean")

    def _research_scope(self, params: dict[str, str], *,
                        allowed: set[str] | None = None
                        ) -> tuple[bool, bool, bool]:
        """Parse the research/archival scope flags shared by aggregates.

        Ordinary counts omit mock sessions and synthetic-world observations.
        ``raw=true`` restores every row and is the explicit archival switch;
        ``include_mock``/``include_synthetic`` expose each dimension alone.
        """
        self._only(params, set(allowed or ()) |
                   {"include_mock", "include_synthetic", "raw"})
        raw = self._bool_param(params, "raw", False)
        include_mock = raw or self._bool_param(params, "include_mock", False)
        include_synthetic = raw or self._bool_param(params, "include_synthetic", False)
        return include_mock, include_synthetic, raw

    def _cors_origin(self) -> str | None:
        origin = self.headers.get("Origin")
        if origin and origin in self.settings.cors_origins:
            return origin
        return None

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Request-Id", self._request_id)
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; frame-ancestors 'none'")
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Expose-Headers",
                             "X-Request-Id, ETag, Content-Disposition")

    def _send_bytes(self, status: int, body: bytes, content_type_header: str, *,
                    headers: dict[str, str] | None = None,
                    omit_length: bool = False) -> None:
        if self._headers_sent:
            return
        self._status_code = status
        self.send_response(status)
        self.send_header("Content-Type", content_type_header)
        if not omit_length:
            self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self._headers_sent = True
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status: int, body: dict[str, Any], *,
                   headers: dict[str, str] | None = None) -> None:
        text = json.dumps(body, ensure_ascii=False, indent=2 if self._want_pretty else None,
                          separators=None if self._want_pretty else (",", ":"))
        self._send_bytes(status, text.encode("utf-8"),
                         "application/json; charset=utf-8", headers=headers)

    def _send_error(self, status: int, code: str, message: str, *,
                    detail: Any = None, headers: dict[str, str] | None = None) -> None:
        if self._headers_sent:
            self.close_connection = True
            return
        body = error_body(code, message, status=status, detail=detail,
                          api_version=API_VERSION)
        self._send_json(status, body, headers=headers)

    def _method_not_allowed(self) -> None:
        self._request_id = uuid.uuid4().hex
        self._started = time.monotonic()
        self._headers_sent = False
        self._want_pretty = False
        # A rejected write may carry an unread body; do not reuse the socket.
        self.close_connection = True
        self._send_error(405, "method_not_allowed",
                         "the API is read-only; use GET, HEAD or OPTIONS",
                         headers={"Allow": "GET, HEAD, OPTIONS"})

    def _handle_options(self) -> None:
        self._request_id = uuid.uuid4().hex
        self._started = time.monotonic()
        self._headers_sent = False
        self._want_pretty = False
        if not self.settings.client_allowed(self._client_ip()):
            self._send_error(403, "client_forbidden",
                             "client address is not in api.allowed_networks")
            return
        origin = self.headers.get("Origin")
        if not self.settings.cors_origins or not origin or \
                origin not in self.settings.cors_origins:
            self._method_not_allowed()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, X-API-Key, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s %s", self._client_ip(), fmt % args)

    # -------------------------------------------------------------- endpoints
    def _index(self) -> None:
        endpoints = [
            "/v1/health", "/v1/capabilities", "/v1/openapi.json",
            "/v1/status", "/v1/current",
            "/v1/sessions", "/v1/sessions/{id}", "/v1/activity", "/v1/steps",
            "/v1/steps/{id}",
            "/v1/observations", "/v1/observations/{id}",
            "/v1/questions", "/v1/questions/{id}", "/v1/questions/{id}/thread",
            "/v1/threads",
            "/v1/theories", "/v1/theories/{id}",
            "/v1/predictions", "/v1/predictions/{id}",
            "/v1/revisions", "/v1/revisions/{id}",
            "/v1/actions", "/v1/actions/{id}",
            "/v1/experiments", "/v1/experiments/{id}",
            "/v1/experiment-runs", "/v1/experiment-runs/{id}",
            "/v1/surprises", "/v1/surprises/{id}",
            "/v1/episodes", "/v1/episodes/{id}",
            "/v1/notes", "/v1/notes/{id}",
            "/v1/retrieval-log", "/v1/retrieval-log/{id}",
            "/v1/artifacts", "/v1/artifacts/{id}", "/v1/artifacts/{id}/content",
            "/v1/graph", "/v1/memory", "/v1/memory/search", "/v1/sources",
            "/v1/skills", "/v1/self-model", "/v1/metrics", "/v1/sync",
        ]
        self._send_json(200, {
            "object": "index",
            "api_version": API_VERSION,
            "release": API_RELEASE,
            "read_only": True,
            "documentation": "docs/API.md",
            "openapi": "/v1/openapi.json",
            "endpoints": endpoints,
        })

    def _health(self) -> None:
        settings = self.settings
        replica = settings.mode == "replica"
        view = self._replica(required=False) if replica else None
        database = self._probe()
        if replica and view is None:
            export: dict[str, Any] = {
                "available": False, "source": None, "generated_at": None,
                "age_seconds": None, "stale": None,
                "stale_after_seconds": settings.status_stale_seconds,
                "status": None,
                "reason": str(self._replica_error or "replica is unavailable"),
            }
        else:
            export = self._status_export()

        session: dict[str, Any] | None = None
        last_step: dict[str, Any] | None = None
        db_ok = bool(database.get("available")) and not database.get(
            "missing_required_tables")
        if db_ok:
            try:
                with self._open_store() as store:
                    session = store.latest_session()
                    step = store.latest_step()
                    if step:
                        last_step = {key: step.get(key) for key in
                                     ("id", "session_id", "n", "phase", "kind",
                                      "status", "created_at")}
            except DatabaseUnavailable as exc:
                database = {**database, "available": False, "reason": str(exc)}
                db_ok = False

        status_doc = export.get("status") if export.get("available") else None
        reported_state = (status_doc.get("state")
                          if isinstance(status_doc, dict) else None)
        if not reported_state and session:
            reported_state = session.get("status")
        if not reported_state:
            reported_state = "unknown"
        state = reported_state
        last_reported_state: str | None = None
        last_reported_at: Any = None
        if replica:
            status_stale = (not export.get("available")) or bool(export.get("stale"))
            if status_stale or reported_state in ACTIVE_STATES:
                state = "unknown"
                last_reported_state = str(reported_state)
                last_reported_at = export.get("generated_at")
            if session is not None:
                session = {**session, "current": False}

        if not db_ok:
            overall = "unavailable"
        elif (not export.get("available")) or database.get("schema_newer_than_api"):
            overall = "degraded"
        else:
            overall = "ok"

        sync_obj: dict[str, Any] | None = None
        if replica:
            if view is not None:
                sync_obj = view.sync()
                if sync_obj.get("stale") and overall == "ok":
                    overall = "degraded"
            else:
                sync_obj = {
                    "mode": "replica", "available": False,
                    "age_seconds": None, "stale": True,
                    "stale_after_seconds": settings.sync_stale_seconds,
                    "reason": str(self._replica_error or "replica is unavailable"),
                }

        checks = [
            {"name": "api", "ok": True, "detail": "process is serving"},
            {"name": "database", "ok": db_ok,
             "detail": database.get("reason") or database.get("file")},
            {"name": "required_tables", "ok": not database.get("missing_required_tables"),
             "detail": database.get("missing_required_tables") or "present"},
            {"name": "status_export", "ok": export["available"],
             "detail": export.get("source") or export.get("reason")},
            {"name": "schema_compatible",
             "ok": not database.get("schema_newer_than_api"),
             "detail": {"db": database.get("schema_version"),
                        "api": database.get("api_known_schema_version")}},
            {"name": "authentication",
             "ok": settings.auth_required or settings.loopback,
             "detail": "bearer token required" if settings.auth_required
             else ("loopback only" if settings.loopback else "missing token")},
        ]
        if replica:
            checks.append({
                "name": "replication",
                "ok": bool(sync_obj and sync_obj.get("available")
                           and not sync_obj.get("stale")),
                "detail": {"generation_id": (sync_obj or {}).get("generation_id"),
                           "stale": (sync_obj or {}).get("stale")},
            })

        gochujang: dict[str, Any] = {
            "state": state,
            "session": session,
            "last_step": last_step,
            "pause_requested": self.app.pause_flag(),
            "stop_requested": self.app.stop_flag(),
            "status_export": {key: export.get(key) for key in
                              ("available", "source", "generated_at",
                               "age_seconds", "stale")},
        }
        if replica:
            gochujang["mode"] = "replica"
            gochujang["reachability"] = "unknown"
            if last_reported_state is not None:
                gochujang["last_reported_state"] = last_reported_state
                gochujang["last_reported_at"] = last_reported_at
        body = {
            "object": "health",
            "api_version": API_VERSION,
            "release": API_RELEASE,
            "generated_at": util.now_iso(),
            "status": overall,
            "mode": settings.mode,
            "uptime_seconds": self.app.uptime_seconds(),
            "api": {
                "started_at": self.app.started_at,
                "bind": settings.public_bind(),
                "auth_required": settings.auth_required,
                "read_only": True,
                "allowed_network_count": len(settings.allowed_networks),
                "cors_origin_count": len(settings.cors_origins),
            },
            "database": database,
            "gochujang": gochujang,
            "checks": checks,
            "warnings": list(settings.warnings),
        }
        if replica:
            body["sync"] = sync_obj
        self._send_json(200 if db_ok else 503, body)

    def _capabilities(self) -> None:
        database = self._probe()
        export = self._status_export()
        skills = self.app.skills_summary()
        replica = self.settings.mode == "replica"
        db_ok = bool(database.get("available")) and not database.get(
            "missing_required_tables")
        capabilities = {
            "health": {"available": True},
            "status_exports": {"available": export["available"],
                               "sources": ["state/status.json", "lab/out/status.json"]},
            "current": {"available": db_ok},
            "sessions": {"available": db_ok, "provenance": True},
            "activity": {"available": db_ok},
            "observations": {"available": db_ok, "sources": True,
                             "provenance": True,
                             "source_fields": ["source", "requested_url",
                                               "final_url", "retrieved_at",
                                               "http_status", "content_type",
                                               "raw_sha256", "provenance_json"]},
            "observation_sources": {"available": db_ok, "derived": False,
                                    "source": "observation_sources table"},
            "questions": {"available": db_ok, "lifecycle": True},
            "question_events": {"available": db_ok, "derived": False,
                                "source": "question_events table"},
            "threads": {"available": db_ok, "derived": True,
                        "source": "questions.parent_id, origin_json"},
            "theories": {"available": db_ok},
            "predictions": {"available": db_ok},
            "revisions": {"available": db_ok},
            "actions": {"available": db_ok},
            "experiments": {"available": db_ok},
            "experiment_runs": {"available": db_ok},
            "surprises": {"available": db_ok},
            "episodes": {"available": db_ok},
            "notes": {"available": db_ok},
            "artifacts": {"available": db_ok,
                          "mode": ("content-addressed replica blobs" if replica
                                   else "content-addressed protected store"),
                          "roots": ([] if replica else
                                    ["state/artifact-store/blobs"])},
            "sources": {"available": db_ok, "derived": True,
                        "source": "observations.source, requested_url, final_url "
                                  "and provenance_json",
                        "filters": ["include_mock", "include_synthetic", "raw"]},
            "research_graph": {"available": db_ok, "derived": True,
                               "source": "recorded foreign keys and cited ids",
                               "provenance": True,
                               "filters": ["include_mock", "include_synthetic",
                                           "raw"]},
            "memory_search": {"available": db_ok, "engine": "SQLite FTS5",
                              "filters": ["include_mock", "include_synthetic",
                                          "raw"]},
            "skills": {"available": skills["available"], "mode": "directory listing",
                       "execution": False, **({"count": skills["count"]}
                                              if skills["available"] else {})},
            "self_model": {"available": False,
                           "reason": "Gochujang M1 does not implement a harness-owned "
                                     "self-model; the API does not fabricate one"},
            "runtime_metrics": {"available": db_ok or export["available"]},
            "controls": {"available": False,
                         "reason": "read-only API; use the gochujang CLI for pause/resume/stop"},
            "dashboard": {"available": False,
                          "reason": "the web dashboard is delegated to the observatory repository"},
        }
        self._send_json(200, {
            "object": "capabilities",
            "api_version": API_VERSION,
            "release": API_RELEASE,
            "generated_at": util.now_iso(),
            "mode": self.settings.mode,
            "read_only": True,
            "database": database,
            "authentication": {
                "required": self.settings.auth_required,
                "schemes": (["bearer", "x-api-key"]
                            if self.settings.auth_required else []),
                "loopback": self.settings.loopback,
            },
            "capabilities": capabilities,
            "provenance": {
                "values": ["real", "mock", "calibration", "unknown"],
                "rule": "trigger/mode/model metadata recorded by the harness; "
                        "no inference from research prose",
            },
            "limitations": [
                "Read-only. No write, control, scheduler, or model endpoints.",
                "Threads and the research graph are derived views; no thread or "
                "graph tables exist in the M1 schema.",
                "The self-model is not implemented in M1.",
                "Independent evaluation is not implemented in M1; experiment "
                "criteria verdicts are harness-run.",
                "Skills are listed as files; there is no skill executor.",
                "Offset pagination can shift while Gochu writes; use since/until "
                "for polling.",
                "Artifact hashes are the values recorded at registration; the API "
                "does not re-hash file content.",
                "Lists and aggregates default to research scope: mock sessions and "
                "synthetic-world observations are omitted unless include_mock, "
                "include_synthetic or raw=true is supplied. Detail endpoints "
                "remain archival and always return a row by id.",
                "Source and activity aggregates describe fetch volume, not "
                "editorial importance; the observatory must not rank research "
                "questions by how often a source or tool appears.",
            ],
        })

    def _status(self, params: dict[str, str]) -> None:
        replica = self.settings.mode == "replica"
        include_mock, include_synthetic, raw = self._research_scope(params)
        export = self._status_export()
        body: dict[str, Any] = {
            "object": "status",
            "api_version": API_VERSION,
            "generated_at": util.now_iso(),
            "mode": self.settings.mode,
            **{key: export.get(key) for key in
               ("available", "source", "generated_at", "age_seconds", "stale",
                "stale_after_seconds", "reason")},
        }
        body["status"] = export.get("status")
        if not export["available"]:
            try:
                with self._open_store() as store:
                    # The derived fallback is synthesized from research rows
                    # (titles, summaries, artifacts); it gets the same egress
                    # sanitization as a normal status export.
                    body["derived"] = sanitize_public(store.status_derived(
                        include_mock=include_mock,
                        include_synthetic=include_synthetic))
            except DatabaseUnavailable as exc:
                body["derived"] = None
                body["reason"] = f"{body.get('reason')}; database: {exc}"
        body["scope"] = {"include_mock": include_mock,
                         "include_synthetic": include_synthetic,
                         "raw": raw}
        body["operational"] = {
            "pause_requested": self.app.pause_flag(),
            "stop_requested": self.app.stop_flag(),
        }
        sync_obj = self._replica().sync() if replica else None
        body["freshness"] = {
            "kind": "replica_snapshot" if replica else "live_export",
            "generated_at": export.get("generated_at"),
            "age_seconds": export.get("age_seconds"),
            "stale": export.get("stale"),
            "stale_after_seconds": export.get("stale_after_seconds"),
            "generation_id": (sync_obj or {}).get("generation_id"),
            "received_at": (sync_obj or {}).get("received_at"),
        }
        body["agent_activity"] = {
            "determinable": not replica,
            "session_current": not replica,
            "reason": ("live API reads the canonical database" if not replica
                       else "a replica can report only what was last published"),
        }
        if replica:
            body["sync"] = sync_obj
        self._send_json(200, body)

    def _current(self, params: dict[str, str]) -> None:
        replica = self.settings.mode == "replica"
        include_mock, include_synthetic, raw = self._research_scope(params)
        with self._open_store() as store:
            export = self._status_export()
            session = store.latest_session(include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            status_doc = (export.get("status") if export["available"]
                          else sanitize_public(store.status_derived(
                              include_mock=include_mock,
                              include_synthetic=include_synthetic)))
            counts = store.stats(include_mock=include_mock,
                                 include_synthetic=include_synthetic, raw=raw)
            body = {
                "object": "current",
                "api_version": API_VERSION,
                "generated_at": util.now_iso(),
                "mode": self.settings.mode,
                "status_export": {key: export.get(key) for key in
                                  ("available", "source", "age_seconds", "stale",
                                   "generated_at", "reason")},
                "status": status_doc,
                "session": session,
                "active_question": store.active_question(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "open_questions": store.open_questions(
                    8, include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "unresolved_predictions": store.unresolved_predictions(
                    8, include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "recent_activity": store.recent_activity(
                    15, include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "latest_episode": store.latest_episode(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "latest_theory": store.latest_theory(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "latest_experiment": store.latest_experiment(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "last_surprise": store.latest_surprise(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "last_artifact": store.latest_artifact(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "evidence_balance": store.evidence_balance(
                    include_mock=include_mock,
                    include_synthetic=include_synthetic),
                "counts": counts,
                "raw_counts": store.counts(),
                "scope": counts.get("filters"),
                "agent_activity": {
                    "determinable": not replica,
                    "session_current": not replica,
                    "reason": ("live API reads the canonical database"
                               if not replica else
                               "a replica can report only what was last published"),
                },
            }
            if replica and session is not None:
                body["session"] = {**session, "current": False}
        if replica:
            sync_obj = self._replica().sync()
            body["sync"] = sync_obj
            body["freshness"] = {
                "kind": "replica_snapshot",
                "generation_id": sync_obj.get("generation_id"),
                "received_at": sync_obj.get("received_at"),
                "age_seconds": sync_obj.get("age_seconds"),
                "stale": sync_obj.get("stale"),
                "stale_after_seconds": sync_obj.get("stale_after_seconds"),
            }
        else:
            body["freshness"] = {
                "kind": "live_export",
                "generated_at": export.get("generated_at"),
                "age_seconds": export.get("age_seconds"),
                "stale": export.get("stale"),
            }
        self._send_json(200, body)

    def _sync(self) -> None:
        if self.settings.mode != "replica":
            self._send_json(200, {
                "object": "sync",
                "api_version": API_VERSION,
                "mode": "live",
                "available": False,
                "reason": "live mode serves the canonical database directly",
            })
            return
        view = self._replica()
        body = {"object": "sync", "api_version": API_VERSION, **view.sync()}
        self._send_json(200, body)

    def _list(self, resource: str, params: dict[str, str]) -> None:
        settings = self.settings
        with self._open_store() as store:
            items, total, page = store.list_resource(
                resource, params,
                default_page_size=settings.default_page_size,
                max_page_size=settings.max_page_size)
        if resource == "artifacts":
            items = [self._artifact_item(item) for item in items]
        body = list_body(resource, items, total=total, limit=page.limit,
                         offset=page.offset, order=page.order,
                         api_version=API_VERSION)
        self._send_json(200, body)

    def _activity(self, params: dict[str, str]) -> None:
        settings = self.settings
        with self._open_store() as store:
            items, total, page = store.list_activity(
                params, default_page_size=settings.default_page_size,
                max_page_size=settings.max_page_size)
        body = list_body("steps", items, total=total, limit=page.limit,
                         offset=page.offset, order=page.order,
                         api_version=API_VERSION,
                         extra={"note": "Harness-recorded step metadata. Model text "
                                        "and reasoning live in /v1/steps/{id} and are "
                                        "model output, not harness facts."})
        self._send_json(200, body)

    def _detail(self, resource: str, item_id: str) -> None:
        with self._open_store() as store:
            item = store.get_resource(resource, item_id)
        if item is None:
            raise ApiError(404, "not_found", f"{resource} record not found")
        if resource == "artifacts":
            item = self._artifact_item(item)
        if resource == "steps":
            item["detail_is_model_text"] = item.get("phase") == "model"
        item = dict(item)
        item["api_version"] = API_VERSION
        item["generated_at"] = util.now_iso()
        self._send_json(200, item)

    def _threads(self, params: dict[str, str]) -> None:
        settings = self.settings
        include_mock, include_synthetic, raw = self._research_scope(
            params, allowed={"limit", "offset", "order", "since", "until",
                             "session_id", "kind", "status", "q"})
        with self._open_store() as store:
            items, total, page = store.threads(
                params, default_page_size=settings.default_page_size,
                max_page_size=settings.max_page_size)
        body = list_body("threads", items, total=total, limit=page.limit,
                         offset=page.offset, order=page.order,
                         api_version=API_VERSION,
                         extra={"scope": {"include_mock": include_mock,
                                          "include_synthetic": include_synthetic,
                                          "raw": raw},
                                "note": "Derived from questions.parent_id. Root "
                                        "questions are listed; use "
                                        "/v1/questions/{id}/thread for one thread."})
        self._send_json(200, body)

    def _thread(self, question_id: str, params: dict[str, str]) -> None:
        include_mock, include_synthetic, raw = self._research_scope(params)
        with self._open_store() as store:
            thread = store.thread(question_id, include_mock=include_mock,
                                  include_synthetic=include_synthetic)
        if thread is None:
            raise ApiError(404, "not_found", "question record not found")
        thread["scope"] = {"include_mock": include_mock,
                           "include_synthetic": include_synthetic,
                           "raw": raw}
        thread["api_version"] = API_VERSION
        thread["generated_at"] = util.now_iso()
        self._send_json(200, thread)

    def _graph(self, params: dict[str, str]) -> None:
        include_mock, include_synthetic, raw = self._research_scope(
            params, allowed={"session_id", "include_observations", "limit"})
        session_id = params.get("session_id") or None
        include_observations = self._bool_param(params, "include_observations", True)
        limit = self._int_param(params, "limit", 5000, 1, 20000)
        with self._open_store() as store:
            graph = store.graph(session_id=session_id,
                                include_observations=include_observations,
                                limit=limit, include_mock=include_mock,
                                include_synthetic=include_synthetic)
        graph["scope"] = {"include_mock": include_mock,
                          "include_synthetic": include_synthetic,
                          "raw": raw}
        graph["api_version"] = API_VERSION
        graph["generated_at"] = util.now_iso()
        self._send_json(200, graph)

    def _memory(self, params: dict[str, str]) -> None:
        include_mock, include_synthetic, raw = self._research_scope(params)
        with self._open_store() as store:
            memory = store.memory_overview(include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            memory["evidence_balance"] = store.evidence_balance(
                include_mock=include_mock,
                include_synthetic=include_synthetic)
        memory["skills"] = self.app.skills_summary()
        memory["self_model"] = {"available": False,
                                "reason": "not implemented in M1"}
        memory["scope"] = {"include_mock": include_mock,
                           "include_synthetic": include_synthetic,
                           "raw": raw}
        memory["object"] = "memory"
        memory["api_version"] = API_VERSION
        memory["generated_at"] = util.now_iso()
        self._send_json(200, memory)

    def _memory_search(self, params: dict[str, str]) -> None:
        include_mock, include_synthetic, raw = self._research_scope(
            params, allowed={"q", "kinds", "limit"})
        query = params.get("q", "").strip()
        if not query:
            raise ApiError(400, "missing_query", "q is required")
        kinds_raw = params.get("kinds")
        kinds = None
        if kinds_raw is not None:
            kinds = [part.strip() for part in kinds_raw.split(",") if part.strip()]
            if not kinds:
                raise ApiError(400, "invalid_query", "kinds must not be empty")
        limit = self._int_param(params, "limit", 20, 1, 100)
        with self._open_store() as store:
            result = store.search(query, kinds=kinds, limit=limit,
                                  include_mock=include_mock,
                                  include_synthetic=include_synthetic)
        if not result.get("terms"):
            raise ApiError(400, "invalid_query",
                           "q has no searchable terms (2+ alphanumeric characters)")
        result["scope"] = {"include_mock": include_mock,
                           "include_synthetic": include_synthetic,
                           "raw": raw}
        result["object"] = "memory_search"
        result["api_version"] = API_VERSION
        result["generated_at"] = util.now_iso()
        result["note"] = ("SQLite FTS5 over harness-recorded text. score is bm25 "
                          "(lower is better); snippets are excerpts.")
        self._send_json(200, result)

    def _skills(self) -> None:
        directory = self.settings.skills_dir
        if directory is None or not directory.is_dir():
            self._send_json(200, {
                "object": "skills", "api_version": API_VERSION,
                "generated_at": util.now_iso(), "available": False,
                "reason": "lab/skills directory not found", "items": [],
            })
            return
        items: list[dict[str, Any]] = []
        skipped_symlinks = 0
        truncated = False
        for root, dirs, files in os.walk(directory, followlinks=False):
            for dirname in dirs:
                if (Path(root) / dirname).is_symlink():
                    skipped_symlinks += 1
            dirs[:] = sorted(d for d in dirs
                             if not (Path(root) / d).is_symlink())
            for name in sorted(files):
                path = Path(root) / name
                if path.is_symlink():
                    skipped_symlinks += 1
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                rel = path.relative_to(directory)
                items.append({
                    "name": str(rel),
                    "size": info.st_size,
                    "modified_at": datetime.fromtimestamp(
                        info.st_mtime, tz=UTC).isoformat(timespec="seconds"),
                    "executable": os.access(path, os.X_OK),
                })
                if len(items) >= 2000:
                    truncated = True
                    break
            if truncated:
                break
        items.sort(key=lambda item: item["name"])
        self._send_json(200, {
            "object": "skills", "api_version": API_VERSION,
            "generated_at": util.now_iso(), "available": True,
            "root": "lab/skills", "items": items,
            "truncated": truncated, "skipped_symlinks": skipped_symlinks,
            "note": "Directory listing only; the M1 harness does not execute skills.",
        })

    def _self_model(self) -> None:
        self._send_json(200, {
            "object": "self_model",
            "api_version": API_VERSION,
            "generated_at": util.now_iso(),
            "available": False,
            "implemented": False,
            "reason": "Gochujang M1 does not implement a harness-owned operational "
                      "self-model. The API returns no fabricated summary.",
            "expected_sources": [],
        })

    def _metrics(self, params: dict[str, str]) -> None:
        settings = self.settings
        include_mock, include_synthetic, raw = self._research_scope(params)
        export = self._status_export()
        with self._open_store() as store:
            counts = store.stats(include_mock=include_mock,
                                 include_synthetic=include_synthetic, raw=raw)
            raw_counts = store.counts()
            session = store.latest_session(include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            usage = store.step_usage(session["id"]) if session else None
            tool_counts = store.tool_counts(
                None, include_mock=include_mock,
                include_synthetic=include_synthetic)
            latest_tool_counts = (
                store.tool_counts(session["id"], include_mock=include_mock,
                                  include_synthetic=include_synthetic)
                if session else {})
            experiment_metrics = store.experiment_metrics(
                include_mock=include_mock,
                include_synthetic=include_synthetic)
            evidence = store.evidence_balance(
                include_mock=include_mock,
                include_synthetic=include_synthetic)
            sizes = ReadStore.file_sizes(self._db_path())
            schema_version = store.schema_version()
            provenance = store.sessions_by_provenance()
            statuses = store.sessions_by_status()
        model = None
        budgets = None
        status_doc = export.get("status") if export["available"] else None
        if isinstance(status_doc, dict):
            model = status_doc.get("model")
            budgets = status_doc.get("budgets")
        if model is None and session:
            model = sanitize_public(session.get("model_meta"))
        try:
            load = list(os.getloadavg())
        except (OSError, AttributeError):
            load = None
        usage_info = resource_mod.getrusage(resource_mod.RUSAGE_SELF)
        body = {
            "object": "metrics",
            "api_version": API_VERSION,
            "generated_at": util.now_iso(),
            "scope": {"include_mock": include_mock,
                      "include_synthetic": include_synthetic,
                      "raw": raw},
            "api": {
                "uptime_seconds": self.app.uptime_seconds(),
                "started_at": self.app.started_at,
                "max_rss_bytes": int(usage_info.ru_maxrss) * 1024,
                "cpu_user_seconds": round(usage_info.ru_utime, 3),
                "cpu_system_seconds": round(usage_info.ru_stime, 3),
            },
            "database": {
                "schema_version": schema_version,
                **sizes,
                "counts": counts,
                "raw_counts": raw_counts,
                "counts_scope": counts.get("filters"),
            },
            "gochujang": {
                "state": (status_doc or {}).get("state") if isinstance(status_doc, dict)
                else (session.get("status") if session else "unknown"),
                "status_export": {key: export.get(key) for key in
                                  ("available", "source", "age_seconds", "stale")},
                "sessions_by_provenance": provenance,
                "sessions_by_status": statuses,
                "latest_session": session,
                "latest_session_usage": usage,
                "tool_calls": tool_counts,
                "latest_session_tool_calls": latest_tool_counts,
                "experiments": experiment_metrics,
                "evidence_balance": evidence,
                "budgets": budgets,
            },
            "model": model,
            "resources": {"load_average": load},
        }
        self._send_json(200, body)

    def _sources(self, params: dict[str, str]) -> None:
        """Aggregate observation provenance for the research surface.

        This is a derived view, not an importance ranking: a domain appearing
        often means it was fetched often, not that it matters editorially.
        """
        include_mock, include_synthetic, raw = self._research_scope(
            params, allowed={"limit"})
        limit = self._int_param(params, "limit", 25, 1, 200)
        with self._open_store() as store:
            breakdown = store.source_breakdown(
                limit=limit, include_mock=include_mock,
                include_synthetic=include_synthetic)
        body = {
            "object": "sources",
            "api_version": API_VERSION,
            "generated_at": util.now_iso(),
            "mode": self.settings.mode,
            "read_only": True,
            **breakdown,
            "scope": {"include_mock": include_mock,
                      "include_synthetic": include_synthetic,
                      "raw": raw},
            "note": ("Derived from recorded observations. Frequency reflects "
                     "fetch activity, not editorial importance. Mock sessions "
                     "and synthetic-world observations are omitted unless "
                     "include_mock/include_synthetic/raw is set."),
        }
        self._send_json(200, body)

    def _artifact_content(self, artifact_id: str, method: str) -> None:
        with self._open_store() as store:
            row = store.get_resource("artifacts", artifact_id)
        if row is None:
            raise ApiError(404, "not_found", "artifact record not found")
        name = str(row.get("name") or row.get("path") or artifact_id)
        media, inline = content_type(name)
        try:
            registry = self._artifact_registry()
            with registry.open(row) as handle:
                etag = registry.etag(row, handle)
                if self._if_none_match(etag):
                    self._send_not_modified(etag)
                    return
                headers = {
                    "ETag": etag,
                    "Content-Disposition": content_disposition(name, inline),
                    "Accept-Ranges": "none",
                    "Last-Modified": formatdate(handle.st_mtime_ns / 1_000_000_000,
                                                usegmt=True),
                }
                self._status_code = 200
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(handle.size))
                self._security_headers()
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self._headers_sent = True
                if method == "HEAD":
                    return
                while True:
                    chunk = handle.read(STREAM_CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except ArtifactNotFound:
            raise
        except ArtifactForbidden:
            raise
        except ArtifactError as exc:
            raise ApiError(404, "artifact_unavailable", str(exc)) from exc

    def _if_none_match(self, etag: str) -> bool:
        header = self.headers.get("If-None-Match")
        if not header:
            return False
        candidates = [part.strip() for part in header.split(",")]
        return "*" in candidates or etag in candidates

    def _send_not_modified(self, etag: str) -> None:
        self._status_code = 304
        self.send_response(304)
        self.send_header("ETag", etag)
        self._security_headers()
        self.end_headers()
        self._headers_sent = True

    def _openapi(self) -> None:
        path = self.settings.openapi_path
        try:
            if path is None:
                raise OSError("no openapi path configured")
            data = path.read_bytes()
        except OSError as exc:
            raise ApiError(503, "openapi_unavailable",
                           "OpenAPI document is not available: "
                           f"{exc.strerror or type(exc).__name__}") from exc
        self._send_bytes(200, data, "application/json; charset=utf-8")


# ---------------------------------------------------------------------------
class GochujangApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], app: ApiApplication):
        self.app = app
        super().__init__(address, ApiHandler)


class GochujangApiServerV6(GochujangApiServer):
    address_family = socket.AF_INET6


def create_server(settings: ApiSettings) -> GochujangApiServer:
    server_class = GochujangApiServerV6 if ":" in settings.host else GochujangApiServer
    app = ApiApplication(settings)
    return server_class((settings.host, settings.port), app)
