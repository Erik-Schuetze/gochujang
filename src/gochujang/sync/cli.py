"""``gochujang-publish`` command line (also reached as ``gochujang publish``)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .. import config as config_mod
from ..paths import get_paths
from .config import PublishConfigError, load_publish_settings
from .publisher import Publisher, local_status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gochujang-publish",
        description="Publish a sanitized Gochujang research snapshot to the "
                    "observatory ingestion endpoint")
    parser.add_argument("--root", help="repository root (default: autodetect)")
    parser.add_argument("--status", action="store_true",
                        help="show local publisher state and configuration; no upload")
    parser.add_argument("--dry-run", action="store_true",
                        help="build and validate a snapshot without uploading")
    parser.add_argument("--force", action="store_true",
                        help="abandon a pending generation and start a fresh one")
    parser.add_argument("--url", help="ingest base URL (default: contract URL)")
    parser.add_argument("--token-file", help="bearer token file (mode 0600)")
    parser.add_argument("--connect-addr", metavar="HOST:PORT",
                        help="TCP destination override; SNI/Host/TLS still use --url")
    parser.add_argument("--attempts", type=int, help="attempts per request (1-20)")
    parser.add_argument("--timeout", type=float, metavar="SECONDS",
                        help="HTTP timeout (0.1-600)")
    parser.add_argument("--trigger", default="manual",
                        help="trigger label recorded in local state")
    return parser


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def run_command(paths: Any, cfg: Any, *, status: bool = False,
                dry_run: bool = False, force: bool = False,
                url: str | None = None, token_file: str | None = None,
                connect_addr: str | None = None, attempts: int | None = None,
                timeout_s: float | None = None, trigger: str = "manual") -> int:
    try:
        settings = load_publish_settings(
            paths, cfg, url=url, token_file=token_file,
            connect_addr=connect_addr, attempts=attempts, timeout_s=timeout_s,
            require_token=not (status or dry_run))
    except PublishConfigError as exc:
        _print({"ok": False, "state": "config_error", "error": str(exc),
                "code": "config_error"})
        return 2

    if status:
        payload = local_status(paths)
        payload["config"] = settings.printable()
        payload["ok"] = True
        _print(payload)
        return 0

    outcome = Publisher(paths, settings).publish(
        dry_run=dry_run, force=force, trigger=trigger)
    payload = outcome.as_dict()
    payload["config"] = settings.printable()
    _print(payload)
    if outcome.ok:
        return 0
    if outcome.retryable:
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = get_paths(args.root)
    cfg = config_mod.load(paths)
    return run_command(
        paths, cfg, status=args.status, dry_run=args.dry_run,
        force=args.force, url=args.url, token_file=args.token_file,
        connect_addr=args.connect_addr, attempts=args.attempts,
        timeout_s=args.timeout, trigger=args.trigger)


if __name__ == "__main__":
    raise SystemExit(main())
