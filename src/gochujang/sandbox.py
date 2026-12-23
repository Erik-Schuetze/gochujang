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
import contextvars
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
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import util

try:  # Linux is the only supported sandbox platform.
    import resource
except ImportError:  # pragma: no cover - non-Linux
    resource = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_WALL_S = 300.0
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def configured_wall_max(cfg: dict[str, Any] | None) -> float:
    """Configured sandbox wall limit, falling back to a safe default."""
    raw = (cfg or {}).get("wall_s", DEFAULT_WALL_S)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_WALL_S
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_WALL_S
    return value


def resolve_timeout(value: Any, *, default: float = 120.0,
                    maximum: float | None = None) -> float:
    """Validate and clamp a model-supplied timeout.

    One implementation is shared by the tool layer, ``ComputeWorld`` and
    ``sandbox.run`` so the policy cannot drift.  Non-numeric, non-finite,
    zero and negative values are rejected; values above the configured
    maximum are clamped (never extended).  A ``ValueError`` with a stable
    message is raised so each caller can translate it to its own error type.
    """
    limit = DEFAULT_WALL_S if maximum is None else maximum
    try:
        limit = float(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_WALL_S
    if not math.isfinite(limit) or limit <= 0:
        limit = DEFAULT_WALL_S
    candidate = default if value is None else value
    try:
        candidate = float(candidate)
    except (TypeError, ValueError):
        raise ValueError("timeout_s must be a positive finite number") from None
    if not math.isfinite(candidate) or candidate <= 0:
        raise ValueError("timeout_s must be a positive finite number")
    return min(candidate, limit)


MIB = 1024 * 1024

# The workspace is mounted at / inside the sandbox.  These top-level names are
# the read-only system mounts and tmpfs mountpoints needed to run Python/shell.
# They are reserved in the workspace so host tools never expose or write them.
WORKSPACE_SYSTEM_DIRS: tuple[str, ...] = (
    "usr", "bin", "lib", "lib64", "etc", "proc", "dev", "tmp", "home",
    "run", "root",
)
_WORKSPACE_SYSTEM_SUBDIRS: tuple[str, ...] = ("etc/fonts", "etc/ssl/certs")
_WORKSPACE_SYSTEM_FILES: tuple[str, ...] = (
    "/etc/ld.so.cache", "/etc/localtime", "/etc/nsswitch.conf", "/etc/hosts",
)


def ensure_workspace_mountpoints(lab: Path) -> None:
    """Create bwrap mountpoint placeholders in the workspace root.

    Binding the workspace at / means bwrap needs mountpoint paths such as
    /usr and /etc/ld.so.cache inside the workspace tree.  Pre-creating them
    here keeps them out of per-run write accounting and prevents bwrap from
    leaving arbitrary empty files in the workspace.  Host file tools treat
    these names as reserved, and sandboxed code sees the real system mounts.
    """
    lab = Path(lab).resolve()
    lab.mkdir(parents=True, exist_ok=True)
    for name in WORKSPACE_SYSTEM_DIRS:
        target = lab / name
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            try:
                os.mkdir(target, 0o755)
            except OSError:
                continue
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise SandboxError(
                    f"workspace system mountpoint is not a real directory: {name}")
    for rel in _WORKSPACE_SYSTEM_SUBDIRS:
        host = Path("/") / rel
        if not host.exists():
            continue
        target = lab / rel
        parent = target.parent
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            continue
        try:
            os.mkdir(target, 0o755)
        except FileExistsError:
            pass
        except OSError:
            continue
    for host_name in _WORKSPACE_SYSTEM_FILES:
        if not Path(host_name).exists():
            continue
        target = lab / host_name.lstrip("/")
        parent = target.parent
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            continue
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            try:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | _NOFOLLOW, 0o644)
            except OSError:
                continue
            os.close(fd)
        else:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise SandboxError(
                    f"workspace system mount file is not regular: {host_name}")


class SandboxError(RuntimeError):
    pass


