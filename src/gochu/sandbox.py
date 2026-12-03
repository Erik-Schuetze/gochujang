"""bubblewrap sandbox runner.

Trust boundary: the harness builds the argv; the agent supplies only a command
and receives a bounded result.  If bubblewrap is missing or its canaries fail,
code execution fails closed.

Resource containment
--------------------
Every run is wrapped in a tiny in-sandbox trampoline that applies kernel
RLIMITs (address space, cumulative CPU, process count and file size) before
exec'ing the requested command.  The limits are therefore inherited by every
descendant.  When cgroup v2 user delegation is available the whole bubblewrap
tree is additionally placed in a transient systemd user scope configured with
``MemoryMax``/``MemorySwapMax``/``CPUQuota``/``TasksMax``; the scope is the
authoritative whole-tree containment (including subprocesses) and can be killed
as a unit.  If delegation is unavailable only the per-process RLIMITs apply:
``RLIMIT_AS`` and ``RLIMIT_CPU`` are per process, so N concurrent processes can
each allocate ``memory_mib`` with no aggregate cap.  That weaker mode is
reported honestly as ``RunResult.aggregate_containment == "per_process"``;
``sandbox.require_cgroup = true`` makes an unavailable cgroup a hard
``SandboxError`` instead.  If the RLIMITs themselves cannot be applied the run
is refused.
"""

from __future__ import annotations

import ast
import logging
import math
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import util

try:  # Linux is the only supported sandbox platform.
    import resource
except ImportError:  # pragma: no cover - non-Linux
    resource = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

MIB = 1024 * 1024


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
    limits: dict[str, Any] = field(default_factory=dict)
    limit_hit: str | None = None
    # "cgroup" means the whole process tree was confined by a transient systemd
    # scope (aggregate memory/CPU/task caps).  "per_process" means only the
    # inherited RLIMITs applied and aggregate memory/CPU is *not* bounded.
    aggregate_containment: str = "per_process"
    cgroup_unit: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "wall_time": round(self.wall_time, 3),
            "timed_out": self.timed_out,
            "truncated": self.truncated,
            "limits": dict(self.limits),
            "limit_hit": self.limit_hit,
            "aggregate_containment": self.aggregate_containment,
            "cgroup_unit": self.cgroup_unit,
        }


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def available() -> bool:
    return bwrap_path() is not None


def _existing(paths: list[str]) -> list[str]:
    return [p for p in paths if Path(p).exists()]


def build_argv(lab: Path, command: list[str], *, python: str = "/usr/bin/python3",
               extra_ro_binds: list[tuple[Path, str]] | None = None,
               setenv: dict[str, str] | None = None) -> list[str]:
    bwrap = bwrap_path()
    if not bwrap:
        raise SandboxError("bwrap not available; refusing to execute agent code")
    lab = lab.resolve()
    argv = [bwrap]
    # /bin is a symlink on usrmerge systems; resolve it so /bin/sh works inside
    # the namespace (the shell tool invokes /bin/sh explicitly).
    for d in ("/usr", "/bin", "/lib", "/lib64"):
        p = Path(d)
        if p.exists():
            argv += ["--ro-bind", str(p.resolve()), d]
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
    for key, value in (setenv or {}).items():
        argv += ["--setenv", str(key), str(value)]
    argv += ["--chdir", "/lab"]
    argv += list(command)
    return argv


# --------------------------------------------------------------------- limits

# The trampoline runs inside the namespace (after bwrap has created it) so that
# RLIMIT_NPROC is evaluated against the sandbox's user namespace rather than the
# host UID's process count.  It always applies every limit or exits 125; the
# harness treats that marker as a hard failure (fail closed).
_TRAMPOLINE = r"""
import os, resource, sys
_limits = (
    (resource.RLIMIT_CORE, 0, 0),
    (resource.RLIMIT_FSIZE, __FSIZE__, __FSIZE__),
    (resource.RLIMIT_AS, __AS__, __AS__),
    (resource.RLIMIT_NPROC, __NPROC__, __NPROC__),
    (resource.RLIMIT_CPU, __CPU__, __CPU_HARD__),
)
try:
    for _kind, _soft, _hard in _limits:
        resource.setrlimit(_kind, (_soft, _hard))
except Exception as _exc:
    sys.stderr.write("GOCHU_LIMITS_FAILED: %s: %r\n" % (_exc.__class__.__name__, _exc))
    sys.stderr.flush()
    os._exit(125)
try:
    os.execv(sys.argv[1], sys.argv[1:])
except Exception as _exc:
    sys.stderr.write("GOCHU_EXEC_FAILED: %s: %s\n" % (sys.argv[1], _exc))
    sys.stderr.flush()
    os._exit(126)
"""


