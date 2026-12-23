"""Configuration loading.

Defaults are code; `config/gochujang.toml` overrides them.  The file is agent
read-only.  Values are validated loosely (clamped) rather than trusted.
"""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path
from typing import Any

from .paths import Paths


DEFAULTS: dict[str, Any] = {
    "server": {
        # Qwen4 needs llama.cpp b12977 or newer (qwen4exp support) and its MTP
        # head ships as a separate GGUF, so speculative decoding requires -md.
        "binary": "~/.local/opt/llama.cpp/llama-b13335/llama-server",
        # Unsloth dynamic Q4_K_XL, split over two shards.  llama.cpp follows
        # the -00001-of-00002 name pattern and loads the second shard itself.
        "model": "~/models/qwen4-35b-a3b-ud-q4kxl/"
                 "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf",
        # An int or one entry per shard; 0/[] disables the size check.
        "model_size_bytes": [24719106144, 11520258240],
        "draft_model": "~/models/qwen4-35b-a3b-ud-q4kxl/"
                       "mtp-Qwen4-35B-A3B-Q8_0.gguf",
        "draft_model_size_bytes": 2006805984,
        # Blank mmproj/template mean text-only and the GGUF's embedded chat
        # template.  A configured path is required and must exist.
        "mmproj": "",
        "disable_mmproj_auto": True,
        "template": "",
        "alias": "qwen4-35b-a3b",
        "host": "127.0.0.1",
        "port": 8083,
        "context": 32768,
        "gpu_layers": 99,
        # MoE expert weights of the first N of 40 layers stay in host RAM.
        # This is the tuning knob: raise it on allocation failure, lower it
        # while keeping 1.5-3 GiB of VRAM headroom.  Q8 needs more host
        # residency than Q6_K, hence the higher starting point.
        "n_cpu_moe": 24,
        "load_mode": "mmap",
        "lazy_mode": "auto",
        "cache_type": "f16",
        "batch": 512,
        "ubatch": 256,
        # Qwen4 accepts off/low/high/xhigh; "medium" is Qwen3.8-only and is
        # intentionally not clamped here, so a TOML rollback still works.
        "reasoning_effort": "high",
        "probe_efforts": ["low", "high", "xhigh"],
        "speculative": True,
        "spec_draft_n_max": 3,
        "attach": False,
        "min_free_vram_mib": 4096,
        "start_timeout_s": 300,
    },
    "model": {
        # Qwen4 model card: thinking uses 1.0/0.95/20, non-thinking uses
        # 0.7/0.80/20 with a presence penalty.  The forced-tool recovery call
        # runs with thinking off and picks the plain_* values.
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "plain_temperature": 0.7,
        "plain_top_p": 0.80,
        "plain_top_k": 20,
        "plain_min_p": 0.0,
        "plain_presence_penalty": 1.5,
        # A server-level --reasoning-effort default survives into requests
        # that disable thinking.  Qwen4's template requires an explicit "off"
        # in that case; Qwen3.8 has no "off" level, so its override is empty.
        "non_thinking_effort": "off",
        "max_tokens": 4096,
        # The first call after a cold load pays lazy-embedding page-cache
        # misses and CPU-expert prefill, so the ceilings are generous.
        "request_timeout_s": 600,
        "stall_timeout_s": 120,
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
        # Reserved inside the completion-token cap so the final model turn
        # always has room to write a checkpoint.
        "finalization_tokens": 2048,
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
        # When true, the sandbox stream refuses to run unless the host can
        # enforce cgroup resource controls.  The default keeps the existing
        # best-effort behavior; deployments that need a hard guarantee set it
        # to true and let `gochujang doctor` report the capability gap.
        "require_cgroup": False,
        "memory_mib": 2048,
        "wall_s": 300,
        "wall_hard_s": 600,
        "cpus": 2,
        "tasks": 64,
        "fsize_mib": 50,
        "dir_mib": 200,
        # New regular files (including zero-byte) per sandbox run.  0 disables
        # the static limit; the tool layer still passes the session's remaining
        # file budget dynamically.
        "max_files": 0,
        "output_bytes": 10 * 1024 * 1024,
        "python": "/usr/bin/python3",
    },
    "web": {
        "searxng": "http://127.0.0.1:8080",
        "search_enabled": True,
        "fetch_enabled": True,
        "timeout_s": 15,
        "max_redirects": 3,
        "max_raw_bytes": 2 * 1024 * 1024,
        "max_text_bytes": 20 * 1024,
        "search_results": 6,
        "safesearch": 1,
        "max_query_chars": 300,
        "cache_ttl_s": 900,
        "cache_max_bytes": 32 * 1024 * 1024,
        "per_domain_min_interval_s": 1.0,
        "max_downloads_per_session": 40,
        "max_download_bytes_per_session": 50 * 1024 * 1024,
        "user_agent": "gochujang/0.1 (+https://gochujang.erik-schuetze.dev)",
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
        "user_agent": "gochujang/0.1 (open-ended research; Wikimedia API)",
    },
    "synthetic": {
        # Calibration remains available through --mode synthetic, `eval synthetic`
        # and explicit tests.  Ordinary open/wander sessions do not expose the
        # instrument at all unless this is turned on deliberately; free mode
        # never exposes it.
        "available_in_open": False,
    },
    "local": {
        # Routine host telemetry (CPU frequencies, load, memory, GPU, process
        # counts, disk, entropy, timing) is not part of the default exploration
        # surface.  It remains callable with a brief reason and can be listed
        # explicitly for an operational or genuine-investigation session.
        "diagnostics_in_open": False,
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
        # Per-session ceiling on new workspace files (including zero-byte files).
        # Backward-compatible: older configs inherit this portable default.
        "max_files_hard": 5000,
        # Used by open/wander/synthetic contexts.  Free mode deliberately
        # ignores it and starts from no assigned prompt.
        "initial_prompt": (
            "You have a workspace, a local model, memory, and tools. There is no assigned "
            "topic. Follow an interest, read or think, build something small, test a "
            "question, or stop. Informal exploration needs no hypothesis. Output "
            "volume is not a goal."
        ),
    },
    "curation": {
        # Autonomous public-artifact screening and session titling.  Neither is
        # part of the research loop: they run between sessions, use only the
        # recorded result, and their failures only withhold a decision/title.
        "enabled": True,
        "max_artifacts_per_run": 4,
        "max_titles_per_run": 4,
        "max_tokens": 256,
        "title_max_tokens": 96,
        "timeout_s": 60.0,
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
    "safesearch": (0, 2),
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


def _clamp_number(value: Any, default: int | float, low: int | float,
                  high: int | float, *, integer: bool) -> int | float:
    """Coerce a config number into range, falling back to its default.

    Invalid values never escape as exceptions: a hand-edited config should not
    turn into a traceback before the session's error handling starts.
    """
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


# Budget bounds.  Values are clamped so a bad config cannot make the loop
# fail while converting budgets before the session's try block.  Unparseable
# values fall back to the code default.
_BUDGET_INTS: dict[str, tuple[int, int]] = {
    "session_wall_soft_s": (0, 7 * 24 * 60 * 60),
    "session_wall_hard_s": (1, 7 * 24 * 60 * 60),
    "model_calls_soft": (0, 100000),
    "model_calls_hard": (1, 100000),
    "steps_soft": (0, 1000000),
    "steps_hard": (1, 1000000),
    "tool_calls_soft": (0, 1000000),
    "tool_calls_hard": (1, 1000000),
    "experiments_soft": (0, 10000),
    "experiments_hard": (0, 10000),
    "completion_tokens_soft": (0, 100_000_000),
    "completion_tokens_hard": (1, 100_000_000),
    "finalization_tokens": (256, 100_000_000),
    "prompt_tokens_soft": (0, 100_000_000),
    "prompt_tokens_hard": (0, 100_000_000),
    "text_only_turns_hard": (1, 100),
    "text_only_retry_tokens": (64, 1_000_000),
    "daily_sessions": (0, 100000),
    "daily_tokens": (0, 10_000_000_000),
}

# Session settings coerced before the session's try block.  max_model_turns is
# the effective model-call budget and is therefore validated like one.
_SESSION_INTS: dict[str, tuple[int, int]] = {
    "context_budget_tokens": (256, 10_000_000),
    "tool_output_bytes": (1024, 100_000_000),
    "max_model_turns": (1, 100000),
}

_CURATION_INTS: dict[str, tuple[int, int]] = {
    "max_artifacts_per_run": (1, 32),
    "max_titles_per_run": (1, 32),
    "max_tokens": (64, 1024),
    "title_max_tokens": (32, 256),
}
_CURATION_FLOATS: dict[str, tuple[float, float]] = {
    "timeout_s": (5.0, 300.0),
}


def _clamp_ints(section: dict[str, Any], defaults: dict[str, Any],
                bounds: dict[str, tuple[int, int]]) -> None:
    for key, (low, high) in bounds.items():
        default = int(defaults[key])
        section[key] = int(_clamp_number(section.get(key, default), default,
                                         low, high, integer=True))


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


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    """Return one config section, replacing a non-table with its defaults.

    A hand-edited file can contain ``web = "..."`` instead of a ``[web]``
    table.  Falling back to the code defaults keeps every consumer's
    ``.get()`` calls valid and preserves the documented default behavior.
    """
    section = data.get(name)
    if not isinstance(section, dict):
        section = copy.deepcopy(DEFAULTS[name])
        data[name] = section
    return section


def _normalise_probe_efforts(value: Any, default: list[str]) -> list[str]:
    """Accept a string or list of effort names; keep order, drop blanks."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    efforts = [str(item).strip() for item in items if str(item).strip()]
    return efforts or list(default)


def _apply_clamps(data: dict[str, Any]) -> None:
    server = _section(data, "server")
    server["probe_efforts"] = _normalise_probe_efforts(
        server.get("probe_efforts"), list(DEFAULTS["server"]["probe_efforts"]))
    web = _section(data, "web")
    _clamp_web(web, DEFAULTS["web"])
    discovery = _section(data, "discovery")
    discovery["enabled"] = _coerce_bool(
        discovery.get("enabled", True), True)
    synthetic = _section(data, "synthetic")
    synthetic["available_in_open"] = _coerce_bool(
        synthetic.get("available_in_open", False), False)
    local = _section(data, "local")
    local["diagnostics_in_open"] = _coerce_bool(
        local.get("diagnostics_in_open", False), False)
    budgets = _section(data, "budgets")
    _clamp_ints(budgets, DEFAULTS["budgets"], _BUDGET_INTS)
    session = _section(data, "session")
    _clamp_ints(session, DEFAULTS["session"], _SESSION_INTS)
    curation = _section(data, "curation")
    curation["enabled"] = _coerce_bool(
        curation.get("enabled", True), True)
    _clamp_ints(curation, DEFAULTS["curation"], _CURATION_INTS)
    for key, (low, high) in _CURATION_FLOATS.items():
        default = float(DEFAULTS["curation"][key])
        try:
            value = float(curation.get(key, default))
        except (TypeError, ValueError):
            value = default
        curation[key] = max(low, min(high, value))
    sandbox = _section(data, "sandbox")
    sandbox["enabled"] = _coerce_bool(sandbox.get("enabled", True), True)
    sandbox["require_cgroup"] = _coerce_bool(
        sandbox.get("require_cgroup", False), False)


def _effective_delta(base: Any, current: Any) -> Any:
    """Return the part of ``current`` that differs from ``base``, or None.

    Used to describe runtime (CLI) overrides without conflating them with the
    on-disk configuration, which is separately hashed in ``config_sha256``.
    """
    if isinstance(base, dict) and isinstance(current, dict):
        delta: dict[str, Any] = {}
        for key, value in current.items():
            if key in base:
                nested = _effective_delta(base[key], value)
                if nested is not None:
                    delta[key] = nested
            else:
                delta[key] = copy.deepcopy(value)
        return delta or None
    if base != current:
        return copy.deepcopy(current)
    return None


class Config:
    def __init__(self, data: dict[str, Any], path: Path | None = None):
        self.data = data
        self.path = path
        # Snapshot the loaded (defaults + file) configuration.  The CLI mutates
        # ``data`` after load to apply flags such as --max-turns; the delta is
        # the effective runtime override set recorded with each session.
        self._loaded_data = copy.deepcopy(data)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)

    def effective_overrides(self) -> dict[str, Any]:
        """Runtime (CLI) overrides applied after the file was loaded.

        ``load()`` returns a Config whose data already merges defaults and the
        TOML file.  Command-line flags then mutate ``data``.  This method
        reports only that second delta, so it stays small and inspectable.
        """
        return _effective_delta(self._loaded_data, self.data) or {}


def load(paths: Paths) -> Config:
    """Load defaults, the tracked config, and an optional gitignored local file.

    ``config/gochujang.toml`` is portable and committed.  Workstation-specific
    values (LAN search endpoint, allowed networks, etc.) belong in
    ``config/local.toml``, which is gitignored and merged last.  Local values
    are part of the effective configuration hash but are never published.
    """
    cfg_path = paths.config / "gochujang.toml"
    data = copy.deepcopy(DEFAULTS)
    for path in (cfg_path, paths.config / "local.toml"):
        if path.exists():
            with open(path, "rb") as fh:
                user = tomllib.load(fh)
            data = _deep_merge(data, user)
    _apply_clamps(data)
    return Config(data, cfg_path if cfg_path.exists() else None)
