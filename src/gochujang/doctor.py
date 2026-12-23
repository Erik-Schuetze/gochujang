"""`gochujang doctor`: environment and integrity checks, honest and machine-readable."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from . import net, sandbox, util
from .server import (ServerError, ServerManager, configured_path, model_files,
                     port_free, vram_total_mib, vram_used_mib)


def _check(name: str, ok: bool, detail: Any, required: bool = True) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "required": required, "detail": detail}


def run_doctor(paths, cfg, *, include_network: bool = True,
               include_sandbox: bool = True) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    checks.append(_check("root", paths.root.is_dir(), str(paths.root)))
    cfg_ok = (paths.config / "gochujang.toml").exists()
    checks.append(_check("config", cfg_ok, str(paths.config / "gochujang.toml"), required=False))
    required_dirs = [paths.lab, paths.state, paths.config, paths.docs]
    missing = [str(p) for p in required_dirs if not p.is_dir()]
    checks.append(_check("directories", not missing, {"missing": missing}))

    # database
    try:
        from .db import Store

        store = Store(paths)
        version = store.migrate()
        integrity = store.integrity()
        checks.append(_check("db", integrity == "ok",
                             {"version": version, "integrity": integrity,
                              "path": str(paths.db)}))
        store.close()
    except Exception as exc:
        checks.append(_check("db", False, f"{type(exc).__name__}: {exc}"))

    # state permissions
    try:
        mode = os.stat(paths.state).st_mode & 0o777
        checks.append(_check("state_perms", mode <= 0o700, oct(mode)))
    except OSError as exc:
        checks.append(_check("state_perms", False, str(exc)))

    # model / server artifacts
    server_cfg = cfg.get("server", {})
    try:
        detail = []
        for path, expected in model_files(server_cfg):
            actual = path.stat().st_size if path.is_file() else None
            ok = actual is not None and (not expected or actual == expected)
            detail.append({"path": str(path), "size": actual,
                           "expected": expected, "ok": ok})
        checks.append(_check("model", bool(detail) and all(d["ok"] for d in detail),
                             detail))
    except (OSError, ServerError) as exc:
        checks.append(_check("model", False, str(exc)))
    binary = Path(str(server_cfg.get("binary", ""))).expanduser()
    bin_ok = binary.is_file() and os.access(binary, os.X_OK)
    detail = {"path": str(binary)}
    if bin_ok:
        try:
            out = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                                 timeout=10)
            detail["version"] = (out.stdout or out.stderr).strip().splitlines()[0:2]
        except (OSError, subprocess.TimeoutExpired) as exc:
            detail["version_error"] = str(exc)
    checks.append(_check("llama_server", bin_ok, detail))
    template = configured_path(server_cfg, "template")
    checks.append(_check("template", True if template is None else template.is_file(),
                         "embedded in GGUF (no override)" if template is None
                         else str(template), required=template is not None))
    mmproj = configured_path(server_cfg, "mmproj")
    checks.append(_check("mmproj", True if mmproj is None else mmproj.is_file(),
                         "not loaded (text-only)" if mmproj is None
                         else str(mmproj), required=mmproj is not None))
    draft = configured_path(server_cfg, "draft_model")
    if draft is None:
        checks.append(_check(
            "draft_model", True,
            "not configured; MTP is only usable if the target GGUF embeds a head",
            required=False))
    else:
        expected = int(server_cfg.get("draft_model_size_bytes", 0) or 0)
        actual = draft.stat().st_size if draft.is_file() else None
        ok = actual is not None and (not expected or actual == expected)
        checks.append(_check("draft_model", ok,
                             {"path": str(draft), "size": actual,
                              "expected": expected}))
    context = int(server_cfg.get("context", 0) or 0)
    if context:
        budget = int(cfg.get("session.context_budget_tokens", 0) or 0)
        completion = int(cfg.get("model.max_tokens", 0) or 0)
        checks.append(_check(
            "context_budget", context >= budget + completion,
            {"context": context, "session_budget": budget,
             "max_tokens": completion, "margin": context - budget - completion},
            required=False))

    # python deps
    deps = {}
    for name in ("numpy", "matplotlib"):
        try:
            mod = __import__(name)
            deps[name] = getattr(mod, "__version__", "?")
        except ImportError:
            deps[name] = None
    checks.append(_check("python_deps", deps.get("numpy") is not None, deps))

    # sandbox
    if include_sandbox:
        try:
            result = sandbox.canary(paths.lab, cfg.get("sandbox", {}))
            checks.append(_check("sandbox_canary", result.get("ok"), result))
        except Exception as exc:
            checks.append(_check("sandbox_canary", False, f"{type(exc).__name__}: {exc}"))
    else:
        checks.append(_check("sandbox_canary", sandbox.available(),
                             "not exercised", required=False))

    # disk / vram / ports
    usage = shutil.disk_usage(paths.root)
    checks.append(_check("disk", usage.free > 5 * 2**30,
                         {"free_gib": round(usage.free / 2**30, 1)}))
    try:
        total = vram_total_mib()
        used = vram_used_mib()
        checks.append(_check("gpu_vram", total > 0,
                             {"total_mib": round(total, 1), "used_mib": round(used, 1)},
                             required=False))
    except Exception as exc:
        checks.append(_check("gpu_vram", False, str(exc), required=False))
    port = int(server_cfg.get("port", 8083))
    manager = ServerManager(paths, server_cfg)
    checks.append(_check("model_port", True,
                         {"port": port, "free": port_free("127.0.0.1", port),
                          "owned_running": manager.is_owned_running(),
                          "healthy": manager.healthy()},
                         required=False))

    # web (optional)
    if include_network:
        web = cfg.get("web", {})
        try:
            # Use the same hardened network core as the web world rather than
            # urllib.  The SearXNG origin is reserved for search(), so the
            # diagnostic must exercise that path too.
            policy = net.HttpPolicy.from_config(
                web, connect_timeout=8.0, read_timeout=8.0)
            response = net.search("gochujang connectivity check", policy)
            checks.append(_check("web_search", True,
                                 {"searxng": web.get("searxng"),
                                  "results": len(response.results)},
                                 required=False))
        except Exception as exc:
            checks.append(_check("web_search", False,
                                 f"{type(exc).__name__}: {exc}", required=False))
    else:
        checks.append(_check("web_search", None, "not exercised", required=False))

    ok = all(c["ok"] for c in checks if c["required"])
    return {"ok": ok, "checked_at": util.now_iso(), "root": str(paths.root),
            "checks": checks}
