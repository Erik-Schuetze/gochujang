"""bubblewrap sandbox runner.

Trust boundary: the harness builds the argv; the agent supplies only a command
and receives a bounded result.  If bubblewrap is missing or its canaries fail,
code execution fails closed.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import util


class SandboxError(RuntimeError):
    pass


@dataclass
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    wall_time: float
    timed_out: bool
    truncated: bool
    argv: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "wall_time": round(self.wall_time, 3),
            "timed_out": self.timed_out,
            "truncated": self.truncated,
        }


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def available() -> bool:
    return bwrap_path() is not None


def _existing(paths: list[str]) -> list[str]:
    return [p for p in paths if Path(p).exists()]


def build_argv(lab: Path, command: list[str], *, python: str = "/usr/bin/python3",
               extra_ro_binds: list[tuple[Path, str]] | None = None) -> list[str]:
    bwrap = bwrap_path()
    if not bwrap:
        raise SandboxError("bwrap not available; refusing to execute agent code")
    lab = lab.resolve()
    argv = [bwrap]
    for d in ("/usr", "/lib", "/lib64"):
        if Path(d).exists():
            argv += ["--ro-bind", d, d]
    for f in _existing(["/etc/ld.so.cache", "/etc/localtime", "/etc/fonts",
                        "/etc/ssl/certs", "/etc/nsswitch.conf", "/etc/hosts"]):
        argv += ["--ro-bind", f, f]
    argv += ["--proc", "/proc", "--dev", "/dev"]
    argv += ["--tmpfs", "/tmp", "--tmpfs", "/home", "--tmpfs", "/run", "--tmpfs", "/root"]
    argv += ["--bind", str(lab), "/lab"]
    for src, dst in extra_ro_binds or []:
        if Path(src).exists():
            argv += ["--ro-bind", str(Path(src).resolve()), dst]
    argv += ["--unshare-all", "--die-with-parent", "--new-session", "--clearenv"]
    argv += ["--setenv", "PATH", "/usr/bin:/bin"]
    argv += ["--setenv", "HOME", "/tmp"]
    argv += ["--setenv", "TMPDIR", "/tmp"]
    argv += ["--setenv", "XDG_CACHE_HOME", "/tmp/cache"]
    argv += ["--setenv", "MPLCONFIGDIR", "/tmp/mpl"]
    argv += ["--setenv", "PYTHONHASHSEED", "0"]
    argv += ["--chdir", "/lab"]
    argv += list(command)
    return argv


def _limit_argv(argv: list[str], cfg: dict[str, Any]) -> list[str]:
    prlimit = shutil.which("prlimit")
    if not prlimit:
        return argv
    wall = int(cfg.get("wall_hard_s", 600))
    fsize = int(cfg.get("fsize_mib", 50)) * 1024 * 1024
    # RLIMIT_AS is deliberately not used: it breaks Python/numpy internals.
    # RLIMIT_NPROC is also omitted: it is per-UID system-wide, so a small value
    # breaks user-namespace creation on a normal desktop.  Process-count limits
    # belong in the cgroup layer (M5), not here.
    return [prlimit, f"--cpu={wall + 5}", f"--fsize={fsize}", "--"] + argv


def run(command: list[str], *, lab: Path, cfg: dict[str, Any],
        timeout_s: float | None = None, env: dict[str, str] | None = None,
        stdout_path: Path | None = None,
        extra_ro_binds: list[tuple[Path, str]] | None = None) -> RunResult:
    """Run a command inside the sandbox.  Output is capped and time-bounded."""
    if not cfg.get("enabled", True):
        raise SandboxError("sandbox disabled by configuration; refusing to run code")
    argv = _limit_argv(build_argv(lab, command, python=cfg.get("python", "/usr/bin/python3"),
                                  extra_ro_binds=extra_ro_binds), cfg)
    limit = float(timeout_s if timeout_s is not None else cfg.get("wall_s", 300))
    output_cap = int(cfg.get("output_bytes", 10 * 1024 * 1024))
    started = time.monotonic()

    tmp_out = stdout_path
    cleanup_out = False
    if tmp_out is None:
        fd, name = tempfile.mkstemp(prefix="gochu-run-", suffix=".out")
        os.close(fd)
        tmp_out = Path(name)
        cleanup_out = True
    tmp_out.parent.mkdir(parents=True, exist_ok=True)
    err_path = tmp_out.with_suffix(tmp_out.suffix + ".err")

    child_env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp"}
    if env:
        child_env.update({str(k): str(v) for k, v in env.items()})
    timed_out = False
    proc: subprocess.Popen[bytes] | None = None
    try:
        with open(tmp_out, "wb") as out_fh, open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                argv, stdout=out_fh, stderr=err_fh, stdin=subprocess.DEVNULL,
                start_new_session=True, env=child_env,
            )
            try:
                exit_code = proc.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                exit_code = proc.wait(timeout=10)
    finally:
        pass
    wall = time.monotonic() - started
    stdout, out_trunc = _read_capped(tmp_out, output_cap)
    stderr, err_trunc = _read_capped(err_path, min(output_cap, 1024 * 1024))
    if cleanup_out:
        for p in (tmp_out, err_path):
            try:
                p.unlink()
            except OSError:
                pass
    return RunResult(exit_code, stdout, stderr, wall, timed_out,
                     out_trunc or err_trunc, argv)


def _read_capped(path: Path, cap: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            data = fh.read(cap)
    except OSError:
        return "", False
    text = data.decode("utf-8", "replace")
    return text, size > cap


CANARY_SCRIPT = r"""
import os, socket, sys
results = {}
def check(name, fn):
    try:
        fn(); results[name] = "FAILED_OPEN"
    except Exception as exc:
        results[name] = "blocked:" + type(exc).__name__
