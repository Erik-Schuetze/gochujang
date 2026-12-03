"""Owned llama-server lifecycle.

Only a server this harness started is ever stopped.  Identity is checked with
/proc start ticks + cmdline before any signal is sent.  A foreign server on the
port or significant pre-existing VRAM use makes startup fail closed.
"""

from __future__ import annotations

import json
import os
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


def vram_used_mib() -> float:
    import glob

    best = 0
    for path in glob.glob("/sys/class/drm/card*/device/mem_info_vram_used"):
        try:
            best = max(best, int(Path(path).read_text().strip()))
        except (OSError, ValueError):
            pass
    return best / 1048576.0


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

    # ---------------------------------------------------------------- argv
    def build_argv(self) -> list[str]:
        cfg = self.cfg
        binary = _expand(str(cfg.get("binary", "llama-server")))
        model = _expand(str(cfg.get("model", "")))
        template = _expand(str(cfg.get("template", "")))
        argv = [binary, "-m", model, "--alias", "qwen3.8-27b",
                "--host", self.host, "--port", str(self.port),
                "--jinja", "--parallel", "1",
                "-ngl", str(int(cfg.get("gpu_layers", 99))),
                "-fa", "on",
                "-c", str(int(cfg.get("context", 32768))),
                "--cache-type-k", str(cfg.get("cache_type", "q8_0")),
                "--cache-type-v", str(cfg.get("cache_type", "q8_0")),
                "--chat-template-kwargs", json.dumps({"enable_thinking": True},
                                                     separators=(",", ":")),
                "-b", str(int(cfg.get("batch", 512))),
                "-ub", str(int(cfg.get("ubatch", 256)))]
        if template and Path(template).exists():
            argv += ["--chat-template-file", template]
        effort = str(cfg.get("reasoning_effort", "medium"))
        if effort:
            argv += ["--reasoning-effort", effort]
        if cfg.get("speculative", True):
            argv += ["--spec-type", "draft-mtp", "--spec-draft-n-max", "3",
                     "--spec-draft-type-k", "f16", "--spec-draft-type-v", "f16"]
        argv += ["--metrics", "--log-file", str(self.log_path)]
        return argv

    def provenance(self) -> dict[str, Any]:
        model = Path(_expand(str(self.cfg.get("model", ""))))
        template = Path(_expand(str(self.cfg.get("template", ""))))
        binary = Path(_expand(str(self.cfg.get("binary", ""))))
        return {
            "binary": str(binary),
            "binary_size": binary.stat().st_size if binary.exists() else None,
            "model": util.file_fingerprint(model) if model.exists() else None,
            "template": util.file_fingerprint(template) if template.exists() else None,
            "template_sha256": util.sha256_file(template) if template.exists() else None,
            "context": self.cfg.get("context"),
            "kv_cache": self.cfg.get("cache_type"),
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
        limit = float(cfg.get("min_free_vram_mib", 2048))
        try:
            import glob
            total = max(
                (int(Path(p).read_text().strip()) / 1048576.0
                 for p in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total")),
                default=0.0,
            )
        except (OSError, ValueError):
            total = 0.0
        if total and (total - used) < limit:
            raise ServerError(
                f"only {total - used:.0f} MiB VRAM free (< {limit:.0f} MiB); "
                "another process may own the GPU")
        binary = Path(_expand(str(cfg.get("binary", ""))))
        if not binary.exists():
            raise ServerError(f"llama-server binary not found: {binary}")
        model = Path(_expand(str(cfg.get("model", ""))))
        if not model.exists():
            raise ServerError(f"model not found: {model}")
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
            limit_s = float(timeout_s or cfg.get("start_timeout_s", 180))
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
