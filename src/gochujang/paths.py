"""Repository layout and path policy.

The agent sees its workspace as /; host paths never enter tool results.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def find_root(start: Path | None = None) -> Path:
    env = os.environ.get("GOCHUJANG_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    explicit = start is not None
    here = (start or Path(__file__)).resolve()
    candidates = [here, *here.parents]
    for parent in candidates:
        if (parent / "config" / "gochujang.toml").exists() or (parent / "bin" / "gochujang").exists():
            return parent
    # An explicit --root must win even when the directory has no marker files;
    # otherwise a test root silently falls back to the current repository.
    return here if explicit else Path.cwd().resolve()


@dataclass(frozen=True)
class Paths:
    root: Path
    scaffold: bool = True
    workspace: Path | None = None

    @property
    def bin(self) -> Path: return self.root / "bin"
    @property
    def src(self) -> Path: return self.root / "src"
    @property
    def config(self) -> Path: return self.root / "config"
    @property
    def governance(self) -> Path: return self.root / "governance"
    @property
    def eval_dir(self) -> Path: return self.root / "eval"
    @property
    def tests(self) -> Path: return self.root / "tests"
    @property
    def docs(self) -> Path: return self.root / "docs"
    @property
    def deploy(self) -> Path: return self.root / "deploy"
    @property
    def data(self) -> Path: return self.root / "data"
    @property
    def lab(self) -> Path: return self.workspace or self.root / "lab"
    @property
    def lab_notes(self) -> Path: return self.lab / "notes"
    @property
    def lab_in(self) -> Path: return self.lab / "in"
    @property
    def lab_out(self) -> Path: return self.lab / "out"
    @property
    def lab_theories(self) -> Path: return self.lab / "theories"
    @property
    def lab_experiments(self) -> Path: return self.lab / "experiments"
    @property
    def lab_artifacts(self) -> Path: return self.lab / "artifacts"
    @property
    def lab_skills(self) -> Path: return self.lab / "skills"
    @property
    def lab_portfolio(self) -> Path: return self.lab / "portfolio"
    @property
    def state(self) -> Path: return self.root / "state"
    @property
    def logs(self) -> Path: return self.state / "logs"
    @property
    def db(self) -> Path: return self.state / "gochujang.db"
    @property
    def experiments_state(self) -> Path: return self.state / "experiments"
    @property
    def backups(self) -> Path: return self.state / "backups"
    @property
    def artifact_store(self) -> Path: return self.state / "artifact-store"
    @property
    def artifact_curation(self) -> Path: return self.state / "artifact-curation.json"
    @property
    def locks(self) -> Path: return self.state / "locks"
    @property
    def server_dir(self) -> Path: return self.state / "server"
    @property
    def status_json(self) -> Path: return self.state / "status.json"
    @property
    def status_md(self) -> Path: return self.state / "status.md"
    @property
    def feed_md(self) -> Path: return self.state / "feed.md"
    @property
    def pause_flag(self) -> Path: return self.state / "PAUSE"
    @property
    def stop_flag(self) -> Path: return self.state / "STOP"

    def ensure(self) -> None:
        for d in (
            self.bin, self.src, self.config, self.governance, self.eval_dir, self.tests,
            self.docs, self.deploy, self.data, self.lab, self.state, self.logs,
            self.experiments_state, self.backups, self.artifact_store,
            self.locks, self.server_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        if self.scaffold:
            for d in (self.lab_notes, self.lab_in, self.lab_out, self.lab_theories,
                      self.lab_experiments, self.lab_artifacts, self.lab_skills,
                      self.lab_portfolio):
                d.mkdir(parents=True, exist_ok=True)
        for directory in (self.state, self.artifact_store):
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        from .sandbox import ensure_workspace_mountpoints
        ensure_workspace_mountpoints(self.lab)


def get_paths(root: Path | str | None = None) -> Paths:
    return Paths(find_root(Path(root) if root else None))
