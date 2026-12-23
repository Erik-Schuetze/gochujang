"""Owned llama-server lifecycle.

Only a server this harness started is ever stopped.  Identity is checked with
/proc start ticks + cmdline before any signal is sent.  A foreign server on the
port or significant pre-existing VRAM use makes startup fail closed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import util
from .paths import Paths


class ServerError(RuntimeError):
    pass


def _expand(value: str) -> str:
    return str(Path(value).expanduser()) if value.startswith("~") else value


def configured_path(cfg: dict[str, Any], key: str) -> Path | None:
    """Resolve an optional path setting; blank means "not configured".

    ``Path("")`` is ``Path(".")``, which would otherwise look like an existing
    file to ``exists()`` and make ``sha256_file`` fail on a directory.
    """
    raw = str(cfg.get(key, "") or "").strip()
    return Path(_expand(raw)) if raw else None


def _fingerprint(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        return util.file_fingerprint(path)
    except OSError:
        return None


def _size(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


_SHARD_NAME = re.compile(
    r"^(?P<base>.+)-(?P<index>\d{5})-of-(?P<total>\d{5})\.gguf$")


def _expected_sizes(value: Any) -> list[int]:
    """Configured model sizes: one int, or one entry per shard."""
    values = value if isinstance(value, (list, tuple)) else [value]
    sizes: list[int] = []
    for item in values:
        try:
            size = int(item)
        except (TypeError, ValueError):
            continue
        if size > 0:
            sizes.append(size)
    return sizes


def shard_paths(primary: Path, count: int) -> list[Path]:
    """Expand the first shard's name into every configured shard path."""
    match = _SHARD_NAME.match(primary.name)
    if match is None:
        if count > 1:
            raise ServerError(
                f"model_size_bytes lists {count} shards but {primary.name} "
                "does not follow the -00001-of-0000N naming pattern")
        return [primary]
    total = int(match.group("total"))
    if total != count:
        raise ServerError(
            f"model_size_bytes lists {count} shards but {primary.name} "
            f"declares {total}")
    base = match.group("base")
    return [primary.with_name(f"{base}-{i:05d}-of-{total:05d}.gguf")
            for i in range(1, count + 1)]


def model_files(cfg: dict[str, Any]) -> list[tuple[Path, int]]:
    """Every configured model shard and its expected size (0 = unchecked)."""
    primary = configured_path(cfg, "model")
    if primary is None:
        raise ServerError("no model configured")
    sizes = _expected_sizes(cfg.get("model_size_bytes", 0))
    if not sizes:
        return [(primary, 0)]
    paths = shard_paths(primary, len(sizes))
    return [(path, sizes[i]) for i, path in enumerate(paths)]


def _require_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise ServerError(f"{label} not found: {path}")


def _require_size(path: Path, expected: int, label: str) -> None:
    try:
        actual = path.stat().st_size
    except OSError as exc:
        raise ServerError(f"{label} unreadable: {path}: {exc}") from exc
    if actual != expected:
        raise ServerError(
            f"{label} is {actual} bytes, expected {expected}: {path} "
            "(incomplete download?)")


def _http_json(host: str, port: int, path: str, timeout: float = 5.0) -> dict[str, Any]:
    url = f"http://{host}:{port}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _http_status(host: str, port: int, path: str, timeout: float = 5.0) -> int:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError):
        return 0


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) != 0


