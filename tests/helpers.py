from __future__ import annotations

import shutil
from pathlib import Path

import _bootstrap  # noqa: F401

from gochujang.paths import Paths

REPO = Path(__file__).resolve().parents[1]


def make_paths(tmpdir: str) -> Paths:
    root = Path(tmpdir) / "repo"
    (root / "config" / "prompts").mkdir(parents=True)
    for rel in ("gochujang.toml", "PROHIBITED.md", "mission.md",
                "prompts/system.md", "prompts/free.md"):
        shutil.copy(REPO / "config" / rel, root / "config" / rel)
    paths = Paths(root)
    paths.ensure()
    return paths
