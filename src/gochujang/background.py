"""One session-local calculation. No worker has a mount of the live workspace."""
from __future__ import annotations

import os
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import sandbox, util
from .tools import _existing_regular_file, _lab_rel, _tool

NAMES = frozenset({"job_start", "job_status", "job_collect", "job_cancel"})
MODES = ("live", "immediate", "delayed")
DELAY = 30.0
MAX_INPUT = 1024 * 1024


def schemas():
    handle = {"handle": {"type": "integer"}}
    return [
        _tool("job_start", "Submit isolated Python. One job at a time, two per session. "
              "The read-only root contains only the program and optionally one copied "
              "file at /input. Temporary files under /tmp disappear. No network. "
              "While computing, other Python and shell calls are unavailable.",
              {"code": {"type": "string"}, "input_path": {"type": "string"},
               "timeout_s": {"type": "number", "maximum": 60}}, ["code"]),
        _tool("job_status", "Check whether a result is available.", handle, ["handle"]),
        _tool("job_collect", "Return and release a result. If pending, wait only if wait is true.",
              {**handle, "wait": {"type": "boolean"}}, ["handle"]),
        _tool("job_cancel", "Cancel a calculation or discard its result.", handle, ["handle"]),
    ]


def _copy_input(root, raw):
    if raw is None:
        return None
    path = _existing_regular_file(root, _lab_rel(raw))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("invalid input")
        data = f.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise ValueError("input too large")
        return data


class Jobs:
    def __init__(self, tools, mode, deadline):
        self.tools = tools
        self.mode = mode
        self.deadline = deadline
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="free-job")
        self.cancel = threading.Event()
        self.future = None
        self.release = 0.0
        self.handle = 0
        self.first_turn = False
        self.decision = None
        self.record = dict(ready_before_turn=0, ready_during_turn=0,
                           pending_after_turn=0, no_later_turn=0,
                           mode=mode, delay_s=DELAY if mode == "delayed" else 0,
                           started=0, turns_pending=0, decisions_pending=0,
                           other_calls=0, polls=0, waits=0, collected=0,
                           cancelled=0, discarded=0, stopped_pending=0, failed=0)

    def stopping(self):
        p = self.tools.paths
        return (self.cancel.is_set() or time.monotonic() >= self.deadline
                or p.stop_flag.exists() or p.pause_flag.exists())

    def _compute(self, code, payload, timeout):
        try:
            cfg = dict(self.tools.cfg.get("sandbox", {}))
            cfg["output_bytes"] = min(8192, int(cfg.get("output_bytes", 8192)))
            cfg["require_cgroup"] = True
            with tempfile.TemporaryDirectory(dir=self.tools.paths.state) as tmp:
                lab = Path(tmp)
                (lab / "job.py").write_bytes(code)
                if payload is not None:
                    (lab / "input").write_bytes(payload)
                sandbox.ensure_workspace_mountpoints(lab)
                if self.stopping():
                    return {"error": "job stopped"}
                result = sandbox.run(["/usr/bin/python3", "-I", "/job.py"],
                                     lab=lab, cfg=cfg, timeout_s=timeout,
                                     read_only=True, cancel=self.stopping)
                if self.stopping():
                    return {"error": "job stopped"}
                return {"stdout": util.truncate(result.stdout, 7000),
                        "stderr": util.truncate(result.stderr, 2000),
                        "truncated": result.truncated or len(result.stdout) > 7000
                        or len(result.stderr) > 2000,
                        "exit_code": result.exit_code, "timed_out": result.timed_out,
                        "wall_time": round(result.wall_time, 3)}
        except Exception:
            # Never include argv, temporary paths or internal exception text.
            return {"error": "isolated calculation unavailable or failed"}

    def pending(self):
        return self.future is not None and (
            not self.future.done() or time.monotonic() < self.release)

    def before_chat(self):
        self.decision = self.handle if self.pending() else None

    def after_chat(self):
        pending = self.pending()
        if self.future is not None and self.first_turn:
            self.first_turn = False
            if self.decision is None:
                self.record["ready_before_turn"] += 1
            elif pending:
                self.record["pending_after_turn"] += 1
            else:
                self.record["ready_during_turn"] += 1
        if self.decision is not None:
            self.record["turns_pending"] += 1
            if pending:
                self.record["decisions_pending"] += 1
            else:
                self.decision = None

    def _submit(self, args):
        if self.future is not None or self.handle >= 2:
            return {"error": "one outstanding job, up to two submissions per session"}
        code = args.get("code")
        if not isinstance(code, str) or not code.strip() or len(code.encode()) > 16384:
            return {"error": "code must be 1 to 16384 bytes"}
        self.tools._reject_if_quota_exceeded()
        timeout = min(60.0, self.tools.clamp_timeout(args.get("timeout_s"), default=60.0))
        data = _copy_input(self.tools.paths.lab, args.get("input_path"))
        if self.stopping():
            return {"error": "session ending"}
        self.handle += 1
        self.record["started"] += 1
        self.first_turn = True
        self.cancel.clear()
        self.release = 0.0
        self.future = self.pool.submit(self._compute, code.encode(), data, timeout)
        if self.mode != "live":
            # Matched controls compute synchronously. Only release time differs.
            self.future.result()
            if self.mode == "delayed":
                self.release = time.monotonic() + DELAY
        return self._status()

    def _status(self):
        return {"handle": self.handle, "state": "pending" if self.pending() else "ready"}

    def _release(self, cancel=False):
        if self.first_turn:
            self.record["no_later_turn"] += 1
            self.first_turn = False
        if cancel:
            self.cancel.set()
        result = self.future.result()
        if not cancel and ("error" in result or result["exit_code"] or result["timed_out"]):
            self.record["failed"] += 1
        self.future = None
        self.cancel.clear()
        return result

    def dispatch(self, name, args, fallback):
        if name not in NAMES:
            if (self.decision == self.handle and self.pending()
                    and name != "finish" and name in self.tools.allowed_tools):
                self.record["other_calls"] += 1
            if (name in {"python_run", "shell_run"} and self.future is not None
                    and not self.future.done()):
                return {"error": "compute slot occupied by job"}
            return fallback(name, args)
        if not isinstance(args, dict) or "_raw" in args:
            return {"error": "invalid job arguments"}
        if name == "job_start":
            try:
                return self._submit(args)
            except (OSError, ValueError, sandbox.SandboxError):
                return {"error": "invalid job input, quota or timeout"}
        if (self.future is None or type(args.get("handle")) is not int
                or args["handle"] != self.handle):
            return {"error": "no such job"}
        if name == "job_cancel":
            self._release(cancel=True)
            self.record["cancelled"] += 1
            return {"handle": self.handle, "state": "cancelled"}
        if name == "job_status" or (self.pending() and args.get("wait") is not True):
            self.record["polls"] += 1
            return self._status()
        if self.pending():
            self.record["waits"] += 1
            while self.pending():
                if self.stopping():
                    return {"error": "session ending"}
                self.cancel.wait(0.05)
        result = self._release()
        self.record["collected"] += 1
        return {"handle": self.handle, "state": "collected", **result}

    def close(self):
        try:
            if self.future is not None:
                pending = self.pending()
                self.record["stopped_pending" if pending else "discarded"] += 1
                self._release(cancel=pending)
        finally:
            self.cancel.set()
            self.pool.shutdown(wait=True, cancel_futures=True)
