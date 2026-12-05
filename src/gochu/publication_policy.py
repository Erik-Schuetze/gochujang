"""Deterministic public-artifact eligibility.

Publication is deliberately narrower than internal preservation.  This module
admits only passive material the Observatory already knows how to render
safely: ordinary source code, plain text, Markdown, numeric data and raster
images.  Active documents, executables, archives, oversized files, malformed
text and anything that trips the publication denylist are withheld.

The curator is an additional screening layer, never an authority: a curator
decision can only narrow this policy, never widen it.  Artifact bytes are
untrusted data throughout.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

POLICY_VERSION = 1

# Public artifacts stay small.  The immutable store keeps larger originals.
MAX_PUBLIC_BYTES = 2 * 1024 * 1024
CURATOR_PREVIEW_BYTES = 16 * 1024

_ACTIVE_SUFFIXES = frozenset({
    ".html", ".htm", ".xhtml", ".svg", ".svgz", ".js", ".mjs", ".cjs",
    ".wasm", ".xml", ".xsl", ".xslt", ".xht",
})
_SOURCE_SUFFIXES = frozenset({
    ".py", ".pyw", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh",
    ".go", ".rs", ".java", ".kt", ".kts", ".rb", ".lua", ".r", ".sql",
    ".sh", ".bash", ".zsh", ".fish", ".pl", ".pm", ".swift", ".scala",
    ".hs", ".ml", ".mli", ".clj", ".cljs", ".ex", ".exs", ".erl", ".php",
    ".css", ".scss", ".sass", ".less", ".tex", ".glsl", ".wgsl", ".asm",
    ".s", ".vim", ".el", ".lisp", ".pas", ".f", ".f90", ".f95", ".jl",
})
_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown", ".rst"})
_TEXT_SUFFIXES = frozenset({".txt", ".log", ".text", ".tab"})
_NUMERIC_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson", ".csv", ".tsv"})
_IMAGE_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

_MAGIC = (
    (b"\x7fELF", "ELF executable"),
    (b"MZ", "PE executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O executable"),
    (b"\xfe\xed\xfa\xcf", "Mach-O executable"),
    (b"\xcf\xfa\xed\xfe", "Mach-O executable"),
    (b"\xca\xfe\xba\xbe", "Mach-O universal binary"),
    (b"PK\x03\x04", "ZIP archive"),
    (b"\x1f\x8b", "gzip archive"),
    (b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (b"Rar!\x1a\x07", "RAR archive"),
    (b"%PDF-", "PDF document"),
    (b"\xd0\xcf\x11\xe0", "OLE/Office document"),
    (b"\x00asm", "WebAssembly module"),
    (b"ustar", "tar archive"),
)

_ACTIVE_HEAD = (
    "<!doctype html", "<html", "<svg", "<script", "<?xml", "<!xml",
)

_UTF8_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class PolicyResult:
    eligible: bool
    category: str  # source, text, markdown, numeric, raster, withheld
    reason: str
    needs_curation: bool
    public_content_type: str
    preview: str | None = None


def _withhold(reason: str, category: str = "withheld") -> PolicyResult:
    return PolicyResult(False, category, reason, False, "application/octet-stream")


def _suffixes(name: Any, path: Any) -> tuple[str, ...]:
    out: list[str] = []
    for value in (name, path):
        if not isinstance(value, str) or not value:
            continue
        base = PurePosixPath(value.replace("\\", "/")).name
        suffix = PurePosixPath(base).suffix.lower()
        if suffix and suffix not in out:
            out.append(suffix)
    return tuple(out)


def _category_for(suffixes: tuple[str, ...]) -> tuple[str, str] | None:
    """Return (category, content_type) for a recognised suffix set."""
    for suffix in suffixes:
        if suffix in _IMAGE_TYPES:
            return "raster", _IMAGE_TYPES[suffix]
        if suffix in _ACTIVE_SUFFIXES:
            return "withheld", ""
        if suffix in _MARKDOWN_SUFFIXES:
            return "markdown", "text/markdown; charset=utf-8"
        if suffix in _NUMERIC_SUFFIXES:
            return "numeric", ("application/json; charset=utf-8"
                               if suffix in (".json", ".jsonl", ".ndjson")
                               else "text/csv; charset=utf-8")
        if suffix in _SOURCE_SUFFIXES:
            return "source", "text/plain; charset=utf-8"
        if suffix in _TEXT_SUFFIXES:
            return "text", "text/plain; charset=utf-8"
    return None


def _image_matches(suffix: str, data: bytes) -> bool:
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if suffix == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if suffix == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _truncate_utf8(text: str, limit: int) -> str:
    if len(text.encode("utf-8")) <= limit:
        return text
    out = text.encode("utf-8")[:limit]
    while out:
        try:
            return out.decode("utf-8")
        except UnicodeDecodeError:
            out = out[:-1]
    return ""


def _valid_numeric(suffix: str, text: str) -> bool:
    try:
        if suffix == ".json":
            json.loads(text)
            return True
        if suffix in (".jsonl", ".ndjson"):
            lines = [line for line in text.splitlines() if line.strip()]
            if not lines:
                return False
            for line in lines:
                json.loads(line)
            return True
        if suffix in (".csv", ".tsv"):
            delimiter = "\t" if suffix == ".tsv" else ","
            rows = csv.reader(io.StringIO(text), delimiter=delimiter)
            return any(any(cell.strip() for cell in row) for row in rows)
    except (ValueError, csv.Error):
        return False
    return False


def _looks_active_document(text: str) -> bool:
    head = text.lstrip("﻿ \t\r\n").lower()
    return head.startswith(_ACTIVE_HEAD)


def evaluate_artifact(name: Any, path: Any, data: bytes, *,
                      max_bytes: int = MAX_PUBLIC_BYTES,
                      preview_bytes: int = CURATOR_PREVIEW_BYTES
                      ) -> PolicyResult:
    """Apply the deterministic public-publication policy to one artifact."""
    if not isinstance(data, (bytes, bytearray)):
        return _withhold("artifact bytes are unavailable")
    data = bytes(data)
    if len(data) > max_bytes:
        return _withhold(
            f"artifact exceeds the public size limit ({max_bytes} bytes)")
    if not data:
        return _withhold("empty artifact")
    for magic, label in _MAGIC:
        if data.startswith(magic):
            return _withhold(f"withheld binary/archive type: {label}")

    suffixes = _suffixes(name, path)
    if not suffixes:
        return _withhold("artifact has no publishable file extension")
    recognised = _category_for(suffixes)
    if recognised is None:
        return _withhold(
            "artifact type is not in the passive publication allowlist")
    category, public_type = recognised
    if category == "withheld":
        return _withhold("active web content is withheld")

    # The publication denylist is always authoritative and applies to raster
    # metadata as well as text.  Imported lazily to avoid a module cycle with
    # the snapshot scanner.
    from .sync.snapshot import scan_bytes
    hits = scan_bytes(data, "artifact-policy")
    if hits:
        patterns = ", ".join(sorted({str(hit.get("pattern"))
                                     for hit in hits}))
        return _withhold(f"artifact matches the publication denylist: {patterns}")

    if category == "raster":
        matching = next(
            (suffix for suffix in suffixes
             if suffix in _IMAGE_TYPES and _image_matches(suffix, data)), None)
        if matching is None:
            return _withhold("image bytes do not match their declared type")
        return PolicyResult(
            True, "raster", "safe raster image", False,
            _IMAGE_TYPES[matching])

    if _UTF8_BOM in data[:3]:
        data = data[3:]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _withhold("text artifact is not valid UTF-8")
    if "\x00" in text:
        return _withhold("text artifact contains NUL bytes")
    controls = sum(1 for ch in text
                   if ord(ch) < 32 and ch not in "\t\n\r\f\b")
    if controls > max(8, len(text) // 200):
        return _withhold("text artifact contains excessive control characters")
    if _looks_active_document(text):
        return _withhold("artifact contains an active document preamble")
    if category == "numeric":
        numeric_suffix = next(
            (suffix for suffix in suffixes if suffix in _NUMERIC_SUFFIXES), "")
        if not _valid_numeric(numeric_suffix, text):
            return _withhold("numeric artifact is not parseable")

    return PolicyResult(
        True, category, f"passive {category} artifact", True, public_type,
        preview=_truncate_utf8(text, max(1, int(preview_bytes))))
