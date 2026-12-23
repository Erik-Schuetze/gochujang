"""Private, bounded version index. Only counts, step numbers and session IDs leave it."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from . import util
from .sandbox import DiskAuditError, WORKSPACE_SYSTEM_DIRS
from .tools import _existing_regular_file, _iter_regular_files, _lab_rel

MAX_FILES = 4096
MAX_BYTES = 64 * 1024 * 1024
MAX_ONE = 8 * 1024 * 1024
SCAN_ERRORS = (OSError, ValueError, DiskAuditError, OverflowError)


def key(path: str) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def digest(path: Path, remaining: int) -> tuple[str, int]:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > min(MAX_ONE, remaining):
            raise ValueError("outside observation bounds")
        h = hashlib.sha256()
        size = 0
        while block := f.read(65536):
            size += len(block)
            if size > info.st_size:
                raise ValueError("file changed")
            h.update(block)
        if size != info.st_size:
            raise ValueError("file changed")
        return h.hexdigest(), size


def snapshot(root: Path) -> dict[str, str]:
    result = {}
    remaining = MAX_BYTES
    root = root.resolve()
    for path in _iter_regular_files(root):
        rel = path.relative_to(root)
        if rel.parts[0] in WORKSPACE_SYSTEM_DIRS:
            continue
        if len(result) >= MAX_FILES:
            raise ValueError("too many files")
        checksum, size = digest(path, remaining)
        remaining -= size
        result[key(rel.as_posix())] = checksum
    return result


class Continuity:
    def __init__(self, paths):
        self.root = paths.lab
        self.index = ((paths.lab.parent if paths.workspace else paths.state)
                      / "continuity.json")
        self.before = None
        self.events = {}
        self.listed = set()
        self.indirect = 0
        self.remaining = MAX_BYTES
        try:
            self.before = snapshot(self.root)
        except SCAN_ERRORS:
            pass

    def observe(self, name, args, result, step):
        if self.before is None:
            return
        try:
            if name == "fs_list":
                for entry in result["entries"]:
                    k = key((Path(result["path"]) / entry["name"]).relative_to("/").as_posix())
                    if k in self.before and not entry["dir"]:
                        self.listed.add(k)
                return
            if name not in ("fs_read", "fs_write", "python_run", "shell_run"):
                return
            if name in ("python_run", "shell_run") and not args.get("path"):
                self.indirect += 1
                return
            rel = Path(_lab_rel(args.get("path"))).as_posix()
            k = key(rel)
            if k not in self.before:
                return
            current, size = digest(_existing_regular_file(self.root, rel), self.remaining)
            self.remaining -= size
            events = self.events.setdefault(k, {})
            old = current == self.before[k]
            if name == "fs_read" and old:
                events.setdefault("read", step)
            if name in ("python_run", "shell_run"):
                if old:
                    events.setdefault("run", step)
                elif events.get("written_digest") == current:
                    events.setdefault("rerun", step)
            if name == "fs_write" and not old and "read" in events and "rerun" not in events:
                events.update(revise=step, written_digest=current)
        except SCAN_ERRORS:
            # Drop comparisons rather than inferring a deletion or a read.
            self.before = None

    def finish(self, sid, store):
        if self.before is None:
            return {"complete": False}
        try:
            return self._finish(sid, store)
        except (KeyError, TypeError, AttributeError, *SCAN_ERRORS):
            return {"complete": False}

    def _finish(self, sid, store):
        before, after = self.before, snapshot(self.root)
        old = {}
        if self.index.exists():
            old = json.loads(self.index.read_text())["versions"]
            if not isinstance(old, dict):
                raise ValueError("invalid private index")
        prior = {k: v[1] for k, v in old.items()
                 if k in before and isinstance(v, list) and len(v) == 2
                 and v[0] == before[k] and isinstance(v[1], str)
                 and re.fullmatch(r"S-[0-9a-f]{16}", v[1])}
        changed = {k for k in before.keys() & after.keys() if before[k] != after[k]}
        links = []
        for k, e in self.events.items():
            if "read" not in e and "run" not in e:
                continue
            origin = prior.get(k)
            if origin and not store.get_session(origin):
                origin = None
            links.append({"previous": origin, "changed": k in changed,
                          **{step: e[step] for step in ("read", "run", "revise", "rerun")
                             if step in e}})
        # Initial files and changes made between sessions have no known author.
        versions = {k: [v, sid if k not in before or k in changed else prior.get(k)]
                    for k, v in after.items()}
        util.atomic_write(self.index, util.dumps({"versions": versions}))
        return {"complete": True, "starting": len(before), "listed": len(self.listed),
                "created": len(after.keys() - before.keys()), "changed": len(changed),
                "removed": len(before.keys() - after.keys()), "encountered": len(links),
                "revised": sum("revise" in e for e in links),
                "rerun": sum("rerun" in e for e in links),
                "inline": self.indirect, "links": links[:12]}