class DiskAuditError(SandboxError):
    """Raised when a lab usage scan cannot account for everything it sees.

    Disk accounting fails closed: an unreadable directory or an entry that is
    neither a regular file, directory, nor symlink could hide retained bytes,
    so usage is *unknown* rather than zero.  Callers must treat this as a
    containment failure (kill the run, block further writes, report).
    """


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
    # Set when the lab usage scan could not account for every entry (an
    # unreadable directory or a special file).  The run is killed and the
    # condition is reported; callers must fail closed rather than treat the
    # unmeasurable bytes as zero.
    audit_failure: str | None = None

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
            "audit_failure": self.audit_failure,
        }


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def available() -> bool:
    return bwrap_path() is not None


def _existing(paths: list[str]) -> list[str]:
    return [p for p in paths if Path(p).exists()]


def build_argv(lab: Path, command: list[str], *, python: str = "/usr/bin/python3",
               extra_ro_binds: list[tuple[Path, str]] | None = None,
               setenv: dict[str, str] | None = None,
               read_only: bool = False) -> list[str]:
    bwrap = bwrap_path()
    if not bwrap:
        raise SandboxError("bwrap not available; refusing to execute agent code")
    lab = lab.resolve()
    ensure_workspace_mountpoints(lab)
    argv = [bwrap]
    # The workspace is the sandbox root.  Bind it first so the read-only
    # system mounts and tmpfs overlays sit on top of reserved top-level names.
    argv += ["--ro-bind" if read_only else "--bind", str(lab), "/"]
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
    for src, dst in extra_ro_binds or []:
        if Path(src).exists():
            if not dst.startswith("/") or dst == "/":
                raise SandboxError(f"invalid sandbox mount destination: {dst!r}")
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
    argv += ["--chdir", "/"]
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
    sys.stderr.write("GOCHUJANG_LIMITS_FAILED: %s: %r\n" % (_exc.__class__.__name__, _exc))
    sys.stderr.flush()
    os._exit(125)
try:
    os.execv(sys.argv[1], sys.argv[1:])
except Exception as _exc:
    sys.stderr.write("GOCHUJANG_EXEC_FAILED: %s: %s\n" % (sys.argv[1], _exc))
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
    unit = "gochujang-probe-" + secrets.token_hex(4)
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


_UNIT_PREFIX = "gochujang-sbx-"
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

def disk_usage(path: Path, *, entry_limit: int | None = None
               ) -> tuple[int, int]:
    """Recursive ``(retained_bytes, entry_count)`` that fails closed.

    Every retained filesystem entry is counted: regular files, directories and
    symlinks.  Counting only regular files would leave an inode bypass -- a run
    can create tens of thousands of directories or symlinks without writing a
    single file.  Symlinks are counted but never followed: their target lies
    outside the scan root and must not contribute target bytes.

    Byte accounting includes each entry's own ``st_size``, so directory
    metadata (typically one filesystem block per directory) and symlink target
    strings are charged too.  ``st_size`` for a directory is metadata, not
    recursive content; recursive content is charged separately as the walk
    descends into it.

    Any *unreadable* directory or entry that cannot be classified raises
    :class:`DiskAuditError`: silently skipping it would let a model hide
    retained data from the write budget.  Entries that vanish mid-scan
    (``FileNotFoundError``) are normal races and are ignored -- they retained
    nothing.  ``PermissionError`` and every other ``OSError`` are failures.

    The entry count includes zero-byte files, directories and symlinks: a run
    can exhaust inodes (and make accounting scans slow) without growing the
    regular-file byte total at all.

    ``entry_limit`` lets the live poller stop a scan as soon as the entry
    budget is already exceeded.  The returned byte total is then *partial*, but
    the caller is about to terminate the run anyway; continuing to stat tens of
    thousands of newly created entries would only let the writer add more
    before the kill.  Omitting it (the baseline and post-run scans) walks the
    whole tree.
    """
    total = 0
    entries = 0
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            scanned = list(os.scandir(current))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DiskAuditError(
                f"cannot read directory {current!r}: {exc}") from exc
        for entry in scanned:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise DiskAuditError(
                    f"cannot stat {entry.path!r}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                # Never follow; charge only the link's own metadata.
                total += info.st_size
                entries += 1
            elif stat.S_ISDIR(info.st_mode):
                total += info.st_size
                entries += 1
                stack.append(entry.path)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                entries += 1
            else:
                # FIFO/socket/device/etc: unaccountable and not allowed.
                raise DiskAuditError(
                    f"special file {entry.path!r} cannot be accounted for "
                    f"(mode {stat.S_IFMT(info.st_mode):#o})")
            if entry_limit is not None and entries > entry_limit:
                # Already over budget; the poller will kill the writer.
                return total, entries
    return total, entries


def disk_usage_bytes(path: Path) -> int:
    """Backward-compatible byte-only wrapper around :func:`disk_usage`."""
    return disk_usage(path)[0]


# Per-run override for the lab growth budget.  The tool layer sets this around
# every model-triggered run to the session's *remaining* write budget, so a
# sandbox run can never grow the lab by more than the bytes the session may
# still write.  ``None`` means "no override"; ``0`` means "no growth allowed".
_RUN_GROWTH_CAP: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "gochujang_sandbox_run_growth_cap", default=None)
# Per-run override for the number of *new* filesystem entries.  Every entry
# (regular file, directory, symlink) consumes an inode and makes repeated
# accounting scans expensive even when it adds no regular-file bytes, so the
# tool layer passes the session's remaining file budget here alongside the
# byte cap.  Symlinks are never followed.
_RUN_FILE_CAP: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "gochujang_sandbox_run_file_cap", default=None)


