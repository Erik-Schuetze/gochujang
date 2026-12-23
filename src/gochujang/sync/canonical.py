"""Canonical manifest identity.

The receiver recomputes every identity value from this module's rules.  Do not
change them without changing the wire protocol and both implementations.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from . import FORMAT, FORMAT_VERSION, PROTOCOL_VERSION

GENERATION_RE = re.compile(r"^g-[0-9]{10}-[a-f0-9]{16}$")
SOURCE_ID_RE = re.compile(r"^src-[a-f0-9]{32}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

IDENTITY_KEYS = ("generation_id", "manifest_sha256")


def canonical_text(value: Any) -> str:
    """UTF-8 JSON, sorted keys, no extra whitespace, ASCII escapes disabled."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def canonical_bytes(value: Any) -> bytes:
    return canonical_text(value).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def rfc3339(value: Any = None) -> str | None:
    """Normalize an ISO-8601 value (or now) to ``YYYY-MM-DDTHH:MM:SSZ``."""
    if value is None:
        moment = datetime.now(UTC)
    elif isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    moment = moment.astimezone(UTC).replace(microsecond=0)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def rfc3339_now() -> str:
    result = rfc3339()
    assert result is not None
    return result


def manifest_core(manifest: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items()
            if key not in IDENTITY_KEYS}


def manifest_sha256(manifest: dict[str, Any]) -> str:
    return sha256_bytes(canonical_bytes(manifest_core(manifest)))


def generation_id(sequence: int, digest: str) -> str:
    return f"g-{int(sequence):010d}-{digest[:16]}"


def seal(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return a copy carrying ``manifest_sha256`` and ``generation_id``."""
    sealed = {key: value for key, value in manifest.items()
              if key not in IDENTITY_KEYS}
    digest = manifest_sha256(sealed)
    sealed["manifest_sha256"] = digest
    sealed["generation_id"] = generation_id(int(sealed["sequence"]), digest)
    return sealed


def verify(manifest: dict[str, Any]) -> tuple[bool, str, str]:
    """Recompute identity.  Returns (ok, expected_sha, expected_generation)."""
    digest = manifest_sha256(manifest)
    try:
        expected = generation_id(int(manifest["sequence"]), digest)
    except (KeyError, TypeError, ValueError):
        expected = ""
    ok = (manifest.get("manifest_sha256") == digest
          and manifest.get("generation_id") == expected)
    return ok, digest, expected


def envelope_defaults() -> dict[str, Any]:
    return {"format": FORMAT, "format_version": FORMAT_VERSION,
            "protocol_version": PROTOCOL_VERSION}
