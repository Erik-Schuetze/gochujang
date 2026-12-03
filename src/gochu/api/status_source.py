"""Read the harness status exports without trusting or rewriting them."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import ApiSettings
from .serialize import age_seconds, sanitize_public


def _relative(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _export_from_file(path: Path, *, source: str, stale_after_seconds: int
                      ) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _unavailable(source, "status export not found in this generation",
                            stale_after_seconds)
    except (OSError, ValueError) as exc:
        detail = getattr(exc, "strerror", None) or type(exc).__name__
        return _unavailable(source, f"{detail}", stale_after_seconds)
    if not isinstance(data, dict):
        return _unavailable(source, "status export is not a JSON object",
                            stale_after_seconds)
    age = age_seconds(data.get("generated_at"))
    if age is None:
        # No generated_at: use the file mtime as a conservative age.
        try:
            age = age_seconds(datetime.fromtimestamp(
                path.stat().st_mtime, tz=UTC).isoformat())
        except OSError:
            age = float("inf")
    return {
        "available": True,
        "source": source,
        "generated_at": data.get("generated_at"),
        "age_seconds": round(age, 3) if age != float("inf") else None,
        "stale": (age != float("inf") and age > stale_after_seconds),
        "stale_after_seconds": stale_after_seconds,
        "status": sanitize_public(data),
    }


def _unavailable(source: str | None, reason: str,
                 stale_after_seconds: int) -> dict[str, Any]:
    return {
        "available": False,
        "source": source,
        "generated_at": None,
        "age_seconds": None,
        "stale": None,
        "stale_after_seconds": stale_after_seconds,
        "status": None,
        "reason": reason,
    }


def read_status(settings: ApiSettings) -> dict[str, Any]:
    errors: list[str] = []
    candidates: list[tuple[float, Path, dict[str, Any], Any]] = []
    for path in settings.status_paths:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            detail = getattr(exc, "strerror", None) or type(exc).__name__
            errors.append(f"{_relative(path, settings.root)}: {detail}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{_relative(path, settings.root)}: not a JSON object")
            continue
        age = age_seconds(data.get("generated_at"))
        if age is None:
            # No generated_at: use the file mtime as a conservative age.
            try:
                age = age_seconds(datetime.fromtimestamp(
                    path.stat().st_mtime, tz=UTC).isoformat())
            except OSError:
                age = float("inf")
        candidates.append((float(age), path, data, data.get("generated_at")))

    if candidates:
        age, path, data, generated_at = min(candidates, key=lambda item: item[0])
        return {
            "available": True,
            "source": _relative(path, settings.root),
            "generated_at": generated_at,
            "age_seconds": round(age, 3) if age != float("inf") else None,
            "stale": (age != float("inf") and
                      age > settings.status_stale_seconds),
            "stale_after_seconds": settings.status_stale_seconds,
            "status": sanitize_public(data),
        }

    reason = "no status export found"
    if errors:
        reason = "; ".join(errors)
    return _unavailable(None, reason, settings.status_stale_seconds)


def read_replica_status(view: Any, stale_after_seconds: int) -> dict[str, Any]:
    """Read the status export that belongs to the pinned generation."""
    return _export_from_file(
        view.status_path, source=f"generations/{view.generation_id}/status/status.json",
        stale_after_seconds=stale_after_seconds)