def proc_start_ticks(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
    except OSError:
        return []


def _vram_mib(node: str) -> float:
    import glob

    best = 0
    for path in glob.glob(f"/sys/class/drm/card*/device/{node}"):
        try:
            best = max(best, int(Path(path).read_text().strip()))
        except (OSError, ValueError):
            pass
    return best / 1048576.0


def vram_used_mib() -> float:
    return _vram_mib("mem_info_vram_used")


def vram_total_mib() -> float:
    return _vram_mib("mem_info_vram_total")


class ServerManager:
    def __init__(self, paths: Paths, cfg: dict[str, Any]):
        self.paths = paths
        self.cfg = cfg
        self.host = str(cfg.get("host", "127.0.0.1"))
        self.port = int(cfg.get("port", 8083))
        self.meta_path = paths.server_dir / "server.json"
        self.log_path = paths.logs / "llama-server.log"

    # ------------------------------------------------------------- metadata
    def meta(self) -> dict[str, Any] | None:
        if not self.meta_path.exists():
            return None
        try:
            return json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            return None

    def _save_meta(self, meta: dict[str, Any]) -> None:
        util.atomic_write(self.meta_path, util.dumps(meta))

    def is_owned_running(self) -> bool:
        meta = self.meta()
        if not meta or not meta.get("owned"):
            return False
        pid = int(meta.get("pid", 0))
        if pid <= 0 or not Path(f"/proc/{pid}").exists():
            return False
        ticks = proc_start_ticks(pid)
        if ticks is None or ticks != meta.get("start_ticks"):
            return False
        cmd = proc_cmdline(pid)
        return any("llama-server" in part for part in cmd) and str(self.port) in cmd

    def healthy(self) -> bool:
        return _http_status(self.host, self.port, "/health", timeout=2) == 200

    @property
    def alias(self) -> str:
        return str(self.cfg.get("alias", "qwen4-35b-a3b"))

    # ---------------------------------------------------------------- argv
    def build_argv(self) -> list[str]:
        cfg = self.cfg
        binary = _expand(str(cfg.get("binary", "llama-server")))
        model = _expand(str(cfg.get("model", "")))
        argv = [binary, "-m", model]
        mmproj = configured_path(cfg, "mmproj")
        if mmproj is not None:
            if not mmproj.is_file():
                raise ServerError(f"mmproj not found: {mmproj}")
            argv += ["--mmproj", str(mmproj)]
        elif cfg.get("disable_mmproj_auto", True):
            # llama.cpp may auto-discover a sibling projector; Gochu is text-only.
            argv.append("--no-mmproj")
        argv += ["--alias", self.alias,
                 "--host", self.host, "--port", str(self.port),
                 "--jinja", "--parallel", "1",
                 "-ngl", str(int(cfg.get("gpu_layers", 99))),
                 "-fa", "on",
                 "-c", str(int(cfg.get("context", 32768))),
                 "--cache-type-k", str(cfg.get("cache_type", "f16")),
                 "--cache-type-v", str(cfg.get("cache_type", "f16"))]
        load_mode = str(cfg.get("load_mode", "") or "").strip()
        lazy_mode = str(cfg.get("lazy_mode", "") or "").strip()
        if lazy_mode and load_mode != "mmap":
            raise ServerError("lazy loading requires load_mode = mmap")
        if load_mode:
            argv += ["--load-mode", load_mode]
        if lazy_mode:
            argv += ["--lazy-mode", lazy_mode]
        n_cpu_moe = int(cfg.get("n_cpu_moe", 0) or 0)
        if n_cpu_moe > 0:
            argv += ["--n-cpu-moe", str(n_cpu_moe)]
        argv += ["--chat-template-kwargs", json.dumps({"enable_thinking": True},
                                                      separators=(",", ":")),
                 "-b", str(int(cfg.get("batch", 512))),
                 "-ub", str(int(cfg.get("ubatch", 256)))]
        template = configured_path(cfg, "template")
        if template is not None:
            if not template.is_file():
                raise ServerError(f"chat template not found: {template}")
            argv += ["--chat-template-file", str(template)]
        effort = str(cfg.get("reasoning_effort", "") or "").strip()
        if effort:
            argv += ["--reasoning-effort", effort]
        if cfg.get("speculative", True):
            draft = configured_path(cfg, "draft_model")
            if draft is not None:
                if not draft.is_file():
                    raise ServerError(f"draft model not found: {draft}")
                argv += ["--spec-draft-model", str(draft)]
            argv += ["--spec-type", "draft-mtp",
                     "--spec-draft-n-max", str(int(cfg.get("spec_draft_n_max", 3))),
                     "--spec-draft-type-k", "f16", "--spec-draft-type-v", "f16"]
        argv += ["--metrics", "--log-file", str(self.log_path)]
        return argv

    def provenance(self) -> dict[str, Any]:
        binary = configured_path(self.cfg, "binary")
        model = configured_path(self.cfg, "model")
        template = configured_path(self.cfg, "template")
        draft = configured_path(self.cfg, "draft_model")
        mmproj = configured_path(self.cfg, "mmproj")
        template_sha = None
        if template is not None and template.is_file():
            try:
                template_sha = util.sha256_file(template)
            except OSError:
                template_sha = None
        try:
            shards = [_fingerprint(path) for path, _ in model_files(self.cfg)]
        except ServerError:
            shards = []
        return {
            "binary": str(binary) if binary else None,
            "binary_size": _size(binary),
            "model": _fingerprint(model),
            "model_shards": shards,
            "template": _fingerprint(template),
            "template_sha256": template_sha,
            "draft_model": _fingerprint(draft),
            "mmproj": _fingerprint(mmproj),
            "alias": self.alias,
            "context": self.cfg.get("context"),
            "kv_cache": self.cfg.get("cache_type"),
            "n_cpu_moe": self.cfg.get("n_cpu_moe"),
            "load_mode": self.cfg.get("load_mode"),
            "lazy_mode": self.cfg.get("lazy_mode"),
            "speculative": self.cfg.get("speculative"),
            "spec_draft_n_max": self.cfg.get("spec_draft_n_max"),
            "reasoning_effort": self.cfg.get("reasoning_effort"),
            "argv_hash": util.sha256_text(util.dumps(self.build_argv())),
        }

    # --------------------------------------------------------------- start
    def start(self, *, wait: bool = True, timeout_s: float | None = None) -> dict[str, Any]:
        if self.is_owned_running() and self.healthy():
            return {"started": False, "reason": "already running", "meta": self.meta()}
        if self.is_owned_running() and not self.healthy():
            self.stop(force=True)
        if not port_free(self.host, self.port):
            raise ServerError(
                f"port {self.port} is busy and is not an owned server; refusing to start")
        cfg = self.cfg
        used = vram_used_mib()
        limit = float(cfg.get("min_free_vram_mib", 4096))
        total = vram_total_mib()
        if total and (total - used) < limit:
            raise ServerError(
                f"only {total - used:.0f} MiB VRAM free (< {limit:.0f} MiB); "
                "another process may own the GPU")
        binary = Path(_expand(str(cfg.get("binary", ""))))
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ServerError(f"llama-server binary not found: {binary}")
        for path, expected in model_files(cfg):
            _require_file(path, "model")
            if expected:
                _require_size(path, expected, "model")
        draft = configured_path(cfg, "draft_model")
        if draft is not None and cfg.get("speculative", True):
            _require_file(draft, "draft model")
            expected = int(cfg.get("draft_model_size_bytes", 0) or 0)
            if expected:
                _require_size(draft, expected, "draft model")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        argv = self.build_argv()
        log_fh = open(self.log_path, "ab", buffering=0)
        try:
            proc = subprocess.Popen(argv, stdout=log_fh, stderr=log_fh,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            log_fh.close()
        ticks = proc_start_ticks(proc.pid)
        meta = {
            "owned": True, "pid": proc.pid, "start_ticks": ticks,
            "started_at": util.now_iso(), "host": self.host, "port": self.port,
            "argv": argv, "provenance": self.provenance(),
        }
        self._save_meta(meta)
        if wait:
            limit_s = float(timeout_s or cfg.get("start_timeout_s", 300))
            deadline = time.monotonic() + limit_s
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    tail = self._log_tail()
                    self._clear_meta()
                    raise ServerError(f"llama-server exited early (code {proc.returncode}):\n{tail}")
                if self.healthy():
                    meta["health"] = _http_json(self.host, self.port, "/health")
                    self._save_meta(meta)
                    return {"started": True, "meta": meta}
                time.sleep(1.0)
            self.stop(force=True)
            raise ServerError(f"llama-server did not become healthy in {limit_s:.0f}s:\n{self._log_tail()}")
        return {"started": True, "meta": meta}

    def _log_tail(self, lines: int = 30) -> str:
        try:
            text = self.log_path.read_text(errors="replace")
            return "\n".join(text.splitlines()[-lines:])
        except OSError:
            return "(no log)"

    # --------------------------------------------------------------- attach
    def attach(self) -> dict[str, Any]:
        if not self.healthy():
            raise ServerError(f"no healthy server at {self.host}:{self.port}")
        props = _http_json(self.host, self.port, "/props")
        models = _http_json(self.host, self.port, "/v1/models")
        meta = {"owned": False, "attached_at": util.now_iso(), "host": self.host,
                "port": self.port, "props": props, "models": models}
        self._save_meta(meta)
        return meta

    def props(self) -> dict[str, Any]:
        return _http_json(self.host, self.port, "/props")

    def models(self) -> dict[str, Any]:
        return _http_json(self.host, self.port, "/v1/models")

    # ---------------------------------------------------------------- stop
    def stop(self, force: bool = False) -> dict[str, Any]:
        meta = self.meta()
        if not meta:
            return {"stopped": False, "reason": "no owned server recorded"}
        if not meta.get("owned"):
            return {"stopped": False, "reason": "attached server is not owned; refusing to stop"}
        pid = int(meta.get("pid", 0))
        if not self.is_owned_running():
            self._clear_meta()
            return {"stopped": False, "reason": "recorded process is gone or identity changed"}
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + (5 if force else 20)
        while time.monotonic() < deadline:
            if not Path(f"/proc/{pid}").exists():
                break
            time.sleep(0.25)
        if Path(f"/proc/{pid}").exists():
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self._clear_meta()
        return {"stopped": True, "pid": pid}

    def _clear_meta(self) -> None:
        try:
            self.meta_path.unlink()
        except OSError:
            pass