@contextmanager
def growth_cap(limit_bytes: int | None,
               limit_files: int | None = None) -> Iterator[None]:
    """Bound lab growth for sandbox runs in this context.

    The cap applies to every :func:`run` call in the context, including calls
    made indirectly (for example the compute world), and takes precedence over
    the static ``dir_mib`` setting when it is smaller.  A zero cap still
    enforces "no growth"; only ``None`` disables the override.

    ``limit_files`` bounds the number of new filesystem entries (regular
    files, directories and symlinks, including zero-byte files and empty
    directories) and otherwise follows the same precedence rules as
    ``limit_bytes``.
    """
    token = _RUN_GROWTH_CAP.set(
        None if limit_bytes is None else max(0, int(limit_bytes)))
    file_token = _RUN_FILE_CAP.set(
        None if limit_files is None else max(0, int(limit_files)))
    try:
        yield
    finally:
        _RUN_GROWTH_CAP.reset(token)
        _RUN_FILE_CAP.reset(file_token)


def _disk_budget_bytes(cfg: dict[str, Any]) -> int | None:
    """Resolve the lab growth budget in bytes (``None`` disables the check)."""
    value = util.coerce_int(cfg.get("dir_mib"), 0)
    static = max(0, value or 0) * MIB
    cap = _RUN_GROWTH_CAP.get()
    if cap is None:
        return static or None
    cap = max(0, int(cap))
    # A dynamic session cap narrows (never widens) the static per-run budget.
    return cap if static == 0 else min(static, cap)


def _file_budget_count(cfg: dict[str, Any]) -> int | None:
    """Resolve the new-entry count budget (``None`` disables the check).

    "Entry" means regular file, directory or symlink; the count exists to
    bound inode use and scan cost, not byte growth.
    """
    value = util.coerce_int(cfg.get("max_files"), 0)
    static = max(0, value or 0)
    cap = _RUN_FILE_CAP.get()
    if cap is None:
        return static or None
    cap = max(0, int(cap))
    return cap if static == 0 else min(static, cap)


def _disk_over_budget(lab: Path, baseline: int, budget: int | None) -> bool:
    """Growth since *baseline* exceeds *budget* (``None`` disables the check)."""
    if budget is None:
        return False
    return disk_usage_bytes(lab) - baseline > budget


def _format_bytes(value: int) -> str:
    if value and value % MIB == 0:
        return f"{value // MIB} MiB"
    return f"{value} bytes"


