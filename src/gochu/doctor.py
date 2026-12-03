"""`gochu doctor`: environment and integrity checks, honest and machine-readable."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from . import net, sandbox, util
from .server import ServerManager, port_free, vram_used_mib


def _check(name: str, ok: bool, detail: Any, required: bool = True) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "required": required, "detail": detail}


def run_doctor(paths, cfg, *, include_network: bool = True,
               include_sandbox: bool = True) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    checks.append(_check("root", paths.root.is_dir(), str(paths.root)))
    cfg_ok = (paths.config / "gochu.toml").exists()
    checks.append(_check("config", cfg_ok, str(paths.config / "gochu.toml"), required=False))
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
    model = Path(str(server_cfg.get("model", ""))).expanduser()
    checks.append(_check("model", model.exists(),
                         {"path": str(model), "size": model.stat().st_size if model.exists() else None}))
    binary = Path(str(server_cfg.get("binary", ""))).expanduser()
    bin_ok = binary.exists() and os.access(binary, os.X_OK)
    detail: Any = {"path": str(binary)}
    if bin_ok:
        try:
            out = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                                 timeout=10)
            detail["version"] = (out.stdout or out.stderr).strip().splitlines()[0:2]
        except (OSError, subprocess.TimeoutExpired) as exc:
            detail["version_error"] = str(exc)
    checks.append(_check("llama_server", bin_ok, detail))
    template = Path(str(server_cfg.get("template", ""))).expanduser()
    checks.append(_check("template", template.exists(), str(template), required=False))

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
        import glob
        total = max((int(Path(p).read_text().strip()) for p in
                     glob.glob("/sys/class/drm/card*/device/mem_info_vram_total")),
                    default=0) / 1048576.0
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
        url = str(web.get("searxng", "")).rstrip("/") + "/search?" + \
            urllib.parse.urlencode({"q": "test", "format": "json"})
        try:
            # Use the same hardened network core as the web world rather than
            # urllib.  A diagnostic must not be a second, laxer web path.
            policy = net.HttpPolicy.from_config(
                web, connect_timeout=8.0, read_timeout=8.0)
            result = net.fetch(url, policy)
            ok = result.http_status == 200
            checks.append(_check("web_search", ok,
                                 {"searxng": web.get("searxng"),
                                  "http_status": result.http_status},
                                 required=False))
        except Exception as exc:
            checks.append(_check("web_search", False,
                                 f"{type(exc).__name__}: {exc}", required=False))
    else:
        checks.append(_check("web_search", None, "not exercised", required=False))

    ok = all(c["ok"] for c in checks if c["required"])
    return {"ok": ok, "checked_at": util.now_iso(), "root": str(paths.root),
            "checks": checks}