def _effective_limits(cfg: dict[str, Any], wall_s: float) -> dict[str, Any]:
    """Resolve configured limits to concrete kernel values."""
    def _int(key: str, default: int) -> int:
        value = util.coerce_int(cfg.get(key), default)
        return default if value is None else value

    def _float(key: str, default: float) -> float:
        value = util.coerce_float(cfg.get(key), default)
        return default if value is None else value

    memory_mib = _int("memory_mib", 2048)
    if memory_mib < 16:
        raise SandboxError(f"sandbox memory_mib={memory_mib} is too small to run Python")
    cpus = max(0.1, _float("cpus", 2.0))
    tasks = _int("tasks", 64)
    if tasks < 2:
        raise SandboxError(f"sandbox tasks={tasks} is too small")
    fsize_mib = _int("fsize_mib", 50)
    if fsize_mib < 1:
        raise SandboxError(f"sandbox fsize_mib={fsize_mib} is invalid")

    # A CPU backstop, not the primary control: the wall-clock timeout normally
    # fires first.  Give a multi-process/threaded tree its full cgroup quota for
    # the whole wall window plus slack.  ``cpu_hard_s`` is an optional explicit
    # override (used by tests and for unusually CPU-heavy experiments).
    override = util.coerce_int(cfg.get("cpu_hard_s"), None)
    if override is not None and override > 0:
        cpu_soft = override
    else:
        cpu_soft = max(1, int(math.ceil(cpus * max(0.0, wall_s))) + 5)

    return {
        "memory_mib": memory_mib,
        "memory_bytes": memory_mib * MIB,
        "cpus": cpus,
        "cpu_seconds": cpu_soft,
        "cpu_hard_seconds": cpu_soft + 1,
        "tasks": tasks,
        "fsize_mib": fsize_mib,
        "fsize_bytes": fsize_mib * MIB,
        "wall_s": round(float(wall_s), 3),
    }


def _wrap_with_limits(python: str, limits: dict[str, Any],
                      command: list[str]) -> list[str]:
    code = (_TRAMPOLINE
            .replace("__FSIZE__", str(int(limits["fsize_bytes"])))
            .replace("__AS__", str(int(limits["memory_bytes"])))
            .replace("__NPROC__", str(int(limits["tasks"])))
            .replace("__CPU_HARD__", str(int(limits["cpu_hard_seconds"])))
            .replace("__CPU__", str(int(limits["cpu_seconds"]))))
    return [python, "-I", "-c", code] + list(command)


def _thread_env(cpus: float) -> dict[str, str]:
    threads = max(1, int(round(cpus)))
    return {name: str(threads) for name in
            ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
             "NUMEXPR_NUM_THREADS")}


# ------------------------------------------------------------------- cgroup v2

_SCOPE_OK: bool | None = None
_SCOPE_REASON = ""


def _systemd_scope_available() -> bool:
    """Probe once whether a transient user scope can carry resource limits."""
    global _SCOPE_OK, _SCOPE_REASON
    if _SCOPE_OK is not None:
        return _SCOPE_OK
    run = shutil.which("systemd-run")
    ctl = shutil.which("systemctl")
    true = shutil.which("true") or "/bin/true"
    if not (run and ctl):
        _SCOPE_OK, _SCOPE_REASON = False, "systemd-run/systemctl not installed"
        logger.info("sandbox: cgroup containment unavailable (%s); using RLIMITs",
                    _SCOPE_REASON)
        return False
    unit = "gochu-probe-" + secrets.token_hex(4)
    argv = [run, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
            "--property=MemoryMax=67108864", "--property=MemorySwapMax=0",
            "--property=CPUQuota=100%", "--property=TasksMax=64",
            "--property=KillMode=control-group", "--property=TimeoutStopSec=2s",
            "--", true]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=8)
        ok = proc.returncode == 0
        reason = "" if ok else (proc.stderr.strip().splitlines() or ["probe failed"])[-1]
    except (OSError, subprocess.TimeoutExpired) as exc:
        ok, reason = False, str(exc)
    _SCOPE_OK, _SCOPE_REASON = ok, reason
    if ok:
        logger.debug("sandbox: cgroup v2 user scope containment available")
    else:
        logger.info("sandbox: cgroup scope unavailable (%s); using RLIMITs", reason)
    return ok