# Growth is sampled at this interval by default.  The old 0.5 s cadence let a
# fast multi-file writer overshoot the remaining session budget several-fold
# before the post-exit check noticed.  Even at 50 ms a writer that finishes
# inside the first interval is only seen post-exit, so the default is tighter
# (10 ms); it is still detection, not a kernel-enforced aggregate quota.
# Residual bound: overshoot is at most roughly one in-flight write/file-close
# step plus (write rate x interval) -- a single 40 MiB write that lands between
# samples is not preventable without a filesystem quota.  Configurable via
# ``sandbox.disk_poll_s``.
DEFAULT_DISK_POLL_S = 0.01
_MIN_DISK_POLL_S = 0.005
_MAX_DISK_POLL_S = 5.0


def _disk_poll_seconds(cfg: dict[str, Any]) -> float:
    """Resolve the growth-sampling interval, rejecting non-finite values."""
    raw = cfg.get("disk_poll_s", DEFAULT_DISK_POLL_S)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DISK_POLL_S
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_DISK_POLL_S
    return min(max(value, _MIN_DISK_POLL_S), _MAX_DISK_POLL_S)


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
        extra_ro_binds: list[tuple[Path, str]] | None = None,
        read_only: bool = False,
        cancel: Callable[[], bool] | None = None) -> RunResult:
    """Run a command inside the sandbox.  Output, time and resources bounded."""
    if not cfg.get("enabled", True):
        raise SandboxError("sandbox disabled by configuration; refusing to run code")
    if resource is None:
        raise SandboxError("resource limits are unavailable; refusing to run code")
    command = list(command)
    if not command:
        raise SandboxError("empty command; refusing to run")
    wall_max = configured_wall_max(cfg)
    try:
        limit = resolve_timeout(timeout_s, default=wall_max, maximum=wall_max)
    except ValueError as exc:
        raise SandboxError(f"invalid sandbox timeout: {exc}") from None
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
                       setenv=_thread_env(limits["cpus"]), read_only=read_only)
    unit: str | None = None
    if use_scope:
        unit = _UNIT_PREFIX + secrets.token_hex(6)
        argv = _scope_argv(unit, limits, inner)
    else:
        argv = inner

    output_cap = int(cfg.get("output_bytes", 10 * 1024 * 1024))
    started = time.monotonic()

    disk_budget = _disk_budget_bytes(cfg)
    file_budget = _file_budget_count(cfg)
    disk_poll_s = _disk_poll_seconds(cfg)
    disk_exceeded = False
    file_count_exceeded = False
    audit_failure: str | None = None
    # Fail closed before spawning (and before any capture directory is
    # created) if the baseline itself is unmeasurable: an unreadable directory
    # or special file could hide already-retained bytes or files.
    disk_baseline = 0
    file_baseline = 0
    if disk_budget is not None or file_budget is not None:
        disk_baseline, file_baseline = disk_usage(lab)

    def _sample_disk() -> bool:
        """Sample growth, turning an accounting failure into a containment hit.

        Returns ``True`` when the run must be stopped (byte growth, file-count
        growth, or audit failure).  ``disk_exceeded`` is set for all of them so
        existing termination and classification paths apply.
        """
        nonlocal disk_exceeded, file_count_exceeded, audit_failure
        if disk_exceeded:
            return True
        try:
            if disk_budget is not None or file_budget is not None:
                # One scan serves both budgets: walking the lab twice at a
                # 10 ms cadence is measurably expensive for large file counts.
                # Once the entry cap is exceeded the scan stops early: a
                # burst writer adds entries throughout the scan, so finishing
                # an unnecessary full walk only widens the overshoot.
                entry_limit = (None if file_budget is None
                               else file_baseline + file_budget)
                bytes_now, files_now = disk_usage(lab,
                                                  entry_limit=entry_limit)
                if (disk_budget is not None
                        and bytes_now - disk_baseline > disk_budget):
                    disk_exceeded = True
                if (file_budget is not None
                        and files_now - file_baseline > file_budget):
                    file_count_exceeded = True
                    disk_exceeded = True
        except DiskAuditError as exc:
            audit_failure = str(exc)
            disk_exceeded = True
        return disk_exceeded

    # Capture into a harness-private directory that the sandboxed child cannot
    # reach or write.  A caller-supplied ``stdout_path`` is only a mirror
    # destination written after the run; it is never opened for capture, so a
    # child that unlinks it and plants a symlink/FIFO to a host file cannot
    # redirect or block the harness read.
    capture_dir = Path(tempfile.mkdtemp(prefix="gochujang-io-"))
    try:
        os.chmod(capture_dir, 0o700)
    except OSError:
        pass
    try:
        out_fd, out_name = tempfile.mkstemp(prefix="out-", dir=capture_dir)
        try:
            err_fd, err_name = tempfile.mkstemp(prefix="err-", dir=capture_dir)
        except BaseException:
            os.close(out_fd)
            raise
    except BaseException:
        shutil.rmtree(capture_dir, ignore_errors=True)
        raise
    tmp_out = Path(out_name)
    err_path = Path(err_name)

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
        proc = subprocess.Popen(
            argv, stdout=out_fd, stderr=err_fd, stdin=subprocess.DEVNULL,
            start_new_session=True, env=child_env,
        )
        # First post-spawn opportunity: sample before sleeping, so growth that
        # raced the spawn is seen immediately.
        _sample_disk()
        while not disk_exceeded:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel is not None and cancel()):
                # Use the same whole-scope termination and cleanup as timeout.
                timed_out = True
                break
            try:
                exit_code = proc.wait(timeout=min(disk_poll_s, remaining))
                break
            except subprocess.TimeoutExpired:
                _sample_disk()
        # Post-exit sample: a fast writer (or a writer that finishes between
        # polls) would otherwise exit before the sampler ever sees the growth.
        # Lab outputs are never deleted; the overshoot is reported.
        _sample_disk()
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
        raise
    finally:
        # The same post-exit sample also covers cleanup paths (exceptions,
        # defensive truncation): a quick writer must be reported, not hidden.
        _sample_disk()
        if proc is not None and proc.poll() is None:
            # Defensive: never leave a live child behind.
            _terminate(proc, unit)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        # Always release/collect the transient unit, including on normal exit,
        # so no gochujang-sbx-* scope can outlive the run.
        _release_scope(unit)
        for capture_fd in (out_fd, err_fd):
            try:
                os.close(capture_fd)
            except OSError:
                pass

    wall = time.monotonic() - started
    try:
        stdout, out_trunc = _read_capped(tmp_out, output_cap)
        stderr, err_trunc = _read_capped(err_path, min(output_cap, 1024 * 1024))
        # Optional, best-effort mirror for callers that record a destination.
        # It is written only after capture and can never redirect the read.
        if stdout_path is not None:
            _mirror_capture(stdout_path, stdout.encode("utf-8", "replace"))
            _mirror_capture(
                stdout_path.with_suffix(stdout_path.suffix + ".err"),
                stderr.encode("utf-8", "replace"))
    finally:
        for capture_path in (tmp_out, err_path):
            try:
                capture_path.unlink()
            except OSError:
                pass
        shutil.rmtree(capture_dir, ignore_errors=True)

    if "GOCHUJANG_LIMITS_FAILED" in stderr:
        raise SandboxError("could not apply sandbox resource limits: "
                           + stderr.split("GOCHUJANG_LIMITS_FAILED", 1)[1].strip()[:500])
    if "GOCHUJANG_EXEC_FAILED" in stderr:
        raise SandboxError("sandbox could not exec the command (limits may be too "
                           "low): " + stderr.split("GOCHUJANG_EXEC_FAILED", 1)[1].strip()[:500])
    if use_scope and exit_code in (1, 125, 126) and any(
            marker in stderr for marker in _SYSTEMD_FAILURE_MARKERS):
        raise SandboxError("systemd scope containment failed: " + stderr.strip()[-500:])

    hit = _classify(exit_code, timed_out=timed_out, disk_exceeded=disk_exceeded,
                    cgroup_result=cgroup_result, stdout=stdout, stderr=stderr)
    if hit:
        if audit_failure:
            detail = ("disk accounting failed closed (unreadable directory or "
                      f"special file): {audit_failure}")
        elif file_count_exceeded:
            detail = (f"entry-count growth budget {file_budget} entries "
                      "exceeded (files, directories and symlinks)")
        else:
            detail = {
                "wall_timeout": f"wall-clock timeout after {limit:g}s",
                "memory": f"memory limit {limits['memory_mib']} MiB exceeded",
                "cpu": f"CPU time limit {limits['cpu_seconds']}s exceeded",
                "tasks": f"process limit {limits['tasks']} exceeded",
                "disk": (f"disk growth budget {_format_bytes(disk_budget)} "
                         "exceeded"),
            }.get(hit, hit)
        message = f"gochujang sandbox: run terminated by {detail}"
        logger.error("%s (exit_code=%s, wall=%.2fs)", message, exit_code, wall)
        stderr = (stderr + "\n" + message + "\n")[-min(output_cap, 1024 * 1024):]

    return RunResult(exit_code, stdout, stderr, wall, timed_out,
                     out_trunc or err_trunc, argv, limits=limits, limit_hit=hit,
                     aggregate_containment=aggregate_containment,
                     cgroup_unit=unit, audit_failure=audit_failure)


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
    """Read at most ``cap`` bytes from an existing regular file.

    Fails closed on any symlink, FIFO, socket, or device: the descriptor is
    opened with ``O_NOFOLLOW|O_NONBLOCK`` and accepted only when ``fstat``
    says it is a regular file.  Because non-regular inputs are rejected before
    any read and regular-file reads never block, a planted FIFO cannot hang
    the harness.
    """
    try:
        cap = max(0, int(cap))
    except (TypeError, ValueError):
        cap = 0
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except OSError:
        return "", False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "", False
        chunks: list[bytes] = []
        remaining = cap
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        return data.decode("utf-8", "replace"), info.st_size > cap
    except OSError:
        return "", False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _mirror_capture(path: Path, data: bytes) -> None:
    """Best-effort mirror of captured output to a caller-named destination.

    Never follows a symlink and never writes through a FIFO/device.  A path
    whose parent chain contains a symlink is skipped: the capture result is
    already returned in ``RunResult``, so the mirror is only an inspection
    convenience.
    """
    try:
        parent = path.parent
        if os.path.islink(parent) or os.path.realpath(parent) != os.path.abspath(parent):
            return
        parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | _NOFOLLOW | _NONBLOCK, 0o600)
    except OSError:
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:  # pragma: no cover - defensive
                break
            view = view[written:]
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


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
    socket.create_connection(("192.0.2.1", 80), 2); results['network'] = "FAILED_OPEN"
except Exception as exc:
    results['network'] = "blocked:" + type(exc).__name__
results['gpu'] = "FAILED_OPEN" if os.path.exists('/dev/kfd') else "blocked"
try:
    open('/tmp/gochujang-canary-write', 'w').write('x'); results['tmp_write'] = "ok"
except Exception as exc:
    results['tmp_write'] = "blocked:" + type(exc).__name__
try:
    open('/.canary', 'w').write('x'); results['workspace_write'] = "ok"
except Exception as exc:
    results['workspace_write'] = "blocked:" + type(exc).__name__
try:
    open('/usr/.gochujang-canary', 'w').write('x'); results['usr_write'] = "FAILED_OPEN"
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
    fd, name = tempfile.mkstemp(prefix="gochujang-host-canary-")
    with os.fdopen(fd, "w") as fh:
        fh.write("HOST SECRET\n")
    host_file = Path(name)
    try:
        _assert_plain_dir(lab)
        # The probe is passed with -c rather than written to a fixed path inside
        # the lab.  Sandboxed code (or a prior run) cannot plant a symlink at
        # ".gochujang_canary.py" and redirect a harness-side write to the host.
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
              and "workspace_write': 'ok" in text and "usr_write': 'blocked" in text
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
