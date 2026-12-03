"""JSON shaping shared by every endpoint.

The canonical database stores several columns as compact JSON text and a few
booleans as 0/1.  The API presents parsed values and real booleans so clients do
not have to re-parse harness internals.  Nothing is added that the harness did
not record.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import util

SINGULAR: dict[str, str] = {
    "sessions": "session",
    "steps": "step",
    "observations": "observation",
    "questions": "question",
    "theories": "theory",
    "predictions": "prediction",
    "revisions": "revision",
    "actions": "action",
    "surprises": "surprise",
    "experiments": "experiment",
    "experiment_runs": "experiment_run",
    "episodes": "episode",
    "artifacts": "artifact",
    "notes": "note",
    "retrieval_log": "retrieval",
    "threads": "thread",
}

BOOL_COLUMNS = {
    "is_heldout", "resolved", "chosen", "used", "helped", "owned", "ok",
}

# Columns that are JSON text and the fallback used when parsing fails.
JSON_TEXT_COLUMNS: dict[str, Any] = {
    "detail_json": None,
    "action_json": None,
    "features_json": None,
    "origin_json": None,
    "expected_lp_json": None,
    "parameters_json": None,
    "competing_json": None,
    "target_json": None,
    "context_json": None,
    "expected_json": None,
    "provenance_json": None,
    "server_json": None,
    "overrides_json": None,
    "evidence_json": None,
    "criteria_json": None,
    "result_json": None,
    "metrics_json": None,
    "artifacts_json": None,
    "manifest_json": None,
    "model_meta_json": None,
    "config_json": None,
    "budget_json": None,
    "prediction_error_ids": None,
    "observation_ids": None,
    "result_ids_json": None,
}

JSON_LIST_COLUMNS = {
    "criteria_json", "competing_json", "artifacts_json", "prediction_error_ids",
    "observation_ids", "result_ids_json",
}


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_ts(value: str) -> str:
    """Validate an ISO-8601 query timestamp; return UTC, second precision."""
    parsed = parse_ts(value)
    if parsed is None:
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}")
    return parsed.isoformat(timespec="seconds")


def age_seconds(value: Any, now: datetime | None = None) -> float | None:
    parsed = parse_ts(value)
    if parsed is None:
        return None
    return max(0.0, ((now or datetime.now(UTC)) - parsed).total_seconds())


def duration_seconds(start: Any, end: Any) -> float | None:
    a, b = parse_ts(start), parse_ts(end)
    if a is None or b is None:
        return None
    return max(0.0, (b - a).total_seconds())


def _decode_json(column: str, raw: Any) -> Any:
    if raw is None or raw == "":
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return [] if column in JSON_LIST_COLUMNS else JSON_TEXT_COLUMNS.get(column)


def serialize_row(resource: str, row: Any) -> dict[str, Any]:
    """Convert one SQLite row into the public resource shape."""
    data = dict(row)
    out: dict[str, Any] = {"object": SINGULAR.get(resource, resource.rstrip("s"))}
    for key, value in data.items():
        if key in JSON_TEXT_COLUMNS:
            out_key = key[:-5] if key.endswith("_json") else key
            # observations.action is the action name; action_json holds its
            # parameters.  Avoid overwriting the name with the parameters.
            if resource == "observations" and key == "action_json":
                out_key = "params"
            out[out_key] = _decode_json(key, value)
        elif key == "tags":
            out["tags"] = [part.strip() for part in str(value or "").split(",")
                           if part.strip()]
        elif key in BOOL_COLUMNS:
            out[key] = None if value is None else bool(value)
        else:
            out[key] = value
    if resource == "sessions":
        # Harness configuration and backend metadata are not research data;
        # never let a future field leak an absolute path or secret-like key.
        for key in ("config", "budget", "model_meta", "server", "overrides"):
            if key in out:
                out[key] = sanitize_public(out[key])
    if "started_at" in data and "ended_at" in data:
        out["duration_seconds"] = duration_seconds(data.get("started_at"),
                                                   data.get("ended_at"))
    return out


def list_body(resource: str, items: list[dict[str, Any]], *, total: int,
              limit: int, offset: int, order: str, api_version: str,
              extra: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "object": "list",
        "api_version": api_version,
        "resource": resource,
        "generated_at": util.now_iso(),
        "items": items,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "returned": len(items),
            "has_more": offset + len(items) < total,
            "order": order,
        },
    }
    if extra:
        body.update(extra)
    return body


def error_body(code: str, message: str, *, status: int, detail: Any = None,
               api_version: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "object": "error",
        "api_version": api_version,
        "error": {"code": code, "message": message, "status": status},
    }
    if detail is not None:
        body["error"]["detail"] = detail
    return body


_SECRET_KEYS = {
    "token", "api_token", "access_token", "password", "passwd", "secret",
    "credential", "credentials", "env", "environment", "argv", "cmdline",
    "command_line",
}
_PATH_KEYS = {"path", "binary", "executable"}

# Absolute host paths under system roots that must never reach a LAN client.
# Only these roots are rewritten inside arbitrary string values; research prose
# that happens to mention other paths is left untouched.
_SENSITIVE_ROOT_PATH = re.compile(
    r"(?<![\w.-])/(?:etc|usr|proc|run)/[^\s\"'<>)]*")


def _redact_host_paths(text: str) -> str:
    """Reduce sensitive absolute paths in ``text`` to their basenames."""
    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in ".,;:":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        name = raw.rsplit("/", 1)[-1]
        return (name or "[redacted]") + trailing
    return _SENSITIVE_ROOT_PATH.sub(replace, text)


def sanitize_public(value: Any) -> Any:
    """Recursively remove secrets and absolute host paths from status metadata.

    Research content is returned verbatim elsewhere; this sanitizer is for
    status/model exports, which contain operator paths and could grow fields we
    do not want to publish over LAN.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in _SECRET_KEYS or any(token in low for token in
                                          ("secret", "password", "credential", "api_token")):
                continue
            if ((low in _PATH_KEYS or low.endswith("_path"))
                    and isinstance(item, str)):
                out[key] = Path(item).name
                continue
            out[key] = sanitize_public(item)
        return out
    if isinstance(value, list):
        return [sanitize_public(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_public(item) for item in value]
    if isinstance(value, str):
        return _redact_host_paths(value)
    return value


def truncate_label(value: Any, limit: int = 160) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\n", " ").strip()
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"
