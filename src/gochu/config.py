"""Configuration loading.

Defaults are code; `config/gochu.toml` overrides them.  The file is agent
read-only.  Values are validated loosely (clamped) rather than trusted.
"""

from __future__ import annotations

import copy
import shlex
import tomllib
from pathlib import Path
from typing import Any

from .paths import Paths


DEFAULTS: dict[str, Any] = {
    "server": {
        "binary": "~/.local/opt/llama.cpp/llama-b11856/llama-server",
        "model": "~/.local/share/miso/models/qwen3.8-27b/Qwen3.8-27B-UD-Q4_K_XL.gguf",
        "template": "~/.config/miso/templates/qwen3.8-27b-claude.jinja",
        "host": "127.0.0.1",
        "port": 8083,
        "context": 32768,
        "gpu_layers": 99,
        "cache_type": "q8_0",
        "batch": 512,
        "ubatch": 256,
        "reasoning_effort": "medium",
        "speculative": True,
        "attach": False,
        "min_free_vram_mib": 2048,
        "start_timeout_s": 180,
    },
    "model": {
        "temperature": 0.6,
        "top_p": 0.95,
        "top_k": 20,
        "max_tokens": 4096,
        "request_timeout_s": 300,
        "stall_timeout_s": 90,
        "preserve_thinking": False,
    },
    "budgets": {
        "session_wall_soft_s": 1200,
        "session_wall_hard_s": 1800,
        "model_calls_soft": 6,
        "model_calls_hard": 10,
        "steps_soft": 30,
        "steps_hard": 40,
        "tool_calls_soft": 16,
        "tool_calls_hard": 24,
        "experiments_soft": 1,
        "experiments_hard": 2,
        "completion_tokens_soft": 12000,
        "completion_tokens_hard": 20000,
        "prompt_tokens_soft": 80000,
        "prompt_tokens_hard": 150000,
        # A turn with no tool call spends budget and leaves no record.  After the
        # first one, the next call is forced to use a tool with a smaller cap; a
        # second text-only turn ends the session rather than burning the budget.
        "text_only_turns_hard": 2,
        "text_only_retry_tokens": 1024,
        "daily_sessions": 12,
        "daily_tokens": 1_500_000,
    },
    "sandbox": {
        "enabled": True,
        "memory_mib": 2048,
        "wall_s": 300,
        "wall_hard_s": 600,
        "cpus": 2,
        "tasks": 64,
        "fsize_mib": 50,
        "dir_mib": 200,
        "output_bytes": 10 * 1024 * 1024,
        "python": "/usr/bin/python3",
    },
    "web": {
        "searxng": "http://192.0.2.22:8080",
        "search_enabled": True,
        "fetch_enabled": True,
        "timeout_s": 15,
        "max_redirects": 3,
        "max_raw_bytes": 2 * 1024 * 1024,
        "max_text_bytes": 20 * 1024,
        "search_results": 6,
        "max_query_chars": 300,
        "cache_ttl_s": 900,
        "cache_max_bytes": 32 * 1024 * 1024,
        "per_domain_min_interval_s": 1.0,
        "max_downloads_per_session": 40,
        "max_download_bytes_per_session": 50 * 1024 * 1024,
        "user_agent": "gochu/0.1 (+https://gochu.erik-schuetze.dev)",
    },
    "discovery": {
        # Harness-side sampling of public material.  The model never supplies a
        # query or a random seed; the harness samples and records the result.
        "enabled": True,
        "sources": ["wikipedia", "openalex"],
        "timeout_s": 20,
        "max_bytes": 1024 * 1024,
        "max_text_bytes": 12000,
        "attempts": 3,
        "user_agent": "gochu/0.1 (open-ended research; Wikimedia API)",
    },
    "synthetic": {
        # Calibration remains available through --mode synthetic, `eval synthetic`
        # and explicit tests.  Ordinary open sessions do not surface synthetic
        # observations unless this is turned on deliberately.
        "available_in_open": False,
    },
    "api": {
        # Read-only Observatory API.  Defaults are loopback-only and
        # unauthenticated; LAN binding is an explicit choice and requires a
        # bearer token (see docs/API.md).  Never put a token in this file.
        "host": "127.0.0.1",
        "port": 8091,
        "token_file": "state/api.token",
        "allowed_networks": [],
        "cors_origins": [],
        "default_page_size": 50,
        "max_page_size": 500,
        "status_stale_seconds": 900,
        "log_requests": True,
        "artifact_roots": [
            "lab/artifacts",
            "lab/experiments",
            "lab/theories",
            "lab/notes",
        ],
    },
    "session": {
        "context_budget_tokens": 20000,
        "tool_output_bytes": 8192,
        "max_model_turns": 10,
        "initial_prompt": (
            "You have a lab, a local model, memory, and tools. There is no assigned "
            "topic. Observe what is there, follow an interest, build something small, "
            "or stop. Informal exploration needs no hypothesis. Output volume is not "
            "a goal."
        ),
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


# Bounds for the numeric web settings.  Values outside these ranges are clamped
# rather than trusted; unparseable values fall back to the code default.  This
# keeps an old or hand-edited config file safe without requiring new keys.
_WEB_BOOLS = ("search_enabled", "fetch_enabled")
_WEB_INTS: dict[str, tuple[int, int]] = {
    "max_redirects": (0, 20),
    "max_raw_bytes": (1024, 64 * 1024 * 1024),
    "max_text_bytes": (256, 1024 * 1024),
    "search_results": (1, 50),
    "max_query_chars": (1, 4000),
    "cache_ttl_s": (0, 86400),
    "cache_max_bytes": (0, 1024 * 1024 * 1024),
    "max_downloads_per_session": (0, 10000),
    "max_download_bytes_per_session": (0, 2 * 1024 * 1024 * 1024),
}
_WEB_FLOATS: dict[str, tuple[float, float]] = {
    "timeout_s": (1.0, 300.0),
    "per_domain_min_interval_s": (0.0, 60.0),
}


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return default


def _clamp_web(web: dict[str, Any], defaults: dict[str, Any]) -> None:
    for key in _WEB_BOOLS:
        web[key] = _coerce_bool(web.get(key, defaults[key]), bool(defaults[key]))
    for key, (low, high) in _WEB_INTS.items():
        default = int(defaults[key])
        try:
            value = int(web.get(key, default))
        except (TypeError, ValueError):
            value = default
        web[key] = max(low, min(high, value))
    for key, (low, high) in _WEB_FLOATS.items():
        default = float(defaults[key])
        try:
            value = float(web.get(key, default))
        except (TypeError, ValueError):
            value = default
        web[key] = max(low, min(high, value))
    user_agent = web.get("user_agent", defaults["user_agent"])
    if isinstance(user_agent, str) and user_agent.strip():
        web["user_agent"] = user_agent.strip()[:256]
    else:
        web["user_agent"] = defaults["user_agent"]


def _apply_clamps(data: dict[str, Any]) -> None:
    web = data.get("web")
    if not isinstance(web, dict):
        web = {}
        data["web"] = web
    _clamp_web(web, DEFAULTS["web"])
    discovery = data.get("discovery")
    if isinstance(discovery, dict):
        discovery["enabled"] = _coerce_bool(
            discovery.get("enabled", True), True)
    synthetic = data.get("synthetic")
    if not isinstance(synthetic, dict):
        synthetic = {}
        data["synthetic"] = synthetic
    synthetic["available_in_open"] = _coerce_bool(
        synthetic.get("available_in_open", False), False)


class Config:
    def __init__(self, data: dict[str, Any], path: Path | None = None):
        self.data = data
        self.path = path

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    @property
    def server_argv_extra(self) -> list[str]:
        return shlex.split(str(self.get("server.extra_args", "")))

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)


def load(paths: Paths) -> Config:
    cfg_path = paths.config / "gochu.toml"
    data = copy.deepcopy(DEFAULTS)
    if cfg_path.exists():
        with open(cfg_path, "rb") as fh:
            user = tomllib.load(fh)
        data = _deep_merge(data, user)
    _apply_clamps(data)
    return Config(data, cfg_path if cfg_path.exists() else None)
