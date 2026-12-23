"""Best-effort detached publication after a research session.

This module must never raise into the research loop: launching the publisher is
fire-and-forget, low priority and independent.  A crash or a missing network
endpoint cannot delay or invalidate a session.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..paths import Paths


def _repo_root() -> Path:
    # src/gochujang/sync/trigger.py -> repository root
    return Path(__file__).resolve().parents[3]


def _configured() -> bool:
    if os.environ.get("GOCHUJANG_PUBLISH_DISABLE_TRIGGER", "").strip() in (
            "1", "true", "yes", "on"):
        return False
    if any(os.environ.get(key, "").strip() for key in
           ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_INGEST_TOKEN")):
        return True
    env_file = Path(os.environ.get(
        "GOCHUJANG_PUBLISH_ENV_FILE", "~/.config/gochujang/publish.env")).expanduser()
    try:
        text = env_file.read_text(encoding="utf-8")
    except OSError:
        return False
    return any(key in text for key in
               ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_INGEST_TOKEN", "GOCHUJANG_PUBLISH_URL"))


def _log_handle(paths: Paths):
    """Open the publisher log for append, or return None if unavailable.

    Detached publication must never be a silent black box: a denylist abort or
    an unexpected traceback has to leave a trace the operator can find.
    """
    try:
        paths.logs.mkdir(parents=True, exist_ok=True)
        return open(paths.logs / "publish.log", "ab", buffering=0)
    except OSError:
        return None


def launch(paths: Paths, trigger: str = "session") -> subprocess.Popen | None:
    """Start the publisher in a detached process.  Never blocks or raises."""
    log = None
    try:
        if not _configured():
            return None
        launcher = _repo_root() / "bin" / "gochujang-publish"
        if launcher.exists():
            command = [str(launcher), "--root", str(paths.root),
                       "--trigger", trigger]
        else:
            command = [sys.executable, "-I", str(Path(__file__).with_name("cli.py")),
                       "--root", str(paths.root), "--trigger", trigger]
        log = _log_handle(paths)
        output = log if log is not None else subprocess.DEVNULL
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=output,
            stderr=output, close_fds=True, start_new_session=True)
    except Exception:  # noqa: BLE001 - the research loop must never be affected
        return None
    finally:
        if log is not None:
            log.close()


def launch_after_session(paths: Paths) -> None:
    launch(paths, trigger="session")
