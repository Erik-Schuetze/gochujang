"""`gochujang-api` entry point: independent lifecycle for the Observatory API."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from typing import Any

from ..paths import get_paths
from . import API_RELEASE, API_VERSION
from .config import ConfigError, init_token, load_settings
from .artifacts import SHA256_RE
from .replica import ReplicaUnavailable, pin
from .server import create_server
from .status_source import read_replica_status, read_status
from .store import probe_database

logger = logging.getLogger("gochujang.api")


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _relative(path: Any, root: Any) -> str | None:
    if path is None:
        return None
    try:
        return str(path.relative_to(root))
    except ValueError:
        return getattr(path, "name", str(path))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gochujang-api",
        description="Read-only Gochujang Observatory HTTP API")
    parser.add_argument("--root", help="repository root (default: autodetect)")
    parser.add_argument("--host", help="bind address (default: api.host)")
    parser.add_argument("--port", type=int, help="bind port (default: api.port)")
    parser.add_argument("--mode", choices=["live", "replica"],
                        help="live canonical data or a read-only replicated generation")
    parser.add_argument("--replica-root", help="replica data root containing current.json")
    parser.add_argument("--sync-stale-seconds", type=int,
                        help="age at which replication is flagged stale")
    parser.add_argument("--token-file", help="bearer token file (default: state/api.token)")
    parser.add_argument("--allow-network", action="append", metavar="CIDR",
                        help="restrict clients to this network; repeatable")
    parser.add_argument("--cors-origin", action="append", metavar="ORIGIN",
                        help="explicit browser origin; repeatable")
    parser.add_argument("--no-request-log", action="store_true",
                        help="disable per-request access logging")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--init-token", action="store_true",
                        help="create state/api.token (0600) and print it once")
    parser.add_argument("--force", action="store_true",
                        help="with --init-token, replace an existing token file")
    parser.add_argument("--check", action="store_true",
                        help="validate configuration and database access, then exit")
    parser.add_argument("--print-config", action="store_true",
                        help="print effective configuration (never the token)")
    parser.add_argument("--version", action="store_true")
    return parser


def _check(args: argparse.Namespace, paths: Any, settings: Any) -> int:
    if settings.mode == "replica":
        return _check_replica(settings)

    database = probe_database(settings.db_path)
    export = read_status(settings)
    skills_dir = settings.skills_dir
    ok = bool(database.get("available")) and not database.get(
        "missing_required_tables")
    result = {
        "ok": ok,
        "mode": "live",
        "api_version": API_VERSION,
        "release": API_RELEASE,
        "settings": settings.printable(),
        "database": database,
        "status_export": {key: export.get(key) for key in
                          ("available", "source", "generated_at", "age_seconds",
                           "stale", "reason")},
        "skills": {"available": bool(skills_dir and skills_dir.is_dir()),
                   "root": _relative(skills_dir, settings.root)},
    }
    _print_json(result)
    return 0 if ok else 1


def _check_replica(settings: Any) -> int:
    try:
        view = pin(settings.replica_root, settings.sync_stale_seconds)
    except ReplicaUnavailable as exc:
        _print_json({
            "ok": False,
            "mode": "replica",
            "api_version": API_VERSION,
            "release": API_RELEASE,
            "settings": settings.printable(),
            "replica": {"root": str(settings.replica_root),
                        "available": False, "reason": str(exc)},
        })
        return 1
    database = probe_database(view.db_path, immutable=True)
    export = read_replica_status(view, settings.status_stale_seconds)
    blobs = 0
    if view.artifacts_dir.is_dir():
        try:
            blobs = sum(1 for item in view.artifacts_dir.iterdir()
                        if item.is_file() and SHA256_RE.fullmatch(item.name))
        except OSError:
            blobs = 0
    ok = (bool(database.get("available"))
          and not database.get("missing_required_tables")
          and bool(export.get("available")))
    _print_json({
        "ok": ok,
        "mode": "replica",
        "api_version": API_VERSION,
        "release": API_RELEASE,
        "settings": settings.printable(),
        "replica": {"root": str(settings.replica_root),
                    "available": True},
        "generation": {
            "generation_id": view.generation_id,
            "sequence": view.sequence,
            "source_id": view.source_id,
            "schema_version": view.schema_version,
            "snapshot_created_at": view.snapshot_created_at,
            "received_at": view.received_at,
        },
        "sync": view.sync(),
        "database": database,
        "status_export": {key: export.get(key) for key in
                          ("available", "source", "generated_at", "age_seconds",
                           "stale", "reason")},
        "artifacts": {"root": str(view.artifacts_dir), "blobs": blobs},
    })
    return 0 if ok else 1


def _serve(server: Any) -> int:
    def _stop(signum: int, frame: Any) -> None:
        logger.info("received signal %s; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except ValueError:
        pass  # not the main thread (tests)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"gochujang-api {API_RELEASE} (API {API_VERSION})")
        return 0

    paths = get_paths(args.root)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if args.init_token:
        try:
            path, token = init_token(paths, args.token_file, force=args.force)
        except ConfigError as exc:
            print(f"gochujang-api: {exc}", file=sys.stderr)
            return 2
        _print_json({
            "ok": True,
            "token_file": _relative(path, paths.root),
            "token": token,
            "note": "Store this token outside the repository. It is printed once "
                    "and is not recoverable from the API.",
        })
        return 0

    try:
        settings = load_settings(
            paths,
            host=args.host,
            port=args.port,
            token_file=args.token_file,
            allowed_networks=args.allow_network,
            cors_origins=args.cors_origin,
            log_requests=False if args.no_request_log else None,
            mode=args.mode,
            replica_root=args.replica_root,
            sync_stale_seconds=args.sync_stale_seconds,
        )
    except ConfigError as exc:
        print(f"gochujang-api: {exc}", file=sys.stderr)
        return 2

    if args.print_config:
        _print_json(settings.printable())
        return 0

    if args.check:
        return _check(args, paths, settings)

    for warning in settings.warnings:
        logger.warning("%s", warning)
    try:
        server = create_server(settings)
    except OSError as exc:
        print(f"gochujang-api: cannot bind {settings.host}:{settings.port}: {exc}",
              file=sys.stderr)
        return 2
    logger.info("gochujang-api %s listening on http://%s:%s (mode=%s, auth=%s, "
                "db=%s)", API_RELEASE, settings.host, server.server_address[1],
                settings.mode,
                "bearer" if settings.auth_required else "none-loopback",
                (settings.replica_root if settings.mode == "replica"
                 else settings.db_path.name))
    return _serve(server)


if __name__ == "__main__":
    raise SystemExit(main())