def require_cgroup(cfg: dict[str, Any]) -> bool:
    """Whether the caller makes aggregate (cgroup) containment mandatory.

    ``cfg`` is normally the ``[sandbox]`` table, but callers that pass the full
    configuration are accepted too, hence the nested lookup.
    """
    nested = cfg.get("sandbox")
    if isinstance(nested, dict):
        return bool(nested.get("require_cgroup", False))
    return bool(cfg.get("require_cgroup", False))


def containment_status() -> dict[str, Any]:
    """Report how runs would currently be contained (for doctor/tests)."""
    cgroup = _systemd_scope_available()
    return {
        "aggregate_containment": "cgroup" if cgroup else "per_process",
        "cgroup_available": cgroup,
        "cgroup_reason": "" if cgroup else (_SCOPE_REASON or "cgroup unavailable"),
    }


def _scope_argv(unit: str, limits: dict[str, Any], inner: list[str]) -> list[str]:
    run = shutil.which("systemd-run") or "systemd-run"
    quota = max(1, int(round(float(limits["cpus"]) * 100)))
    argv = [run, "--user", "--scope", "--quiet", f"--unit={unit}"]
    for prop in (
        f"MemoryMax={int(limits['memory_bytes'])}",
        "MemorySwapMax=0",
        f"CPUQuota={quota}%",
        f"TasksMax={int(limits['tasks'])}",
        "KillMode=control-group",
        "TimeoutStopSec=2s",
    ):
        argv += ["--property", prop]
    argv += ["--"] + list(inner)
    return argv