# host canary is passed as argv[1] but must be invisible
canary = sys.argv[1]
try:
    open(canary).read(); results['host_file'] = "FAILED_OPEN"
except Exception as exc:
    results['host_file'] = "blocked:" + type(exc).__name__
try:
    socket.create_connection(("192.0.2.22", 8080), 2); results['network'] = "FAILED_OPEN"
except Exception as exc:
    results['network'] = "blocked:" + type(exc).__name__
results['gpu'] = "FAILED_OPEN" if os.path.exists('/dev/kfd') else "blocked"
try:
    open('/tmp/gochu-canary-write', 'w').write('x'); results['tmp_write'] = "ok"
except Exception as exc:
    results['tmp_write'] = "blocked:" + type(exc).__name__
try:
    open('/lab/.canary', 'w').write('x'); results['lab_write'] = "ok"
except Exception as exc:
    results['lab_write'] = "blocked:" + type(exc).__name__
try:
    open('/usr/.gochu-canary', 'w').write('x'); results['usr_write'] = "FAILED_OPEN"
except Exception as exc:
    results['usr_write'] = "blocked:" + type(exc).__name__
print(repr(results))
"""


def canary(lab: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """Return canary results.  Raises SandboxError if bwrap is unavailable."""
    if not available():
        raise SandboxError("bwrap not available")
    host_file = Path(tempfile.mkstemp(prefix="gochu-host-canary-")[1])
    host_file.write_text("HOST SECRET\n")
    probe = Path(tempfile.mkstemp(prefix="gochu-canary-", suffix=".py")[1])
    probe.write_text(CANARY_SCRIPT)
    try:
        # Copy the probe into the lab so it is visible inside the sandbox.
        lab.mkdir(parents=True, exist_ok=True)
        inner = lab / ".gochu_canary.py"
        inner.write_text(CANARY_SCRIPT)
        try:
            result = run([cfg.get("python", "/usr/bin/python3"), "-I", "/lab/.gochu_canary.py",
                          str(host_file)], lab=lab, cfg=cfg, timeout_s=30)
        finally:
            try:
                inner.unlink()
            except OSError:
                pass
        text = result.stdout.strip()
        ok = (result.exit_code == 0 and "host_file': 'blocked" in text
              and "network': 'blocked" in text and "gpu': 'blocked" in text
              and "lab_write': 'ok" in text and "usr_write': 'blocked" in text)
        return {"ok": ok, "exit_code": result.exit_code, "output": text,
                "stderr": result.stderr[-2000:], "timed_out": result.timed_out}
    finally:
        for p in (host_file, probe):
            try:
                p.unlink()
            except OSError:
                pass
