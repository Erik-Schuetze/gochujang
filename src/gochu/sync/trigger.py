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
    # src/gochu/sync/trigger.py -> repository root
    return Path(__file__).resolve().parents[3]


def _configured() -> bool:
    if os.environ.get("GOCHU_PUBLISH_DISABLE_TRIGGER", "").strip() in (
            "1", "true", "yes", "on"):
        return False
    if any(os.environ.get(key, "").strip() for key in
           ("GOCHU_PUBLISH_TOKEN", "GOCHU_INGEST_TOKEN")):
        return True
    env_file = Path(os.environ.get(
        "GOCHU_PUBLISH_ENV_FILE", "~/.config/gochu/publish.env")).expanduser()
    try:
        text = env_file.read_text(encoding="utf-8")
    except OSError:
        return False
    return any(key in text for key in
               ("GOCHU_PUBLISH_TOKEN", "GOCHU_INGEST_TOKEN", "GOCHU_PUBLISH_URL"))


def launch(paths: Paths, trigger: str = "session") -> subprocess.Popen | None:
    """Start the publisher in a detached process.  Never blocks or raises."""
    try:
        if not _configured():
            return None
        launcher = _repo_root() / "bin" / "gochu-publish"
        if launcher.exists():
            command = [str(launcher), "--root", str(paths.root),
                       "--trigger", trigger]
        else:
            command = [sys.executable, "-I", str(Path(__file__).with_name("cli.py")),
                       "--root", str(paths.root), "--trigger", trigger]
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    except Exception:  # noqa: BLE001 - the research loop must never be affected
        return None


def launch_after_session(paths: Paths) -> None:
    launch(paths, trigger="session")