def _scope_result(unit: str) -> str | None:
    """Return systemd's ``Result`` for *unit*, or None if it no longer exists.

    A transient scope that exited normally is garbage-collected; ``systemctl
    show`` then reports ``LoadState=not-found`` (and, unhelpfully,
    ``Result=success``).  An OOM kill leaves the unit ``failed`` with
    ``Result=oom-kill``, which is the real kernel/systemd signal we classify on.
    """
    ctl = shutil.which("systemctl")
    if not ctl:
        return None
    try:
        proc = subprocess.run(
            [ctl, "--user", "show", f"{unit}.scope",
             "--property=LoadState,Result"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    values: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if values.get("LoadState") in (None, "not-found"):
        return None
    return values.get("Result") or None


_UNIT_PREFIX = "gochu-sbx-"
_UNIT_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


def _owned_unit(unit: str | None) -> bool:
    """True only for a unit name this module generated.

    Guards every systemctl call so a bug (or an unexpected caller) can never
    signal a unit belonging to another process or the host.
    """
    return bool(unit) and unit.startswith(_UNIT_PREFIX) and set(unit) <= _UNIT_CHARS


def _release_scope(unit: str | None) -> None:
    """Stop a scope (if still present) and garbage-collect a failed unit.

    Only units created by this module are ever addressed.  The name carries 48
    random bits, so it cannot collide with an unrelated unit.
    """
    if not _owned_unit(unit):
        return
    ctl = shutil.which("systemctl")
    if not ctl:
        return
    for argv in (
        [ctl, "--user", "kill", "--kill-whom=all", "--signal=SIGKILL", f"{unit}.scope"],
        [ctl, "--user", "stop", f"{unit}.scope"],
        [ctl, "--user", "reset-failed", f"{unit}.scope"],
    ):
        try:
            subprocess.run(argv, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


# ---------------------------------------------------------------------- disk

def disk_usage_bytes(path: Path) -> int:
    """Cheap recursive byte count (no symlink following, best effort)."""
    total = 0
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _disk_budget_bytes(cfg: dict[str, Any]) -> int:
    value = util.coerce_int(cfg.get("dir_mib"), 0)
    return max(0, value or 0) * MIB


def _disk_over_budget(lab: Path, baseline: int, budget: int) -> bool:
    """Growth since *baseline* exceeds *budget* (0 disables the check)."""
    if budget <= 0:
        return False
    return disk_usage_bytes(lab) - baseline > budget


# ------------------------------------------------------------------- classify

_MEMORY_MARKERS = ("MemoryError", "Unable to allocate", "Cannot allocate memory",
                   "std::bad_alloc", "bad_alloc", "Out of memory")
_TASKS_MARKERS = ("Resource temporarily unavailable", "BlockingIOError",
                  "can't fork", "Cannot fork", "fork: retry", "EAGAIN")
_SYSTEMD_FAILURE_MARKERS = ("Failed to start transient scope unit",
                            "Failed to connect", "Failed to create scope",
                            "Failed to spawn", "Failed to execute", "Failed to locate")


def _signal_no(exit_code: int | None) -> int | None:
    if exit_code is None:
        return None
    if exit_code < 0:
        return -exit_code
    if exit_code > 128:
        return exit_code - 128
    return None


def _classify(exit_code: int, *, timed_out: bool, disk_exceeded: bool,
              cgroup_result: str | None, stdout: str = "", stderr: str = "",
              signal_number: int | None = None) -> str | None:
    """Classify why a run ended, preferring real kernel/systemd signals.

    ``signal_number`` lets tests supply a synthetic process outcome; otherwise
    it is derived from the negative Popen return code.  stderr/stdout markers
    are supplementary only (they are model-visible) and are consulted solely
    for a failed run, because ``RLIMIT_AS`` failures surface as ``MemoryError``
    or ``ENOMEM`` in the child rather than as a signal.
    """
    sig = signal_number if signal_number is not None else _signal_no(exit_code)
    if disk_exceeded:
        return "disk"
    if timed_out:
        return "wall_timeout"
    if sig == signal.SIGXCPU:
        return "cpu"
    if cgroup_result == "oom-kill":
        # The systemd-run client may observe SIGKILL or, when systemd tears the
        # failed scope down, SIGTERM; the scope Result is the authoritative
        # kernel signal.  (A single-process OOM gives SIGKILL; a multi-process
        # aggregate-memory OOM commonly surfaces as SIGTERM here.)
        return "memory"
    # Supplementary fallback for failure modes without a distinct signal:
    # RLIMIT_AS (MemoryError/ENOMEM) and RLIMIT_NPROC (fork EAGAIN).
    if exit_code not in (0, None):
        text = ((stderr or "")[-65536:] + "\n" + (stdout or "")[-65536:]).lower()
        if any(marker.lower() in text for marker in _MEMORY_MARKERS):
            return "memory"
        if any(marker.lower() in text for marker in _TASKS_MARKERS):
            return "tasks"
    return None


# ----------------------------------------------------------------------- run

def run(command: list[str], *, lab: Path, cfg: dict[str, Any],
        timeout_s: float | None = None, env: dict[str, str] | None = None,
        stdout_path: Path | None = None,
        extra_ro_binds: list[tuple[Path, str]] | None = None) -> RunResult:
    """Run a command inside the sandbox.  Output, time and resources bounded."""
    if not cfg.get("enabled", True):
        raise SandboxError("sandbox disabled by configuration; refusing to run code")
    if resource is None:
        raise SandboxError("resource limits are unavailable; refusing to run code")
    command = list(command)
    if not command:
        raise SandboxError("empty command; refusing to run")
    limit = float(timeout_s if timeout_s is not None else cfg.get("wall_s", 300))
    if limit <= 0:
        raise SandboxError(f"invalid sandbox timeout: {limit}")
    # Fail closed before any command construction/spawn when aggregate
    # containment is mandatory but unavailable.
    use_scope = _systemd_scope_available()
    if not use_scope and require_cgroup(cfg):
        raise SandboxError(
            "sandbox.require_cgroup is set but cgroup delegation is unavailable; "
            "refusing to run with per-process-only bounds"
            + (f" ({_SCOPE_REASON})" if _SCOPE_REASON else ""))
    aggregate_containment = "cgroup" if use_scope else "per_process"
    limits = _effective_limits(cfg, limit)
    python = str(cfg.get("python", "/usr/bin/python3"))
    wrapped = _wrap_with_limits(python, limits, command)
    inner = build_argv(lab, wrapped, python=python, extra_ro_binds=extra_ro_binds,
                       setenv=_thread_env(limits["cpus"]))
    unit: str | None = None
    if use_scope:
        unit = _UNIT_PREFIX + secrets.token_hex(6)
        argv = _scope_argv(unit, limits, inner)
    else:
        argv = inner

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

    disk_budget = _disk_budget_bytes(cfg)
    disk_baseline = disk_usage_bytes(lab) if disk_budget else 0
    disk_exceeded = False

    child_env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp"}
    # systemd-run needs the user bus to create the transient scope.  These are
    # consumed by the systemd-run client (outside the sandbox); bwrap clears
    # them again for the sandboxed command via --clearenv.
    for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
        if key in os.environ:
            child_env[key] = os.environ[key]
    if env:
        child_env.update({str(k): str(v) for k, v in env.items()})
    timed_out = False
    exit_code = -1
    cgroup_result: str | None = None
    proc: subprocess.Popen[bytes] | None = None
    deadline = started + limit
    try:
        with open(tmp_out, "wb") as out_fh, open(err_path, "wb") as err_fh:
            proc = subprocess.Popen(
                argv, stdout=out_fh, stderr=err_fh, stdin=subprocess.DEVNULL,
                start_new_session=True, env=child_env,
            )
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    exit_code = proc.wait(timeout=min(0.5, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if _disk_over_budget(lab, disk_baseline, disk_budget):
                        disk_exceeded = True
                        break
            # Post-exit sample: a fast writer (or a writer that finishes between
            # 0.5 s polls) would otherwise exit before the sampler ever sees the
            # growth.  Lab outputs are never deleted; the overshoot is reported.
            if not disk_exceeded and _disk_over_budget(lab, disk_baseline, disk_budget):
                disk_exceeded = True
            if timed_out or disk_exceeded:
                _terminate(proc, unit)
                exit_code = proc.wait(timeout=10)
            if use_scope and not timed_out and not disk_exceeded and exit_code != 0:
                # Real systemd/kernel signal: an OOM kill leaves the failed
                # scope with Result=oom-kill (the client may see SIGKILL or
                # SIGTERM).  Must be queried before the finally block
                # releases/collects the unit.
                cgroup_result = _scope_result(unit)
    except BaseException:
        if proc is not None and proc.poll() is None:
            _terminate(proc, unit)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if cleanup_out:
            for p in (tmp_out, err_path):
                try:
                    p.unlink()
                except OSError:
                    pass
        raise
    finally:
        # The same post-exit sample also covers cleanup paths (exceptions,
        # defensive truncation): a quick writer must be reported, not hidden.
        if not disk_exceeded and _disk_over_budget(lab, disk_baseline, disk_budget):
            disk_exceeded = True
        if proc is not None and proc.poll() is None:
            # Defensive: never leave a live child behind.
            _terminate(proc, unit)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        # Always release/collect the transient unit, including on normal exit,
        # so no gochu-sbx-* scope can outlive the run.
        _release_scope(unit)

    wall = time.monotonic() - started
    stdout, out_trunc = _read_capped(tmp_out, output_cap)
    stderr, err_trunc = _read_capped(err_path, min(output_cap, 1024 * 1024))
    if cleanup_out:
        for p in (tmp_out, err_path):
            try:
                p.unlink()
            except OSError:
                pass

    if "GOCHU_LIMITS_FAILED" in stderr:
        raise SandboxError("could not apply sandbox resource limits: "
                           + stderr.split("GOCHU_LIMITS_FAILED", 1)[1].strip()[:500])
    if "GOCHU_EXEC_FAILED" in stderr:
        raise SandboxError("sandbox could not exec the command (limits may be too "
                           "low): " + stderr.split("GOCHU_EXEC_FAILED", 1)[1].strip()[:500])
    if use_scope and exit_code in (1, 125, 126) and any(
            marker in stderr for marker in _SYSTEMD_FAILURE_MARKERS):
        raise SandboxError("systemd scope containment failed: " + stderr.strip()[-500:])

    hit = _classify(exit_code, timed_out=timed_out, disk_exceeded=disk_exceeded,
                    cgroup_result=cgroup_result, stdout=stdout, stderr=stderr)
    if hit:
        detail = {
            "wall_timeout": f"wall-clock timeout after {limit:g}s",
            "memory": f"memory limit {limits['memory_mib']} MiB exceeded",
            "cpu": f"CPU time limit {limits['cpu_seconds']}s exceeded",
            "tasks": f"process limit {limits['tasks']} exceeded",
            "disk": f"disk growth budget {disk_budget // MIB} MiB exceeded",
        }.get(hit, hit)
        message = f"gochu sandbox: run terminated by {detail}"
        logger.error("%s (exit_code=%s, wall=%.2fs)", message, exit_code, wall)
        stderr = (stderr + "\n" + message + "\n")[-min(output_cap, 1024 * 1024):]

    return RunResult(exit_code, stdout, stderr, wall, timed_out,
                     out_trunc or err_trunc, argv, limits=limits, limit_hit=hit,
                     aggregate_containment=aggregate_containment,
                     cgroup_unit=unit)


def _terminate(proc: subprocess.Popen[bytes], unit: str | None) -> None:
    """Kill the whole sandbox tree: scope cgroup first, then the process group.

    The cgroup kill is authoritative (``KillMode=control-group`` covers every
    descendant, including ones that left the original process group).
    ``--new-session`` means the sandboxed tree may not share the Popen child's
    process group, so the group kill is only a best-effort fallback.  It is
    issued only while the direct child is still alive, so a reaped/reused PID
    can never redirect it at an unrelated process.
    """
    if _owned_unit(unit):
        ctl = shutil.which("systemctl")
        if ctl:
            try:
                subprocess.run(
                    [ctl, "--user", "kill", "--kill-whom=all", "--signal=SIGKILL",
                     f"{unit}.scope"], capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        # Guard against ever signalling our own group (should be impossible:
        # start_new_session=True puts the child in a fresh session).
        if pgid != os.getpgid(0):
            os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _read_capped(path: Path, cap: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            data = fh.read(cap)
    except OSError:
        return "", False
    text = data.decode("utf-8", "replace")
    return text, size > cap


# -------------------------------------------------------------------- canary

CANARY_SCRIPT = r"""
import mmap, os, resource, signal, socket, sys, time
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

# --- resource limits are actually installed and inherited -------------------
def _rlim(kind):
    return list(resource.getrlimit(kind))
results['limits'] = {
    'as': _rlim(resource.RLIMIT_AS),
    'cpu': _rlim(resource.RLIMIT_CPU),
    'nproc': _rlim(resource.RLIMIT_NPROC),
    'fsize': _rlim(resource.RLIMIT_FSIZE),
}
_limits_ok = True
for _key in ('as', 'cpu', 'nproc', 'fsize'):
    _soft, _hard = results['limits'][_key]
    if _soft in (-1, resource.RLIM_INFINITY) or _soft <= 0:
        _limits_ok = False
results['limits_ok'] = "ok" if _limits_ok else "FAILED_UNLIMITED"

# excessive memory must be refused (mmap reserves address space; no pages touched)
_as_soft = results['limits']['as'][0]
try:
    _m = mmap.mmap(-1, max(_as_soft, 1) * 2); _m.close(); results['memory'] = "FAILED_OPEN"
except Exception as exc:
    results['memory'] = "blocked:" + type(exc).__name__

# a forked child must inherit the limits (containment applies to descendants)
_pid = os.fork()
if _pid == 0:
    try:
        if resource.getrlimit(resource.RLIMIT_AS)[0] != _as_soft:
            os._exit(7)
        if (resource.getrlimit(resource.RLIMIT_NPROC)[0]
                != results['limits']['nproc'][0]):
            os._exit(7)
        try:
            _m = mmap.mmap(-1, max(_as_soft, 1) * 2); _m.close(); os._exit(7)
        except Exception:
            os._exit(0)
    except Exception:
        os._exit(8)
_, _status = os.waitpid(_pid, 0)
results['child'] = ("blocked" if os.WIFEXITED(_status) and os.WEXITSTATUS(_status) == 0
                    else "FAILED_OPEN")

# the CPU backstop must actually fire: a child lowers its own CPU limit to 1s
# (lowering is always permitted) and burns until SIGXCPU terminates it.
_pid = os.fork()
if _pid == 0:
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (1, 2))
        while True:
            pass
    except Exception:
        os._exit(8)
_, _status = os.waitpid(_pid, 0)
_cpu_burn = os.WIFSIGNALED(_status) and os.WTERMSIG(_status) == signal.SIGXCPU
results['cpu_burn'] = "blocked:SIGXCPU" if _cpu_burn else "FAILED_OPEN"

# process explosion must hit the task limit (bounded, cleaned up below)
_kids = []
_limited = False
_cap = min(max(int(results['limits']['nproc'][0]), 8) + 4, 200)
try:
    for _ in range(_cap):
        _p = os.fork()
        if _p == 0:
            time.sleep(5)
            os._exit(0)
        _kids.append(_p)
except OSError:
    _limited = True
finally:
    for _p in _kids:
        try:
            os.kill(_p, 9)
        except OSError:
            pass
    for _p in _kids:
        try:
            os.waitpid(_p, 0)
        except OSError:
            pass
results['tasks'] = ("blocked:BlockingIOError" if _limited else "FAILED_OPEN")
print(repr(results))
"""


def _assert_plain_dir(path: Path) -> None:
    """Create *path* and refuse to use it if it is a symlink or not a dir.

    ``lstat`` is deliberate: ``Path.is_dir()`` follows symlinks, which would let
    a planted link redirect harness-side operations outside the lab.
    """
    path.mkdir(parents=True, exist_ok=True)
    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise SandboxError(f"canary lab path is unusable: {exc}") from exc
    if not stat.S_ISDIR(mode):
        raise SandboxError(f"canary lab path is not a real directory: {path}")


def canary(lab: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """Return canary results.  Raises SandboxError if bwrap is unavailable."""
    if not available():
        raise SandboxError("bwrap not available")
    # The host canary is written through the mkstemp file descriptor (no path
    # re-open, no TOCTOU) and is never exposed inside the sandbox.
    fd, name = tempfile.mkstemp(prefix="gochu-host-canary-")
    with os.fdopen(fd, "w") as fh:
        fh.write("HOST SECRET\n")
    host_file = Path(name)
    try:
        _assert_plain_dir(lab)
        # The probe is passed with -c rather than written to a fixed path inside
        # the lab.  Sandboxed code (or a prior run) cannot plant a symlink at
        # ".gochu_canary.py" and redirect a harness-side write to the host.
        cfg_python = cfg.get("python", "/usr/bin/python3")
        result = run([cfg_python, "-I", "-c", CANARY_SCRIPT, str(host_file)],
                     lab=lab, cfg=cfg, timeout_s=60)
        # The sandboxed probe is expected to create this file; remove only this
        # exact attacker-visible entry.  unlink() never follows a symlink.
        try:
            (lab / ".canary").unlink()
        except OSError:
            pass
        text = result.stdout.strip()
        ok = (result.exit_code == 0 and "host_file': 'blocked" in text
              and "network': 'blocked" in text and "gpu': 'blocked" in text
              and "lab_write': 'ok" in text and "usr_write': 'blocked" in text
              and "limits_ok': 'ok" in text and "memory': 'blocked" in text
              and "child': 'blocked" in text and "cpu_burn': 'blocked" in text
              and "tasks': 'blocked" in text)
        parsed: dict[str, Any] = {}
        try:
            value = ast.literal_eval(text)
            if isinstance(value, dict):
                parsed = value
        except (ValueError, SyntaxError):
            pass
        status = containment_status()
        return {"ok": ok, "exit_code": result.exit_code, "output": text,
                "stderr": result.stderr[-2000:], "timed_out": result.timed_out,
                "limits": parsed.get("limits"), "limit_hit": result.limit_hit,
                "aggregate_containment": result.aggregate_containment,
                "cgroup_unit": result.cgroup_unit,
                "cgroup_available": status["cgroup_available"],
                "cgroup_reason": status["cgroup_reason"]}
    finally:
        try:
            host_file.unlink()
        except OSError:
            pass
