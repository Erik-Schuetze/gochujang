"""Consistent, sanitized research snapshot.

The canonical database is never copied file-by-file.  SQLite's online backup
API copies a transactionally consistent database even while Gochu writes.  The
copy is then sanitized in place, vacuumed (so stale page images cannot leak
redacted values), and scanned against the publication denylist.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as stat_mod
import unicodedata
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from .. import util
from ..artifact_curation import CurationError, CurationStore
from ..artifact_store import (ArtifactStore, ArtifactStoreError, SHA256_RE,
                              RecoveryReport,
                              recover_registered_artifacts)
from ..db import SYNTHETIC_WORLDS, _json_extract_available
from ..paths import Paths
from ..publication_policy import MAX_PUBLIC_BYTES, evaluate_artifact
from . import SANITIZATION_RULES, SANITIZATION_VERSION
from .canonical import canonical_bytes, rfc3339, rfc3339_now

REQUIRED_TABLES = (
    "schema_migrations", "sessions", "steps", "observations", "questions",
    "observation_sources", "question_events", "artifacts",
)
COUNT_TABLES = (
    "sessions", "steps", "observations", "observation_sources", "questions",
    "question_events", "theories", "predictions", "experiments",
    "experiment_runs", "episodes", "artifacts", "notes", "retrieval_log",
)
# Foreign-key edges added by schema v2 that must be checked before a snapshot
# is published.  Empty result from PRAGMA foreign_key_check means "valid".
FOREIGN_KEY_TABLES = ("observation_sources", "question_events")

_SECRET_KEYS = {
    "token", "api_token", "access_token", "password", "passwd", "secret",
    "credential", "credentials", "env", "environment", "argv", "argv_hash",
    "cmdline", "command_line",
    # Common credential spellings found in config, provenance and headers.
    "api_key", "apikey", "api-key", "secret_key", "secretkey", "access_key",
    "accesskey", "refresh_token", "id_token", "session_token", "private_key",
    "privatekey", "client_secret", "authorization", "auth", "bearer",
}
_STATUS_DROP_KEYS = _SECRET_KEYS | {"pid", "owned", "host", "port"}
# Substrings that make a JSON key secret-like even when it carries a suffix or
# prefix (for example ``openai_api_key`` or ``aws_secret_access_key``).
_SECRET_KEY_TOKENS = (
    "secret", "password", "passwd", "credential", "api_token", "api_key",
    "apikey", "access_token", "refresh_token", "id_token", "session_token",
    "private_key", "privatekey", "client_secret", "authorization",
)


def _is_secret_key(key: str) -> bool:
    low = str(key).lower()
    if low in _SECRET_KEYS:
        return True
    return any(token in low for token in _SECRET_KEY_TOKENS)


_MODEL_DROP_KEYS = {
    "binary", "executable", "path", "template", "model_path", "cwd", "root",
    "dir", "directory", "file", "location", "frozen_dir", "entrypoint",
    "stdout_path", "stderr_path", "argv",
}
_PATHISH_KEYS = {
    "path", "paths", "binary", "executable", "template", "model_path",
    "file", "filename", "dir", "directory", "folder", "cwd", "root",
    "frozen_dir", "entrypoint", "stdout_path", "stderr_path", "location",
    "log_path", "output_path", "input_path",
}

_DENY_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("absolute-home-path", re.compile(rb"/home/")),
    ("absolute-user-path", re.compile(rb"/Users/")),
    # Keep this prefix list aligned with ``_HOST_PREFIXES`` and docs/SYNC.md so
    # the scrubber and the denylist cannot drift apart.
    # A path prefix must start a token: start of line, or any non-word byte.
    # This includes punctuation such as ``)`` and ``|`` and multi-byte Unicode
    # whitespace (for example NBSP), so a host path following a URL delimiter
    # is still matched rather than being hidden by the URL span.
    ("absolute-host-path", re.compile(
        rb"(?:^|[^A-Za-z0-9_])/"
        rb"(?:etc|usr|root|proc|run|sbin|bin|tmp|var|opt|srv|mnt|data)/",
        re.MULTILINE)),
    # A drive letter must be followed by a separator and then a genuine path
    # segment (three ordinary name bytes).  A bare ``[A-Za-z]:[\\/]`` also
    # matches serialized JSON text such as ``d:\n`` (the string ``d:`` followed
    # by a newline escape), ``t:\"`` and LaTeX control sequences like ``x:\y``.
    # Requiring a real segment keeps those out while still catching drive paths
    # (``C:\Users\alice``, ``D:\data\file``, ``C:/Users/alice``).  A serialized
    # ``\uXXXX`` escape is rejected explicitly: its four hex digits would
    # otherwise look like a short segment.
    ("absolute-windows-path", re.compile(
        rb"(?i)(?:^|[^A-Za-z0-9_])[A-Za-z]:[\\/]"
        rb"(?![uU][0-9A-Fa-f]{4})[A-Za-z0-9_.~-]{3}",
        re.MULTILINE)),
    # High-confidence host paths abort even inside an http(s) URL span.  A
    # search-result URL may legitimately contain a path that looks like
    # ``/tmp/x`` (kept URL-scoped), but these locations are specific enough
    # that a real publication has no reason to carry them, whether they appear
    # as prose or inside a URL path/query.  Prefer flagging over publishing.
    # ``/home/<user>`` and ``/Users/<user>`` require a user segment; a bare
    # ``/home`` or ``/home/`` directory reference stays ordinary URL text.
    # The user segment accepts any non-slash, non-whitespace, non-delimiter
    # byte (so Unicode usernames match; quotes and URL punctuation are
    # excluded so a bare ``/home/`` does not match the following delimiter).
    # The scan also runs against a POSIX-normalized copy (``//``, ``./`` and
    # ``../`` spellings are collapsed/resolved).
    # ``/etc`` covers the sensitive account files and their Debian backup
    # ``-`` variants, sudoers and the SSH configuration directory; ordinary
    # lookalikes such as ``/etc/passwords`` or ``/etc/hostname`` stay clean.
    ("high-confidence-host-file", re.compile(
        rb"/etc/(?:(?:passwd|shadow|gshadow|group|sudoers|hosts)-?"
        rb"(?![A-Za-z0-9_-])|ssh/)")),
    ("high-confidence-home-path", re.compile(
        rb"/home/[^/\x00-\x20\x7f\"'<>`\\()\[\]{},;|?#&=]+")),
    ("high-confidence-user-path", re.compile(
        rb"/Users/[^/\x00-\x20\x7f\"'<>`\\()\[\]{},;|?#&=]+")),
    ("high-confidence-root-path", re.compile(rb"/root/")),
    # ``/proc/<anything>``: numeric pids, process-state entries and arbitrary
    # pseudo-files.  A small allowlist of standard read-only introspection
    # files (``cpuinfo``, ``meminfo``, ``self/smaps``, ...) is exempted by
    # ``_safe_proc_reference`` below: naming one of those kernel interfaces in
    # a research note is not a host-path leak.  Sensitive ``self`` entries
    # (``cmdline``, ``environ``, ``fd``, ...) and every numeric pid still abort.
    ("high-confidence-proc-path", re.compile(
        rb"/proc/[^/\x00-\x20\x7f\"'<>`\\()\[\]{},;|?#&=]+")),
    ("high-confidence-run-path", re.compile(rb"/run/")),
    ("high-confidence-var-lib-path", re.compile(rb"/var/lib/")),
    ("high-confidence-var-log-path", re.compile(rb"/var/log/")),
    ("api-token-file", re.compile(rb"api\.token")),
    ("private-key", re.compile(
        rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("credential-prefix", re.compile(
        rb"\b(?:sk-(?:proj|ant|or|live|test)-[A-Za-z0-9_\-]{8,}"
        rb"|sk-[A-Za-z0-9]{20,}"
        rb"|AKIA[0-9A-Z]{16}"
        rb"|gh[pousr]_[A-Za-z0-9]{20,}"
        rb"|xox[baprs]-[A-Za-z0-9\-]{10,}"
        rb"|AIza[0-9A-Za-z_\-]{35}"
        rb"|gsk_[A-Za-z0-9]{20,}"
        rb"|hf_[A-Za-z0-9]{20,}"
        rb"|glpat-[A-Za-z0-9_\-]{20,}"
        rb"|sk_live_[A-Za-z0-9]{16,}"
        rb"|npm_[A-Za-z0-9]{20,}"
        rb"|pypi-[A-Za-z0-9_\-]{20,})")),
    ("authorization-header", re.compile(
        rb"(?i)\b(?:authorization|proxy-authorization)\s*[:=]\s*"
        rb"(?:basic|bearer|token|digest)\s+\S{4,}")),
    # A bare bearer credential must contain a digit to avoid matching ordinary
    # prose such as "bearer of good news".
    ("bearer-token", re.compile(
        rb"(?i)\bbearer\s+(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{12,}")),
    ("url-userinfo", re.compile(
        rb"(?i)\b[a-z][a-z0-9+.\-]*://[^/\s:@]{1,64}:[^/\s@]{1,128}@")),
    # ``token`` is a common ordinary noun in parser/tool output (for example
    # ABC notation "?? token: D2F").  Require a credential-shaped value for
    # bare token assignments while keeping the broader secret-name forms.
    ("secret-assignment", re.compile(
        rb"(?i)\b(?:"
        rb"(?:(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|"
        rb"refresh[_-]?token|id[_-]?token|session[_-]?token|secret|"
        rb"password|passwd|private[_-]?key|client[_-]?secret)"
        rb"(?:\\?[\"'])?\s*[=:]\s*(?:\\?[\"'])?[^\s&\"'<>\\]{4,})"
        rb"|(?:(?:token)(?:\\?[\"'])?\s*[=:]\s*(?:\\?[\"'])?"
        rb"[A-Za-z0-9._~+/=\-]{8,})"
        rb")")),
    ("query-string-token", re.compile(
        rb"(?i)[?&](?:token|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|"
        rb"refresh[_-]?token|id[_-]?token|secret|password|passwd|sig|signature|"
        rb"client[_-]?secret|key)=[^&\s#\"']{3,}")),
)

_HOST_PREFIXES = ("/home/", "/Users/", "/root/", "/tmp/", "/var/", "/opt/",
                  "/srv/", "/mnt/", "/data/", "/etc/", "/usr/", "/proc/",
                  "/run/", "/sbin/", "/bin/")
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_HTTP_URL_RE = re.compile(r"(?i)^\s*https?://")
# Broad host-path patterns are only meaningful for prose and path fields.  In a
# legitimate search-result URL a path or query component can look exactly like
# an absolute host path (``?file=/tmp/x``), which must not abort publication.
# The ``high-confidence-*`` patterns above are deliberately *not* in this set:
# credential patterns and those specific host locations stay active everywhere,
# including inside URL path/query text.  Prefer flagging over publishing.
_URL_SCOPED_PATTERNS = frozenset({
    "absolute-home-path", "absolute-user-path", "absolute-host-path",
    "absolute-windows-path",
})
# These patterns stay active everywhere (URL spans included) and are also run
# against the POSIX-normalized scan copy, so an equivalent spelling (extra ``/``,
# ``./`` or ``../`` segments, a trailing ``-`` backup suffix, percent/JSON
# encoding) cannot evade them.  Broad host-prefix patterns remain URL-scoped and
# are intentionally *not* applied to normalized text: normalizing a URL's host
# and path could turn ordinary search-result text into a host-path match.
_HIGH_CONFIDENCE_PATTERNS = frozenset({
    "high-confidence-host-file", "high-confidence-home-path",
    "high-confidence-user-path", "high-confidence-root-path",
    "high-confidence-proc-path", "high-confidence-run-path",
    "high-confidence-var-lib-path", "high-confidence-var-log-path",
})
# Extract complete http(s) URL spans.  NUL/control bytes terminate the span so a
# URL stored in a SQLite page cannot swallow unrelated bytes (and a real host
# path elsewhere in that page) into a false URL span.  Backslashes also end the
# span so a JSON-escaped delimiter (``\n``, ``\u0020``) cannot extend a URL over
# a following real host path; a decoded Windows path such as ``C:\Users`` still
# has its drive letter inside the (truncated) URL span.
_URL_SPAN_RE = re.compile(rb"(?i)https?://[^\x00-\x20\"'<>`\\]+")

# Beyond the broad regex, a URL span must not swallow prose or a host path that
# merely follows the URL:
#   * ``,``, ``;`` and ``|`` are legal URL bytes.  They also appear between a
#     URL and prose, so they end the span only when a host-path-looking value
#     follows before the next token boundary and no query/fragment marker comes
#     first.  That keeps ordinary search-result URLs whose path or query
#     contains punctuation while still exposing ``...x,/home/alice``.
#   * A closing ``)``/``]``/``}`` stays in the URL only when it closes a bracket
#     opened inside the same URL.  A balanced pair inside a path (Wikipedia's
#     ``Foo_(bar)``) is legitimate, but the span ends immediately after the
#     closer so a path that merely follows the bracket is scanned.  The only
#     exceptions are a direct continuation into a query/fragment (``?``/``#``)
#     and a bracket that already occurs inside a query/fragment.
#     An unmatched closer ends the span, and an unclosed opener makes the span
#     end there too (conservatively prefer flagging over publishing).
#   * Every Unicode whitespace code point (``str.isspace()``: U+1680, U+2028/9,
#     U+202F, U+205F, U+3000, ...), zero-width/format characters and C0/C1
#     controls (including 0x7F) are not URL text.  The check decodes UTF-8
#     sequences rather than enumerating bytes, so a newly added code point
#     cannot be used to hide a following host path; continuation bytes inside a
#     valid non-ASCII URL path are never mistaken for terminators.
_URL_HARD_TERMINATORS = frozenset(b",;|")
_URL_OPENERS = frozenset(b"([{")
_URL_CLOSERS = {ord(")"): ord("("), ord("]"): ord("["), ord("}"): ord("{")}
_HOST_PREFIX_BYTES = tuple(prefix.encode("ascii") for prefix in _HOST_PREFIXES)
_WINDOWS_ABS_BYTES_RE = re.compile(rb"(?i)[A-Za-z]:[\\/]")
# Invisible code points that are not all in the Cf/Cc/Zs/Zl/Zp categories:
# default-ignorable combining marks (U+034F, U+17B4/U+17B5, U+180B-U+180D),
# Hangul fillers (U+115F/U+1160, U+3164, U+FFA0), variation selectors, bidi
# controls, tag characters and unassigned "special" code points.  They are not
# visible URL text and must not be usable to extend a URL span over a following
# host path.  Visible letters, numbers, punctuation, symbols, ordinary combining
# marks (for example the accent in a decomposed "café") and emoji stay URL text.
_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),  # soft hyphen (Cf)
    (0x034F, 0x034F),  # combining grapheme joiner (Mn)
    (0x061C, 0x061C),  # Arabic letter mark (Cf)
    (0x115F, 0x1160),  # Hangul choseong/jungseong fillers (Lo)
    (0x17B4, 0x17B5),  # Khmer vowel inherent (Mn)
    (0x180B, 0x180F),  # Mongolian free variation selectors + vowel separator
    (0x200B, 0x200F),  # zero-width space/joiners + bidi marks
    (0x202A, 0x202E),  # bidi embedding/override controls
    (0x2060, 0x206F),  # word joiner, invisible operators, bidi isolates
    (0x3164, 0x3164),  # Hangul filler (Lo)
    (0xFE00, 0xFE0F),  # variation selectors
    (0xFEFF, 0xFEFF),  # zero-width no-break space / BOM
    (0xFFA0, 0xFFA0),  # halfwidth Hangul filler (Lo)
    (0xFFF0, 0xFFF8),  # unassigned specials
    (0x1BCA0, 0x1BCA3),  # shorthand format controls
    (0x1D173, 0x1D17A),  # musical symbol format controls
    (0xE0000, 0xE0FFF),  # tags and variation selectors supplement
)
# Invisible/separator code point categories that cannot be URL text.  Cf covers
# SOFT HYPHEN, Arabic letter mark, the bidi embedding/isolate controls, word
# joiner and the like; Cc covers C0/C1 controls; Zs/Zl/Zp cover Unicode
# whitespace/separators.  Visible categories (letters, numbers, punctuation,
# symbols, marks) are valid URL path code points and are never truncated here.
_SPAN_TERMINATOR_CATEGORIES = frozenset(("Cf", "Cc", "Zs", "Zl", "Zp"))
# Bytes that end a contiguous URL token when deciding whether punctuation is
# part of the URL or a separator.  Backslash is deliberately absent so a
# JSON-escaped Windows path (``,C:\Users``) is still recognised across it.
_TOKEN_BOUNDARY = frozenset(range(0x21)) | {
    ord('"'), ord("'"), ord("<"), ord(">"), ord("`")}


def _utf8_codepoint_at(text: bytes, index: int) -> tuple[int | None, int]:
    """Decode the UTF-8 code point at ``index`` as ``(code_point, width)``.

    Invalid or truncated sequences return ``(None, 1)`` so the caller may fall
    back to a Latin-1 interpretation of the single byte.
    """
    lead = text[index]
    if lead < 0x80:
        return lead, 1
    if 0xC2 <= lead <= 0xDF:
        width = 2
    elif 0xE0 <= lead <= 0xEF:
        width = 3
    elif 0xF0 <= lead <= 0xF4:
        width = 4
    else:
        return None, 1
    if index + width > len(text):
        return None, 1
    try:
        decoded = text[index:index + width].decode("utf-8")
    except UnicodeDecodeError:
        return None, 1
    return ord(decoded), width


def _is_span_terminator(code_point: int) -> bool:
    """Whether a code point cannot be URL text in this context.

    The check is exhaustive by construction for the invisible surfaces we care
    about: every Unicode format character, control character and separator ends
    a span, and the explicit default-ignorable ranges cover the invisible code
    points that fall in visible categories (combining marks, Hangul fillers,
    variation selectors, tag characters and unassigned specials).  Visible
    letters, numbers, punctuation, symbols, ordinary combining marks and emoji
    remain URL text, including all non-ASCII path code points.
    """
    for low, high in _DEFAULT_IGNORABLE_RANGES:
        if low <= code_point <= high:
            return True
    return (unicodedata.category(chr(code_point))
            in _SPAN_TERMINATOR_CATEGORIES)


def _token_remainder(data: bytes, start: int) -> bytes:
    end = start
    while end < len(data) and data[end] not in _TOKEN_BOUNDARY:
        end += 1
    return data[start:end]


def _first_host_path(remainder: bytes) -> int | None:
    """Return the offset of the first host-path-looking value, if any."""
    found: int | None = None
    for prefix in _HOST_PREFIX_BYTES:
        position = remainder.find(prefix)
        if position >= 0 and (found is None or position < found):
            found = position
    windows = _WINDOWS_ABS_BYTES_RE.search(remainder)
    if windows is not None and (found is None or windows.start() < found):
        found = windows.start()
    return found


def _hard_terminator_separates_url(data: bytes, start: int) -> bool:
    """Whether punctuation at ``start`` separates the URL from other text.

    A host value that is part of a query/fragment (``?file=/tmp/x``) is already
    URL-scoped by policy, so only a host path before any query/fragment marker
    is treated as a separator.  Everything else keeps the punctuation in the
    URL, avoiding false positives on ordinary search-result URLs.
    """
    remainder = _token_remainder(data, start)
    host = _first_host_path(remainder)
    if host is None:
        return False
    prefix = remainder[:host]
    return b"?" not in prefix and b"#" not in prefix


def _url_span_end(match: re.Match[bytes], data: bytes) -> int:
    """Return the end offset of the valid URL prefix in a broad match."""
    text = match.group(0)
    stack: list[tuple[int, int]] = []  # (opener byte, offset in text)
    in_query = False
    index = 0
    length = len(text)
    while index < length:
        byte = text[index]
        if byte < 0x20 or byte == 0x7F:
            return match.start() + index
        if byte in _URL_HARD_TERMINATORS:
            absolute = match.start() + index + 1
            if not in_query and _hard_terminator_separates_url(data, absolute):
                return match.start() + index
            index += 1
            continue
        if byte == ord("?") or byte == ord("#"):
            in_query = True
        if byte in _URL_OPENERS:
            stack.append((byte, index))
        elif byte in _URL_CLOSERS:
            if not stack or stack[-1][0] != _URL_CLOSERS[byte]:
                # Unmatched closer: the URL ends before it, exposing whatever
                # follows (for example ``.../x)/home/alice``).
                return match.start() + index
            stack.pop()
            after = index + 1
            # Keep the balanced bracket in the URL, but end the span right
            # after it so a path that merely follows the bracket is scanned.
            # A direct query/fragment continuation, or a bracket already
            # inside a query/fragment, is still URL-scoped (a query value may
            # legitimately contain brackets, for example ``?q=Foo_(bar)&x=1``).
            if not in_query and (after >= length
                                 or text[after] not in (ord("?"), ord("#"))):
                return match.start() + after
        elif byte >= 0x80:
            code_point, width = _utf8_codepoint_at(text, index)
            if code_point is None:
                # Standalone Latin-1 whitespace/C1 controls terminate; a
                # continuation byte of a valid sequence is decoded above.
                if 0x80 <= byte <= 0x9F or byte == 0xA0:
                    return match.start() + index
            elif _is_span_terminator(code_point):
                return match.start() + index
            index += width
            continue
        index += 1
    if stack:
        # An unclosed opener makes the boundary ambiguous; end at the first
        # unmatched opener so a following host path is still scanned.
        return match.start() + stack[0][1]
    return match.end()

# Bounded decoding before pattern matching: secrets are frequently
# percent-encoded in URLs or base64-encoded in headers and payloads.  Decoding
# is deliberately capped so scanning published bytes stays cheap.
_BASE64_BLOB_RE = re.compile(rb"[A-Za-z0-9+/_-]{16,}={0,2}")
_MAX_DECODE_BYTES = 4096
_MAX_BASE64_CANDIDATES = 32


class SnapshotError(RuntimeError):
    """The canonical database cannot produce a safe snapshot."""


class SanitizationError(SnapshotError):
    """A denylist pattern was found; publication must abort."""

    def __init__(self, hits: list[dict[str, Any]]):
        self.hits = hits
        super().__init__(
            "publication aborted: sanitized data still matches the denylist "
            f"({len(hits)} hit(s))")


@dataclass
class ArtifactEntry:
    id: str
    name: str
    kind: str
    recorded_path: str
    sha256: str | None
    size: int | None
    missing: bool = False
    status: str = "ok"
    reason: str | None = None

    def manifest_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": self.id,
            "sha256": self.sha256,
            "size": self.size,
            "name": self.name,
            "kind": self.kind,
            "recorded_path": self.recorded_path,
        }
        if self.missing:
            entry["missing"] = True
        if self.status != "ok":
            entry["status"] = self.status
        if self.reason:
            entry["reason"] = self.reason
        return entry


@dataclass
class SnapshotResult:
    build_dir: Path
    db_path: Path
    status_path: Path
    status_doc: dict[str, Any]
    status_generated_at: str
    artifacts: list[ArtifactEntry]
    counts: dict[str, int]
    research_counts: dict[str, int]
    excluded_counts: dict[str, int]
    schema_version: int
    snapshot_sha256: str
    snapshot_size: int
    status_sha256: str
    status_size: int
    journal_mode: str
    integrity: str
    foreign_keys_ok: bool = True
    foreign_key_violations: tuple[dict[str, Any], ...] = ()
    sanitization_rules: tuple[str, ...] = SANITIZATION_RULES
    # Local operator detail only.  This is never written into the published
    # manifest or snapshot: it can describe artifacts that are not released.
    artifact_recovery: dict[str, Any] = field(default_factory=dict)
    withheld_artifacts: int = 0

    def relocated(self, build_dir: Path) -> "SnapshotResult":
        build_dir = Path(build_dir)
        return replace(self, build_dir=build_dir,
                       db_path=build_dir / "snapshot" / "gochujang.db",
                       status_path=build_dir / "status" / "status.json")

    def artifact_by_sha(self) -> dict[str, ArtifactEntry]:
        out: dict[str, ArtifactEntry] = {}
        for entry in self.artifacts:
            if entry.sha256 and not entry.missing:
                out.setdefault(entry.sha256, entry)
        return out


# --------------------------------------------------------------- sanitization
def _looks_absolute_host_path(value: str) -> bool:
    if _WINDOWS_ABS_RE.match(value):
        return True
    if not value.startswith("/"):
        return False
    return value.startswith(_HOST_PREFIXES)


def _repo_relative(value: str, root: Path) -> str:
    """Reduce an absolute path to repo-relative, otherwise to its basename.

    Relative paths containing ``..`` or a leading ``~`` are never written back
    verbatim: they could escape the repository or resolve to a home directory
    on the reader's machine.  HTTP(S) URLs are left intact: normalising them
    would corrupt the URL and could turn a query value into a host-path match.
    """
    if _HTTP_URL_RE.match(value):
        return value
    if _WINDOWS_ABS_RE.match(value):
        return Path(value.replace("\\", "/")).name
    text = os.path.normpath(value.replace("\\", "/"))
    root_resolved = root.resolve()
    try:
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                return str(candidate.relative_to(root_resolved)).replace(os.sep, "/")
            except ValueError:
                return candidate.name
        if any(part in ("..", "~") for part in candidate.parts):
            return candidate.name
        return str(candidate).replace(os.sep, "/")
    except OSError:
        return Path(text).name


def _artifact_safe_name(value: str) -> str:
    """Return a benign, non-traversing artifact path fragment for publication."""
    name = Path(os.path.normpath(value.replace("\\", "/"))).name
    name = "".join(ch for ch in name if ord(ch) >= 32 and ch != "\x7f").strip()
    return name or "artifact"


def _scrub_json(value: Any, root: Path, *, in_model: bool = False) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in _STATUS_DROP_KEYS:
                continue
            if in_model and low in _MODEL_DROP_KEYS:
                continue
            if _is_secret_key(low):
                continue
            child_in_model = in_model or low in ("model", "provenance", "model_meta")
            if isinstance(item, str) and low in _PATHISH_KEYS:
                out[key] = _repo_relative(item, root)
            else:
                out[key] = _scrub_json(item, root, in_model=child_in_model)
        return out
    if isinstance(value, list):
        return [_scrub_json(item, root, in_model=in_model) for item in value]
    if isinstance(value, tuple):
        return [_scrub_json(item, root, in_model=in_model) for item in value]
    if isinstance(value, str) and _looks_absolute_host_path(value):
        return _repo_relative(value, root)
    return value


def _sanitize_model_meta(raw: Any, root: Path) -> str:
    parsed = util.loads(raw, {}) if isinstance(raw, str) else raw
    if not isinstance(parsed, dict):
        return util.dumps({})
    kept: dict[str, Any] = {}
    for key in ("kind", "model", "stream"):
        if key in parsed:
            value = parsed[key]
            if key == "model" and isinstance(value, str) and _looks_absolute_host_path(value):
                value = _repo_relative(value, root)
            kept[key] = value
    return util.dumps(kept)


def _sanitize_config(raw: Any, root: Path) -> str | None:
    if raw is None or raw == "":
        return None
    parsed = util.loads(raw, None)
    if parsed is None:
        return None
    return util.dumps(_scrub_json(parsed, root))


def sanitize_status_doc(doc: dict[str, Any] | None, root: Path,
                        stale_after_seconds: int) -> dict[str, Any]:
    """Sanitize a status export before it enters a generation."""
    clean = _scrub_json(doc or {}, root)
    if not isinstance(clean, dict):
        clean = {}
    clean.setdefault("generated_at", rfc3339_now())
    clean["stale_after_seconds"] = int(stale_after_seconds)
    return clean


def _redact_json_paths(value: Any, root: Path) -> Any:
    """Scrub secrets and host paths without changing the JSON shape.

    Provenance and lifecycle payloads are research record, so keys are kept.
    Only secret-like keys are dropped and absolute host paths are made
    repository-relative.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if _is_secret_key(low):
                continue
            if isinstance(item, str) and low in _PATHISH_KEYS:
                out[key] = _repo_relative(item, root)
            else:
                out[key] = _redact_json_paths(item, root)
        return out
    if isinstance(value, list):
        return [_redact_json_paths(item, root) for item in value]
    if isinstance(value, tuple):
        return [_redact_json_paths(item, root) for item in value]
    if isinstance(value, str) and _looks_absolute_host_path(value):
        return _repo_relative(value, root)
    return value


# A host path embedded in prose or program output (for example a compiler
# diagnostic in a recorded tool result).  The denylist already scans these
# strings; the publication copy must redact them too, because a tool result is
# ordinary evidence and is not a place the model deliberately wrote a path.
_EMBEDDED_HOST_PATH_RE = re.compile(
    r"(^|[^A-Za-z0-9_]|\\[ntr])("
    r"/(?:etc|usr|root|proc|run|sbin|bin|tmp|var|opt|srv|mnt|data|home|Users)"
    r"/[^\s\"'<>`\\,;|]*"
    r"|[A-Za-z]:[\\/][^\s\"'<>`\\,;|]*)",
    re.IGNORECASE | re.MULTILINE,
)
_HTTP_URL_TEXT_RE = re.compile(r"(?i)https?://[^\s\"'<>`\\]+")


def _redact_text_paths(value: str, root: Path) -> str:
    """Replace absolute host paths embedded anywhere in a text value.

    HTTP(S) URLs are left alone: a search-result URL may legitimately contain
    a path-like component, and the denylist already treats it as URL text.  The
    leading group also accepts a JSON escape (``\\n``) so a path at the start of
    a recorded line is not hidden behind the escape's letter.
    """
    spans = [(match.start(), match.end())
             for match in _HTTP_URL_TEXT_RE.finditer(value)]

    def replace(match: re.Match[str]) -> str:
        path = match.group(2)
        if any(start <= match.start(2) < end for start, end in spans):
            return match.group(0)
        return match.group(1) + _repo_relative(path, root)

    return _EMBEDDED_HOST_PATH_RE.sub(replace, value)


def _redact_text_json_paths(value: Any, root: Path) -> Any:
    if isinstance(value, dict):
        return {key: _redact_text_json_paths(item, root)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_text_json_paths(item, root) for item in value]
    if isinstance(value, tuple):
        return [_redact_text_json_paths(item, root) for item in value]
    if isinstance(value, str):
        return _redact_text_paths(value, root)
    return value


def _sanitize_tables(conn: sqlite3.Connection, root: Path) -> None:
    optional = [column for column in ("server_json", "overrides_json")
                if _has_column(conn, "sessions", column)]
    columns = ["config_json", "model_meta_json", *optional]
    rows = conn.execute(
        "SELECT id, " + ", ".join(columns) + " FROM sessions").fetchall()
    assignments = ", ".join(f"{column}=?" for column in columns)
    for row in rows:
        values: list[Any] = [_sanitize_config(row[1], root),
                             _sanitize_model_meta(row[2], root)]
        for index, column in enumerate(optional, start=3):
            raw = row[index]
            values.append(None if raw in (None, "")
                          else util.dumps(_redact_json_paths(
                              util.loads(raw, None), root)))
        conn.execute(
            f"UPDATE sessions SET pid=NULL, {assignments} WHERE id=?",
            (*values, row[0]))

    # Tool results are recorded evidence.  A compiler or interpreter can print
    # an absolute host path into stdout/stderr; that is not a deliberate model
    # note, and the published copy must not carry it.  Scrub embedded paths
    # while preserving the rest of the recorded output.
    if _has_table(conn, "steps") and _has_column(conn, "steps", "detail_json"):
        for row in conn.execute(
                "SELECT id, detail_json FROM steps "
                "WHERE detail_json IS NOT NULL").fetchall():
            parsed = util.loads(row[1], None)
            if parsed is None:
                continue
            conn.execute(
                "UPDATE steps SET detail_json=? WHERE id=?",
                (util.dumps(_redact_text_json_paths(parsed, root)), row[0]))

    # New schema-v2 provenance/lifecycle JSON is research record.  Preserve its
    # structure, but never publish embedded secrets or absolute host paths.
    for table, column in (("observations", "provenance_json"),
                          ("question_events", "evidence_json"),
                          ("predictions", "context_json")):
        if not (_has_table(conn, table) and _has_column(conn, table, column)):
            continue
        id_column = "question_id" if table == "question_events" else "id"
        for row in conn.execute(
                f"SELECT id, {id_column}, {column} FROM {table} "
                f"WHERE {column} IS NOT NULL").fetchall():
            parsed = util.loads(row[2], None)
            if parsed is None:
                continue
            conn.execute(
                f"UPDATE {table} SET {column}=? WHERE id=?",
                (util.dumps(_redact_json_paths(parsed, root)), row[0]))

    if _has_column(conn, "theories", "model_path"):
        for row in conn.execute(
                "SELECT id, model_path FROM theories WHERE model_path IS NOT NULL"):
            conn.execute("UPDATE theories SET model_path=? WHERE id=?",
                         (_repo_relative(str(row[1]), root), row[0]))

    for table, columns in (
            ("experiments", ("frozen_dir", "entrypoint", "result_json")),
            ("experiment_runs", ("stdout_path", "stderr_path", "metrics_json",
                                 "artifacts_json")),
            ("episodes", ("artifacts_json",)),
    ):
        if not _has_table(conn, table):
            continue
        wanted = [c for c in columns if _has_column(conn, table, c)]
        if not wanted:
            continue
        select = ", ".join(("id", *wanted))
        for row in conn.execute(f"SELECT {select} FROM {table}"):
            updates: dict[str, Any] = {}
            for index, column in enumerate(wanted, start=1):
                value = row[index]
                if value is None:
                    continue
                if column.endswith("_json"):
                    parsed = util.loads(value, None)
                    updates[column] = (util.dumps(_scrub_json(parsed, root))
                                       if parsed is not None else None)
                else:
                    updates[column] = _repo_relative(str(value), root)
            if updates:
                assignments = ", ".join(f"{column}=?" for column in updates)
                conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?",
                             (*updates.values(), row[0]))


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone() is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column
               for row in conn.execute(f"PRAGMA table_info({table})"))


# ------------------------------------------------------------------ artifacts
# Match the receiver's declared upload limits.  The snapshot hashes and scans
# each artifact from a single open descriptor, so an unbounded file would be an
# unbounded read; oversized artifacts are omitted rather than uploaded.
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 1024 * 1024 * 1024
# Artifacts are hashed and scanned as a stream, so memory stays bounded even at
# the aggregate 1 GiB publication budget.  The overlap keeps a pattern or a
# bounded percent/base64 blob that straddles a chunk boundary visible.
_ARTIFACT_CHUNK_BYTES = 1024 * 1024
_SCAN_OVERLAP_BYTES = 8192
_MAX_ARTIFACT_SCAN_HITS = 50


@dataclass
class ResolvedArtifact:
    recorded_path: str
    path: Path | None
    status: str  # "ok" | "missing" | "forbidden"
    reason: str | None = None


def _lexically_within(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def _reject_symlink_components(root: Path, relative: Path) -> str | None:
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "forbidden"
        if stat_mod.S_ISLNK(info.st_mode):
            return "forbidden"
    return None


def resolve_artifact(raw: Any, root: Path,
                     allowed_roots: Iterable[Path]) -> ResolvedArtifact:
    """Resolve a recorded artifact path without ever leaving the roots.

    Absolute paths are accepted only when they are lexically inside a permitted
    root; the result is reported repository-relative.  Any symlink component is
    forbidden.
    """
    root = Path(root).resolve()
    allowed = tuple(Path(item).resolve() for item in allowed_roots)
    if not isinstance(raw, str) or not raw.strip():
        return ResolvedArtifact("", None, "forbidden", "artifact has no recorded path")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        return ResolvedArtifact(_artifact_safe_name(raw), None, "forbidden",
                                "artifact path contains control characters")
    if _WINDOWS_ABS_RE.match(raw):
        return ResolvedArtifact(_artifact_safe_name(raw.replace("\\", "/")),
                                None, "forbidden",
                                "absolute artifact path is outside the repository")
    candidate = Path(os.path.normpath(raw.replace("\\", "/")))
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            return ResolvedArtifact(_artifact_safe_name(raw), None, "forbidden",
                                    "absolute artifact path is outside the repository")
    else:
        if any(part in ("..", "~") for part in candidate.parts):
            # Never write the traversal path into the published database.
            return ResolvedArtifact(_artifact_safe_name(raw), None, "forbidden",
                                    "artifact path contains a disallowed component")
        relative = candidate
    absolute = root / relative
    if not any(_lexically_within(absolute, item) for item in allowed):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden",
                                "artifact path is outside the permitted roots")
    component = _reject_symlink_components(root, relative)
    if component == "forbidden":
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path traverses a symlink")
    if component == "missing":
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "missing", "artifact file is missing")
    try:
        info = absolute.lstat()
    except FileNotFoundError:
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "missing", "artifact file is missing")
    except OSError as exc:
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden",
                                f"cannot inspect artifact: {exc.strerror or exc}")
    if stat_mod.S_ISLNK(info.st_mode):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path is a symlink")
    if not stat_mod.S_ISREG(info.st_mode):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path is not a regular file")
    if not any(util.is_within(absolute, item) for item in allowed):
        return ResolvedArtifact(str(relative).replace(os.sep, "/"), None,
                                "forbidden", "artifact path escapes the permitted roots")
    return ResolvedArtifact(str(relative).replace(os.sep, "/"), absolute, "ok")


def _public_artifact_path(raw: Any, root: Path) -> str:
    """Sanitize a recorded path for publication without changing its meaning.

    Normal ``lab/...`` paths are preserved exactly.  Absolute host paths,
    traversal and control characters are reduced to a safe repo-relative or
    basename form.  Content never depends on this value: publication reads the
    protected store by hash.
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        return _artifact_safe_name(raw)
    return _repo_relative(raw.strip(), root)


def _eligible_rows(conn: sqlite3.Connection, curation: CurationStore,
                   artifact_store: ArtifactStore
                   ) -> tuple[set[str], list[dict[str, Any]]]:
    """Split artifact rows into publicly eligible and withheld.

    Eligibility requires both a curator recommendation bound to the exact
    content hash and a fresh deterministic policy check of the stored bytes.
    The curator can only narrow the policy.  An unreadable curation file or an
    unavailable blob withholds; it never releases by default.
    """
    try:
        decisions = curation.decisions()
    except CurationError:
        raise
    released: set[str] = set()
    withheld: list[dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, name, path, hash, size FROM artifacts "
            "ORDER BY created_at, id").fetchall():
        artifact_id = str(row[0])
        item = {"id": artifact_id, "name": str(row[1] or ""),
                "path": str(row[2] or ""), "hash": row[3], "size": row[4]}
        digest = (str(row[3] or "").strip().lower())
        if not SHA256_RE.fullmatch(digest):
            withheld.append(item)
            continue
        recorded_size = row[4]
        try:
            size_int = int(recorded_size) if recorded_size is not None else None
        except (TypeError, ValueError):
            size_int = None
        if size_int is not None and size_int > MAX_PUBLIC_BYTES:
            withheld.append(item)
            continue
        if artifact_store.blob_status(digest, size_int) != "present":
            withheld.append(item)
            continue
        try:
            data = artifact_store.read_bytes(digest,
                                             max_bytes=MAX_PUBLIC_BYTES + 1)
        except (FileNotFoundError, OSError, ValueError):
            withheld.append(item)
            continue
        policy = evaluate_artifact(row[1], row[2], data,
                                   max_bytes=MAX_PUBLIC_BYTES)
        if (not policy.eligible
                or not curation.is_published(artifact_id, digest, size_int,
                                             decisions=decisions)):
            withheld.append(item)
            continue
        released.add(artifact_id)
    return released, withheld


def _path_like_variants(raw: Any, root: Path) -> set[str]:
    """Variants of a recorded path that may appear in serialized step detail."""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return set()
    variants = {text}
    public = _public_artifact_path(text, root).replace("\\", "/")
    if public:
        variants.add(public)
        if public.startswith("lab/"):
            variants.add(public[4:])
        else:
            variants.add("lab/" + public)
    return {value for value in variants if len(value) >= 8}


def _references_withheld(value: Any, needles: tuple[str, ...]) -> bool:
    if isinstance(value, str):
        return any(needle in value for needle in needles)
    if isinstance(value, dict):
        return any(_references_withheld(item, needles)
                   for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_references_withheld(item, needles) for item in value)
    return False


_FINGERPRINT_WINDOW = 64
_FINGERPRINT_MAX_PER_ARTIFACT = 512
_FINGERPRINT_MAX_TOTAL = 8192
_FINGERPRINT_SHORT_MAX = 64


def _normalise_fingerprint_text(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


def _withheld_fingerprints(artifact_store: ArtifactStore,
                           withheld: list[dict[str, Any]]
                           ) -> tuple[set[str], list[str]]:
    """Distinctive normalized windows from bytes that must not be published.

    Withheld artifacts remain readable only in the protected store.  If their
    text is pasted verbatim into a note, theory, observation or raw activity
    record, the same restriction must still apply.  These windows are checked
    against every published text value after the snapshot database is built;
    a match aborts publication rather than silently exposing the content.
    """
    windows: set[str] = set()
    short: list[str] = []
    for item in withheld:
        digest = (str(item.get("hash") or "").strip().lower())
        if not SHA256_RE.fullmatch(digest):
            continue
        try:
            data = artifact_store.read_bytes(
                digest, max_bytes=MAX_PUBLIC_BYTES)
        except (FileNotFoundError, OSError, ValueError):
            continue
        if b"\x00" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        normalised = _normalise_fingerprint_text(text)
        if len(normalised) < 24:
            continue
        if len(normalised) < _FINGERPRINT_WINDOW:
            if len(short) < _FINGERPRINT_SHORT_MAX:
                short.append(normalised)
            continue
        positions = max(
            1, (len(normalised) - _FINGERPRINT_WINDOW) // 16 + 1)
        stride = max(16, (len(normalised) - _FINGERPRINT_WINDOW)
                     // max(1, positions))
        taken = 0
        for start in range(0, len(normalised) - _FINGERPRINT_WINDOW + 1,
                           stride):
            windows.add(normalised[start:start + _FINGERPRINT_WINDOW])
            taken += 1
            if (taken >= _FINGERPRINT_MAX_PER_ARTIFACT
                    or len(windows) >= _FINGERPRINT_MAX_TOTAL):
                break
        if len(windows) >= _FINGERPRINT_MAX_TOTAL:
            break
    return windows, short


def _fingerprint_hit(value: str, windows: set[str],
                     short: list[str]) -> bool:
    if not windows and not short:
        return False
    normalised = _normalise_fingerprint_text(value)
    if len(normalised) >= _FINGERPRINT_WINDOW:
        last = len(normalised) - _FINGERPRINT_WINDOW
        for start in range(last + 1):
            if normalised[start:start + _FINGERPRINT_WINDOW] in windows:
                return True
    for needle in short:
        if needle in normalised:
            return True
    return False


_WITHHELD_MARKER = (
    "withheld: content matches an artifact that is not eligible for "
    "publication")


def _redact_withheld_content(
        conn: sqlite3.Connection,
        fingerprints: tuple[set[str], list[str]]) -> dict[str, Any]:
    """Replace published text that reproduces withheld artifact content.

    Journal entries, notes, theories, observations, episode summaries and raw
    activity records are all public surfaces.  A record that carries a
    distinctive verbatim window from a withheld artifact is replaced with an
    explicit marker in the snapshot copy; the canonical research record is
    untouched.  Matching FTS indexes are rebuilt so the text cannot survive in
    an index shadow table.
    """
    windows, short = fingerprints
    if not windows and not short:
        return {"redacted_fields": 0, "redacted_locations": []}
    redacted = 0
    locations: list[str] = []
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        # Include FTS virtual tables (their text is independently queryable)
        # but not FTS shadow tables, which follow their parent.
        if "_fts_" in table and not table.endswith("_fts"):
            continue
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if not columns:
            continue
        id_column = "id" if "id" in columns else None
        text_columns = [column for column in columns
                        if column not in ("id", "session_id")]
        select = ", ".join(("id" if id_column else "rowid", *text_columns))
        for row in conn.execute(f"SELECT {select} FROM {table}").fetchall():
            row_id = row[0]
            for index, column in enumerate(text_columns, start=1):
                value = row[index]
                if not isinstance(value, str):
                    continue
                if not _fingerprint_hit(value, windows, short):
                    continue
                marker = (util.dumps({"withheld": True,
                                      "reason": _WITHHELD_MARKER})
                          if column.endswith("_json") else _WITHHELD_MARKER)
                criterion = "id=?" if id_column else "rowid=?"
                conn.execute(
                    f"UPDATE {table} SET {column}=? WHERE {criterion}",
                    (marker, row_id))
                redacted += 1
                if len(locations) < 50:
                    locations.append(f"{table}.{column}:{row_id}")
    # Rebuild every FTS index from the redacted source tables.  Shadow-table
    # text must not outlive the redaction.
    for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name LIKE '%_fts' AND name NOT LIKE '%_fts_%'").fetchall():
        table = row[0]
        try:
            conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
        except sqlite3.Error:
            continue
    return {"redacted_fields": redacted, "redacted_locations": locations}


def _withhold_unreleased_references(conn: sqlite3.Connection, root: Path,
                                    withheld: list[dict[str, Any]]) -> dict[str, int]:
    """Remove ineligible artifact references from the published record.

    Tool arguments and results can embed a whole file (``fs_write``) or its
    content (``fs_read``/``python_run``).  When a step mentions an artifact that
    is not eligible for public publication, the harness keeps the step's
    existence but replaces its detail with a withheld marker.  Artifact-id lists
    on episodes and experiment runs are filtered to eligible ids.
    """
    if not withheld:
        return {"withheld_steps": 0, "withheld_references": 0}
    needles: set[str] = set()
    for item in withheld:
        needles.update(_path_like_variants(item.get("path"), root))
        artifact_id = str(item.get("id") or "")
        if len(artifact_id) >= 8:
            needles.add(artifact_id)
        # Do not use the content hash as a needle: an identical blob may be
        # published under another artifact id, and its legitimate references
        # must not be redacted.
    ordered = tuple(sorted(needles))
    marker = ("withheld: this step references an artifact that is not "
              "eligible for public publication")
    withheld_steps = 0
    if _has_table(conn, "steps") and _has_column(conn, "steps", "detail_json"):
        for row in conn.execute(
                "SELECT id, detail_json FROM steps "
                "WHERE detail_json IS NOT NULL").fetchall():
            parsed = util.loads(row[1], None)
            if parsed is None or not _references_withheld(parsed, ordered):
                continue
            conn.execute(
                "UPDATE steps SET detail_json=? WHERE id=?",
                (util.dumps({"withheld": True, "reason": marker}), row[0]))
            withheld_steps += 1
    filtered = 0
    for table in ("episodes", "experiment_runs"):
        if not _has_table(conn, table) or not _has_column(
                conn, table, "artifacts_json"):
            continue
        for row in conn.execute(
                f"SELECT id, artifacts_json FROM {table} "
                "WHERE artifacts_json IS NOT NULL").fetchall():
            parsed = util.loads(row[1], None)
            if not isinstance(parsed, list):
                continue
            kept = []
            for item in parsed:
                if isinstance(item, dict):
                    artifact_id = str(item.get("artifact_id")
                                      or item.get("id") or "")
                    if artifact_id and artifact_id in needles:
                        continue
                    if _references_withheld(item, ordered):
                        continue
                elif str(item) in needles:
                    continue
                kept.append(item)
            if len(kept) != len(parsed):
                conn.execute(
                    f"UPDATE {table} SET artifacts_json=? WHERE id=?",
                    (util.dumps(kept), row[0]))
                filtered += len(parsed) - len(kept)
    return {"withheld_steps": withheld_steps,
            "withheld_references": filtered}


def _collect_artifacts(conn: sqlite3.Connection, root: Path,
                       artifact_store: ArtifactStore,
                       recovery: RecoveryReport,
                       hits: list[dict[str, Any]] | None = None
                       ) -> list[ArtifactEntry]:
    rows = conn.execute(
        "SELECT id, name, kind, path, hash, size FROM artifacts "
        "ORDER BY created_at, id").fetchall()
    entries: list[ArtifactEntry] = []
    total_bytes = 0
    seen_digests: set[str] = set()
    recovered_by_id = recovery.by_id()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            artifact_id = str(row[0])
            name = str(row[1] or Path(str(row[3] or "")).name or "artifact")
            kind = str(row[2] or "file")
            safe_recorded = _public_artifact_path(row[3], root)
            if not safe_recorded:
                safe_recorded = _artifact_safe_name(str(row[3] or name))
            # Only the path is sanitized in the published copy; the recorded
            # hash, size and identity are preserved exactly.
            if isinstance(row[3], str) and safe_recorded != row[3]:
                conn.execute("UPDATE artifacts SET path=? WHERE id=?",
                             (safe_recorded, artifact_id))
            digest = (str(row[4]).strip().lower()
                      if isinstance(row[4], str) else "")
            if not SHA256_RE.fullmatch(digest):
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=None, size=None,
                    missing=True, status="unverified",
                    reason="registration recorded no usable SHA-256"))
                continue
            # The wire manifest requires unique SHA-256 entries.  Distinct
            # registrations may legitimately share identical bytes; keep every
            # database row (and therefore every artifact id) but upload and
            # list the content-addressed blob once.
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            recorded_size: int | None
            try:
                recorded_size = int(row[5]) if row[5] is not None else None
            except (TypeError, ValueError):
                recorded_size = None
            blob_state = artifact_store.blob_status(digest, recorded_size)
            if blob_state != "present":
                report = recovered_by_id.get(artifact_id)
                status = report.status if report is not None else blob_state
                reason = (report.reason if report is not None else None)
                if reason is None:
                    reason = {
                        "missing": "protected artifact bytes are missing",
                        "unsafe": ("protected artifact blob is a symlink or "
                                   "non-regular file"),
                        "corrupt": ("protected artifact blob does not match "
                                    "its recorded size"),
                    }.get(blob_state, "protected artifact bytes are unavailable")
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status=status,
                    reason=reason))
                continue
            try:
                # The store is content-addressed: open the blob once and hash
                # and scan the same descriptor.  The working file is never
                # read here, so later edits cannot change what is published.
                with artifact_store.open_blob(
                        digest, expected_size=recorded_size) as (fd, size):
                    hasher = hashlib.sha256()
                    artifact_total = 0
                    artifact_hits: list[dict[str, Any]] = []
                    carry = b""
                    while True:
                        chunk = os.read(fd, _ARTIFACT_CHUNK_BYTES)
                        if not chunk:
                            break
                        artifact_total += len(chunk)
                        if artifact_total > MAX_ARTIFACT_BYTES:
                            raise util.PathTooLargeError(
                                "artifact exceeds size limit "
                                f"({MAX_ARTIFACT_BYTES})")
                        hasher.update(chunk)
                        if (total_bytes + artifact_total
                                > MAX_ARTIFACT_TOTAL_BYTES):
                            raise SnapshotError(
                                "artifact payload exceeds the publication byte "
                                f"budget ({MAX_ARTIFACT_TOTAL_BYTES} bytes)")
                        if hits is None or len(artifact_hits) >= (
                                _MAX_ARTIFACT_SCAN_HITS):
                            continue
                        window = carry + chunk
                        remaining = (_MAX_ARTIFACT_SCAN_HITS
                                     - len(artifact_hits))
                        for name_, candidate, offset in _pattern_hits(
                                window, limit=remaining):
                            artifact_hits.append({
                                "pattern": name_,
                                "excerpt": _excerpt(candidate, offset),
                            })
                        carry = window[-_SCAN_OVERLAP_BYTES:]
                    actual_digest = hasher.hexdigest()
                    actual_size = artifact_total
            except FileNotFoundError:
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status="missing",
                    reason="protected artifact bytes disappeared"))
                continue
            except ArtifactStoreError:
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status="corrupt",
                    reason="protected artifact blob does not match its record"))
                continue
            except util.PathTooLargeError:
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status="too_large",
                    reason=("protected artifact exceeds the publication size "
                            f"limit ({MAX_ARTIFACT_BYTES} bytes)")))
                continue
            except util.UnsafePathError:
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status="unsafe",
                    reason=("protected artifact blob is a symlink or "
                            "non-regular file")))
                continue
            if actual_digest != digest or (
                    recorded_size is not None and actual_size != recorded_size):
                entries.append(ArtifactEntry(
                    id=artifact_id, name=name, kind=kind,
                    recorded_path=safe_recorded, sha256=digest,
                    size=recorded_size, missing=True, status="corrupt",
                    reason=("protected artifact bytes do not match their "
                            "recorded SHA-256/size")))
                continue
            total_bytes += artifact_total
            if hits is not None:
                location = f"artifact:{artifact_id} sha256={digest}"
                for hit in artifact_hits:
                    hit["location"] = location
                hits.extend(artifact_hits)
            entries.append(ArtifactEntry(
                id=artifact_id, name=name, kind=kind,
                recorded_path=safe_recorded, sha256=digest, size=actual_size))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return entries


# ------------------------------------------------------------------- status
# A session is outside the research scope when it is scripted (trigger or
# model_meta kind is ``mock``) or a synthetic-world run.  The predicate must be
# three-valued-logic safe: it is evaluated directly per row by
# ``_research_counts``/``_derive_status``, so a NULL result would exclude a
# normal session from the WHERE clause.  ``json_extract`` returns NULL for
# valid JSON without a ``kind`` key (``{}``, ``null``) and ``json_valid`` is
# false for malformed metadata, so ``COALESCE`` keeps both cases in scope while
# noncanonical-but-valid mock JSON such as ``{ "kind" : "mock" }`` is excluded.
def _mock_meta_sql() -> str:
    if _json_extract_available():
        return ("(model_meta_json IS NOT NULL AND json_valid(model_meta_json) "
                "AND COALESCE(json_extract(model_meta_json,'$.kind'),'')='mock')")
    return ("(COALESCE(model_meta_json,'') LIKE '%\"kind\":\"mock\"%' "
            "OR COALESCE(model_meta_json,'') LIKE '%\"kind\": \"mock\"%')")


_EXCLUDED_SESSION_SQL = (
    "COALESCE(trigger,'') = 'mock' "
    f"OR ({_mock_meta_sql()}) "
    "OR COALESCE(mode,'') = 'synthetic'"
)
_RESEARCH_SESSION_SQL = f"NOT ({_EXCLUDED_SESSION_SQL})"
_EXCLUDED_SESSION_IDS = (
    f"(SELECT id FROM sessions WHERE {_EXCLUDED_SESSION_SQL})")
_SYNTHETIC_MARKS = ",".join("?" for _ in SYNTHETIC_WORLDS)
_SESSION_SCOPED_COUNT_TABLES = (
    "steps", "questions", "theories", "predictions", "experiments",
    "episodes", "artifacts", "notes", "retrieval_log",
)


def _research_session_row(column: str = "session_id") -> str:
    return f"({column} IS NULL OR {column} NOT IN {_EXCLUDED_SESSION_IDS})"


def _research_observation_where() -> str:
    return (f"{_research_session_row('session_id')} "
            f"AND (world IS NULL OR world NOT IN ({_SYNTHETIC_MARKS}))")


def _research_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Research-scoped counts with the same keys as :func:`_counts`."""
    obs_where = _research_observation_where()
    research = _research_session_row("session_id")
    counts: dict[str, int] = {
        "sessions": int(conn.execute(
            f"SELECT COUNT(*) FROM sessions WHERE {_RESEARCH_SESSION_SQL}"
        ).fetchone()[0]),
    }
    for table in _SESSION_SCOPED_COUNT_TABLES:
        counts[table] = int(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {research}").fetchone()[0])
    counts["observations"] = int(conn.execute(
        f"SELECT COUNT(*) FROM observations WHERE {obs_where}",
        SYNTHETIC_WORLDS).fetchone()[0])
    counts["observation_sources"] = int(conn.execute(
        "SELECT COUNT(*) FROM observation_sources WHERE observation_id IN "
        f"(SELECT id FROM observations WHERE {obs_where})",
        SYNTHETIC_WORLDS).fetchone()[0])
    counts["question_events"] = int(conn.execute(
        "SELECT COUNT(*) FROM question_events WHERE question_id IN "
        f"(SELECT id FROM questions WHERE {research})").fetchone()[0])
    counts["experiment_runs"] = int(conn.execute(
        "SELECT COUNT(*) FROM experiment_runs WHERE experiment_id IN "
        f"(SELECT id FROM experiments WHERE {research})").fetchone()[0])
    return {table: counts[table] for table in COUNT_TABLES}


def _excluded_counts(conn: sqlite3.Connection) -> dict[str, int]:
    raw = _counts(conn)
    research = _research_counts(conn)
    return {table: max(0, raw[table] - research[table])
            for table in COUNT_TABLES}


def _read_status_file(paths: Paths) -> tuple[Path, dict[str, Any]] | None:
    # Only the harness-owned canonical export is read; legacy lab/out/status.json
    # is model-writable and must not be trusted or followed.
    path = paths.status_json
    try:
        text = util.safe_read_text(path, max_bytes=8 * 1024 * 1024)
    except FileNotFoundError:
        return None
    except util.UnsafePathError as exc:
        raise SnapshotError(f"status export path is unsafe: {exc}") from exc
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        return path, data
    return None


def _derive_status(conn: sqlite3.Connection) -> dict[str, Any]:
    session = conn.execute(
        f"SELECT * FROM sessions WHERE {_RESEARCH_SESSION_SQL} "
        "ORDER BY started_at DESC, id DESC LIMIT 1"
    ).fetchone()
    counts = _research_counts(conn)
    excluded = _excluded_counts(conn)
    evidence = {str(row[0]): int(row[1]) for row in conn.execute(
        f"SELECT trust, COUNT(*) FROM observations "
        f"WHERE {_research_observation_where()} GROUP BY trust",
        SYNTHETIC_WORLDS)}
    return {
        "generated_at": rfc3339_now(),
        "state": str(session["status"]) if session is not None else "unknown",
        "session": ({"id": session["id"], "status": session["status"],
                     "mode": session["mode"], "started_at": session["started_at"],
                     "last_step": session["last_step"]}
                    if session is not None else None),
        "counts": counts,
        "evidence_balance": evidence,
        "counts_scope": {
            "kind": "research",
            "excludes": [
                "sessions.trigger=mock",
                "sessions.model_meta.kind=mock",
                "sessions.mode=synthetic",
                "observations.world=synthetic",
            ],
            "excluded": excluded,
        },
        "source": "derived-from-snapshot",
    }


def _status_document(paths: Paths, conn: sqlite3.Connection, root: Path,
                     stale_after_seconds: int) -> dict[str, Any]:
    found = _read_status_file(paths)
    if found is not None:
        doc = sanitize_status_doc(found[1], root, stale_after_seconds)
        doc.setdefault("source", str(found[0].relative_to(paths.root))
                       if util.is_within(found[0], paths.root) else found[0].name)
        return doc
    return sanitize_status_doc(_derive_status(conn), root, stale_after_seconds)


# ------------------------------------------------------------------ scanning
_JSON_SIMPLE_ESCAPES = {
    ord('"'): b'"', ord("\\"): b"\\", ord("/"): b"/",
    ord("b"): b"\b", ord("f"): b"\f", ord("n"): b"\n",
    ord("r"): b"\r", ord("t"): b"\t",
}
_HEX4_RE = re.compile(rb"^[0-9A-Fa-f]{4}$")
_MAX_JSON_DECODE_BYTES = 4 * 1024 * 1024
# Canonical JSON serialization adds one escape level to a value, so a payload
# nested N times as escape text needs N+1 passes.  The bound is well above the
# depths a well-formed manifest can produce while still cheap to evaluate.
_MAX_JSON_UNESCAPE_PASSES = 16
# Escape sequences that survive the bounded fixpoint (deeply nested escapes, or
# non-JSON ``\xNN`` escapes that ``_json_unescape`` deliberately leaves alone).
# In the normalized scan copy each is replaced by whitespace so it acts as a
# delimiter and a following host path cannot hide behind the escape's trailing
# letter (``...\\n/etc/passwd`` where the ``n`` is a word byte).
_RESIDUAL_ESCAPE_RE = re.compile(
    rb"\\(?:[nrtbf]|u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2})")


def _json_unescape(data: bytes) -> bytes | None:
    """Expand JSON backslash escapes for scanning, or return ``None``.

    Canonical manifests encode a real newline as the two bytes ``\\n`` and a
    ``\\uXXXX`` sequence may encode any code point.  Scanning the raw bytes can
    miss a host path that follows such an escape because the preceding ``n``
    (or the escape itself) is no longer a delimiter.  Expansion is bounded and
    only produces output when at least one valid escape is present; output never
    exceeds the input length.  Not a JSON parser: it expands escapes in any
    text, including database row values that are not themselves JSON.
    """
    if b"\\" not in data or len(data) > _MAX_JSON_DECODE_BYTES:
        return None
    out = bytearray()
    index = 0
    length = len(data)
    changed = False
    while index < length:
        byte = data[index]
        if byte != 0x5C or index + 1 >= length:
            out.append(byte)
            index += 1
            continue
        nxt = data[index + 1]
        simple = _JSON_SIMPLE_ESCAPES.get(nxt)
        if simple is not None:
            out += simple
            index += 2
            changed = True
            continue
        if nxt == ord("u") and index + 6 <= length:
            digits = data[index + 2:index + 6]
            if _HEX4_RE.match(digits):
                code_point = int(digits, 16)
                index += 6
                if (0xD800 <= code_point <= 0xDBFF and index + 6 <= length
                        and data[index:index + 2] == b"\\u"):
                    low_digits = data[index + 2:index + 6]
                    if _HEX4_RE.match(low_digits):
                        low = int(low_digits, 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            code_point = (0x10000
                                          + ((code_point - 0xD800) << 10)
                                          + (low - 0xDC00))
                            index += 6
                if 0xD800 <= code_point <= 0xDFFF:
                    code_point = 0xFFFD  # lone surrogate: not valid UTF-8
                out += chr(code_point).encode("utf-8")
                changed = True
                continue
        out.append(byte)
        index += 1
    return bytes(out) if changed else None


def _expand_json_candidates(seed: bytes, add) -> None:
    """Expand JSON escapes from ``seed`` to a bounded fixpoint.

    Each pass removes one level of escape nesting.  Canonical JSON
    serialization adds one level, so a value escaped N times is handled in
    N+1 passes; the bound of 16 covers the 1-12 depth range plus serialization
    and leaves adversarial headroom.  When the bound is reached while escapes
    remain, a normalized copy replaces every residual escape sequence with a
    space: this keeps the following text visible to the path patterns instead
    of letting the escape's trailing letter (the ``n`` in ``\\n``) act as a
    word byte that hides ``/etc/passwd``.  All forms are scanned.
    """
    current = seed
    for _ in range(_MAX_JSON_UNESCAPE_PASSES):
        expanded = _json_unescape(current)
        if expanded is None:
            break
        add(expanded)
        current = expanded
    normalized = _RESIDUAL_ESCAPE_RE.sub(b" ", current)
    if normalized != current:
        add(normalized)


def _decoded_candidates(data: bytes) -> list[bytes]:
    """Return the original bytes plus bounded percent/base64/JSON decodings."""
    candidates: list[bytes] = [data]

    def add(candidate: bytes) -> None:
        if candidate not in candidates:
            candidates.append(candidate)

    current = data
    for _ in range(2):  # also catch double percent-encoding
        try:
            decoded = urllib.parse.unquote_to_bytes(current)
        except (ValueError, UnicodeDecodeError):
            break
        if decoded == current:
            break
        add(decoded)
        current = decoded
    # JSON escapes are expanded after percent-decoding so that either encoding
    # order (``\\n`` directly, or ``%5Cn`` first) is covered, from every raw and
    # percent-decoded form.  Scan raw and every decoded form.
    for candidate in list(candidates):
        _expand_json_candidates(candidate, add)
    found = 0
    for match in _BASE64_BLOB_RE.finditer(data):
        if found >= _MAX_BASE64_CANDIDATES:
            break
        blob = match.group(0)
        if len(blob) > _MAX_DECODE_BYTES:
            continue
        padded = blob + b"=" * (-len(blob) % 4)
        try:
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            continue
        if len(decoded) < 6 or decoded in candidates:
            continue
        printable = sum(1 for byte in decoded
                        if byte in (9, 10, 13) or 32 <= byte < 127)
        if printable < len(decoded) * 0.85:
            continue
        add(decoded)
        _expand_json_candidates(decoded, add)
        found += 1
    return candidates


# --------------------------------------------------------------- normalization
# Absolute path tokens inside arbitrary text.  A token starts at ``/`` and runs
# to the next control/whitespace, quote, angle bracket, backtick or backslash.
# Backslash is excluded so a JSON-escaped or Windows path is not treated as one
# POSIX token, and quotes/angle brackets keep a path embedded in prose or markup
# separate.
_PATH_TOKEN_RE = re.compile(rb"/[^\x00-\x20\"'<>`\\]*")
# One or more ``-`` directly before a slash or the end of a token is the
# Debian backup-file spelling of a sensitive name (``/etc/passwd-``).  Scanning
# a dash-stripped copy keeps the normalized form robust to that variant.
_PATH_SEGMENT_TRAILING_DASH_RE = re.compile(rb"-+(?=/|$)")


def _normalize_path_token(token: bytes) -> bytes:
    """Return the POSIX-normalized form of an absolute-path token.

    Repeated slashes are collapsed, ``.`` segments removed, ``..`` segments
    resolved against the preceding segment (never above the root), and a
    trailing slash dropped.  This is lexical normalization only; it never
    touches the filesystem.
    """
    parts: list[bytes] = []
    for part in token.split(b"/")[1:]:
        if part in (b"", b"."):
            continue
        if part == b"..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return b"/" + b"/".join(parts)


def _normalized_candidates(data: bytes) -> list[bytes]:
    """Return POSIX-normalized scan copies of ``data`` that differ from it.

    Each absolute-path-looking token is normalized so ``/etc//passwd``,
    ``/etc/./passwd`` and ``/home/x/../alice`` become the canonical spelling.
    Additional copies strip a trailing ``-`` from path segments (the Debian
    backup-file form) and apply Unicode NFC (canonical username spelling).

    Only the always-on high-confidence patterns are scanned against these
    copies.  Broad host-prefix patterns stay URL-scoped and are deliberately
    not applied to normalized text, because normalizing a URL's host and path
    could turn an ordinary search-result URL into a host-path false positive.
    """
    if b"/" not in data:
        return []
    out: list[bytes] = []
    seen: set[bytes] = {data}

    def add(value: bytes) -> None:
        if value not in seen:
            seen.add(value)
            out.append(value)

    normalized = _PATH_TOKEN_RE.sub(
        lambda match: _normalize_path_token(match.group(0)), data)
    add(normalized)
    add(_PATH_SEGMENT_TRAILING_DASH_RE.sub(b"", normalized))
    try:
        text = normalized.decode("utf-8")
    except UnicodeDecodeError:
        return out
    folded = unicodedata.normalize("NFC", text).encode("utf-8")
    add(folded)
    add(_PATH_SEGMENT_TRAILING_DASH_RE.sub(b"", folded))
    return out


def _url_spans(candidate: bytes) -> list[tuple[int, int]]:
    return [(match.start(), _url_span_end(match, candidate))
            for match in _URL_SPAN_RE.finditer(candidate)]


def _inside_spans(position: int, spans: Iterable[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _host_path_start(match: re.Match[bytes], name: str) -> int:
    """Absolute offset where the host path itself begins inside ``match``."""
    local = match.group(0)
    if name == "absolute-windows-path":
        drive = _WINDOWS_ABS_BYTES_RE.search(local)
        return match.start() + (drive.start() if drive else 0)
    if name in ("absolute-home-path", "absolute-user-path"):
        return match.start()
    slash = local.find(b"/")
    return match.start() + (slash if slash >= 0 else 0)


# Standard read-only kernel pseudo-files.  Their names are part of the Linux
# ABI and identify no host path, user or process: a note that says "check
# /proc/self/smaps" is ordinary research prose.  Anything not listed here
# (notably numeric pids, ``self/cmdline``, ``self/environ``, ``self/fd``,
# ``self/root``, ``self/cwd`` and ``self/exe``) remains a high-confidence hit.
_SAFE_PROC_FILES = (
    b"cpuinfo", b"meminfo", b"loadavg", b"stat", b"uptime", b"version",
    b"mounts", b"mountinfo", b"vmstat", b"diskstats", b"filesystems",
    b"cgroups", b"partitions", b"devices", b"swaps",
)
_SAFE_PROC_SELF_FILES = (
    b"smaps", b"smaps_rollup", b"status", b"stat", b"statm", b"maps",
    b"mountinfo", b"mounts", b"limits", b"io", b"oom_score",
    b"oom_score_adj", b"comm", b"wchan", b"sched", b"schedstat",
)
_SAFE_PROC_RE = re.compile(
    rb"/proc/(?:"
    + b"|".join(_SAFE_PROC_FILES)
    + rb"|self/(?:"
    + b"|".join(_SAFE_PROC_SELF_FILES)
    + rb"))(?![A-Za-z0-9_/])")
# Read the whole /proc token so ``self/smaps`` can be distinguished from
# ``self``.  The delimiter set matches ``high-confidence-proc-path`` so prose
# punctuation after the file name does not defeat the check.
_PROC_TOKEN_RE = re.compile(
    rb"/proc/[^\x00-\x20\x7f\"'<>`\\()\[\]{},;|?#&=]*")


def _safe_proc_reference(data: bytes, start: int) -> bool:
    """Whether the ``/proc`` path at ``start`` is a benign introspection file.

    The token is POSIX-normalized first, so equivalent spellings such as
    ``/proc//cpuinfo`` and ``/proc/foo/../cpuinfo`` resolve to the allowed
    form just as the high-confidence scan normalizes them.
    """
    match = _PROC_TOKEN_RE.match(data, start)
    if match is None:
        return False
    token = _normalize_path_token(match.group(0))
    return _SAFE_PROC_RE.fullmatch(token) is not None


def _pattern_hits(data: bytes, *,
                  limit: int | None = None) -> list[tuple[str, bytes, int]]:
    hits: list[tuple[str, bytes, int]] = []
    for candidate in _decoded_candidates(data):
        if limit is not None and len(hits) >= limit:
            break
        spans: list[tuple[int, int]] | None = None
        for name, pattern in _DENY_PATTERNS:
            for match in pattern.finditer(candidate):
                if name in _URL_SCOPED_PATTERNS:
                    if spans is None:
                        spans = _url_spans(candidate)
                    # Host-path patterns consume the boundary character that
                    # precedes the path; test the path's own start, not the
                    # delimiter.  In ``Foo_(bar)/etc/passwd`` the balanced
                    # ``)`` is inside the URL span but ``/etc/`` starts exactly
                    # at the span end, so the path is scanned.  A Windows path
                    # inside a URL query stays exempt even though the URL regex
                    # stops at its backslash.
                    if _inside_spans(_host_path_start(match, name), spans):
                        continue
                if name in ("absolute-host-path", "high-confidence-proc-path"):
                    if _safe_proc_reference(candidate,
                                            _host_path_start(match, name)):
                        continue
                hits.append((name, candidate, match.start()))
                if limit is not None and len(hits) >= limit:
                    return hits
        # Equivalent spellings of a high-confidence path must not evade the
        # always-on patterns.  The normalized copies are consumed only here so
        # URL-scoped broad patterns keep their original semantics.
        for normalized in _normalized_candidates(candidate):
            for name, pattern in _DENY_PATTERNS:
                if name not in _HIGH_CONFIDENCE_PATTERNS:
                    continue
                for match in pattern.finditer(normalized):
                    if name in ("absolute-host-path",
                                "high-confidence-proc-path"):
                        if _safe_proc_reference(
                                normalized,
                                _host_path_start(match, name)):
                            continue
                    hits.append((name, normalized, match.start()))
                    if limit is not None and len(hits) >= limit:
                        return hits
    return hits


def _excerpt(data: bytes, offset: int, width: int = 40) -> str:
    start = max(0, offset - width)
    end = min(len(data), offset + width)
    return data[start:end].decode("utf-8", "replace").replace("\n", " ")[:140]


def _json_string_paths(value: Any, prefix: str = "$") -> Iterable[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _json_string_paths(item, f"{prefix}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _json_string_paths(item, f"{prefix}[{index}]")
    elif isinstance(value, str):
        yield prefix, value


def scan_bytes(data: bytes, location: str = "artifact") -> list[dict[str, Any]]:
    """Scan artifact bytes against the publication denylist.

    The deterministic policy uses this as a mandatory check.  The curator is an
    additional layer, not a substitute; publication scans the full stored blob.
    """
    return [{"pattern": name, "location": location,
             "excerpt": _excerpt(candidate, offset)}
            for name, candidate, offset in _pattern_hits(data)]


def _scan_bytes(data: bytes, location: str,
                hits: list[dict[str, Any]]) -> None:
    hits.extend(scan_bytes(data, location))


def _scan_database(conn: sqlite3.Connection, db_path: Path,
                   hits: list[dict[str, Any]],
                   fingerprints: tuple[set[str], list[str]] | None = None
                   ) -> None:
    """Scan every published text value, then the raw database as a backstop.

    Row-level scanning always runs: a clean whole-file scan does not prove that
    a value is safe once decodings are considered, and offsets inside a SQLite
    page image are not a useful publication location.  Withheld artifact
    content is matched against every text cell so that journal entries, notes,
    theories and raw activity records cannot carry it into publication.
    """
    localized = 0
    fingerprint_windows, fingerprint_short = fingerprints or (set(), [])
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if not columns:
            continue
        id_column = "id" if "id" in columns else None
        for row in conn.execute(f"SELECT * FROM {table}"):
            row_id = row[columns.index(id_column)] if id_column else "?"
            for index, column in enumerate(columns):
                value = row[index]
                if not isinstance(value, str):
                    continue
                if _fingerprint_hit(value, fingerprint_windows,
                                    fingerprint_short):
                    hits.append({
                        "pattern": "withheld-artifact-content",
                        "location": f"{table}.{column}:{row_id}",
                        "excerpt": "[withheld artifact content]",
                    })
                payload = value.encode("utf-8", "replace")
                for name, candidate, offset in _pattern_hits(payload):
                    hits.append({
                        "pattern": name,
                        "location": f"database:{table}.{column} id={row_id}",
                        "excerpt": _excerpt(candidate, offset),
                    })
                    localized += 1
                if len(hits) >= 50:
                    return
    if localized == 0:
        raw = db_path.read_bytes()
        for name, candidate, offset in _pattern_hits(raw):
            hits.append({"pattern": name, "location": "snapshot bytes",
                         "excerpt": _excerpt(candidate, offset)})
            if len(hits) >= 50:
                return


def _scan_status(doc: dict[str, Any], payload: bytes,
                 hits: list[dict[str, Any]]) -> None:
    for path, text in _json_string_paths(doc):
        data = text.encode("utf-8", "replace")
        for name, candidate, offset in _pattern_hits(data):
            hits.append({"pattern": name, "location": f"status:{path}",
                         "excerpt": _excerpt(candidate, offset)})
    _scan_bytes(payload, "status bytes", hits)


def scan_manifest(manifest: dict[str, Any],
                  hits: list[dict[str, Any]] | None = None
                  ) -> list[dict[str, Any]]:
    """Scan the canonical manifest bytes (artifact names included)."""
    hits = hits if hits is not None else []
    _scan_bytes(canonical_bytes(manifest), "manifest", hits)
    return hits


# ---------------------------------------------------------------- snapshot
def _backup(source: Path, destination: Path) -> None:
    if not source.exists():
        raise SnapshotError(f"canonical database not found: {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        destination.unlink()
    except FileNotFoundError:
        pass
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        src.execute("PRAGMA busy_timeout=30000")
        dst = sqlite3.connect(str(destination), timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as exc:
        raise SnapshotError(f"SQLite backup failed: {exc}") from exc
    finally:
        src.close()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in COUNT_TABLES:
        if not _has_table(conn, table):
            raise SnapshotError(f"required research table is missing: {table}")
        out[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return out


def _foreign_key_check(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every dangling foreign-key edge in the snapshot.

    Schema v2 adds ``observation_sources.observation_id`` and
    ``question_events.question_id``.  A dangling edge means the snapshot must
    not be published: the observatory could not reconstruct the record.
    """
    violations: list[dict[str, Any]] = []
    for row in conn.execute("PRAGMA foreign_key_check").fetchall():
        violations.append({
            "table": str(row[0]),
            "rowid": row[1],
            "parent": str(row[2]),
            "fkid": row[3],
        })
    return violations


def _schema_version(conn: sqlite3.Connection) -> int:
    if not _has_table(conn, "schema_migrations"):
        raise SnapshotError("schema_migrations table is missing")
    version = int(conn.execute(
        "SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0])
    if version <= 0:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    return version


def build_snapshot(paths: Paths, *, artifact_roots: Iterable[Path],
                   status_stale_seconds: int, build_dir: Path) -> SnapshotResult:
    """Create a sanitized generation staging directory under ``build_dir``."""
    root = paths.root.resolve()
    build_dir = Path(build_dir)
    snapshot_dir = build_dir / "snapshot"
    status_dir = build_dir / "status"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    status_dir.mkdir(parents=True, exist_ok=True)
    db_out = snapshot_dir / "gochujang.db"

    try:
        _backup(paths.db, db_out)
    except SnapshotError:
        raise
    except Exception as exc:  # noqa: BLE001 - boundary
        raise SnapshotError(f"cannot create a consistent snapshot: {exc}") from exc

    conn = sqlite3.connect(str(db_out), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA secure_delete=ON")
        missing = [table for table in REQUIRED_TABLES if not _has_table(conn, table)]
        if missing:
            raise SnapshotError(
                "canonical database is missing required tables: "
                + ", ".join(missing))
        conn.execute("BEGIN IMMEDIATE")
        try:
            _sanitize_tables(conn, root)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        del artifact_roots  # publication reads the curated protected store
        hits: list[dict[str, Any]] = []
        artifact_store = ArtifactStore(paths.artifact_store)
        curation = CurationStore(
            paths.artifact_curation,
            paths.locks / "artifact-curation.lock")
        try:
            released, withheld = _eligible_rows(
                conn, curation, artifact_store)
        except CurationError as exc:
            # A corrupt decision store is not the same as "nothing curated".
            # Refuse to activate a silently degraded generation; the receiver
            # keeps the last valid snapshot until the state file is fixed.
            raise SnapshotError(
                f"artifact curation state is unreadable: {exc}") from exc
        withheld_fingerprints = _withheld_fingerprints(
            artifact_store, withheld)
        # Recovery and verification cover every registered artifact, including
        # ones that are not (or not yet) authorized for publication.  The
        # protected store is internal; only the publication filter below is
        # public.
        recovery_rows = [dict(row) for row in conn.execute(
            "SELECT id, name, path, hash, size FROM artifacts "
            "ORDER BY created_at, id")]
        recovery_error: str | None = None
        try:
            recovery = recover_registered_artifacts(
                recovery_rows, lab=paths.lab, store=artifact_store)
        except Exception as exc:  # noqa: BLE001 - never block other records
            recovery_error = f"{type(exc).__name__}: {exc}"
            recovery = RecoveryReport()
        conn.execute("BEGIN IMMEDIATE")
        try:
            withheld_stats = _withhold_unreleased_references(
                conn, root, withheld)
            redaction_stats = _redact_withheld_content(
                conn, withheld_fingerprints)
            for item in withheld:
                conn.execute("DELETE FROM artifacts WHERE id=?",
                             (item["id"],))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        # Only curated, hash-bound artifacts remain in the published database.
        # Their bytes are hashed and scanned from the immutable store.
        artifacts = _collect_artifacts(
            conn, root, artifact_store, recovery, hits)
        counts = _counts(conn)
        research_counts = _research_counts(conn)
        excluded_counts = {table: max(0, counts[table] - research_counts[table])
                           for table in COUNT_TABLES}
        fk_violations = _foreign_key_check(conn)
        if fk_violations:
            tables = ", ".join(sorted({str(item["table"])
                                       for item in fk_violations}))
            raise SnapshotError(
                f"snapshot foreign-key check failed for: {tables}")
        schema_version = _schema_version(conn)
        status_doc = _status_document(paths, conn, root, status_stale_seconds)
        last_artifact = status_doc.get("last_artifact")
        if (isinstance(last_artifact, dict)
                and str(last_artifact.get("id") or "") not in released):
            status_doc["last_artifact"] = {
                "withheld": True,
                "reason": "artifact not eligible for public publication"}
        if isinstance(status_doc.get("counts"), dict):
            status_doc["counts"]["artifacts"] = counts["artifacts"]

        status_path = status_dir / "status.json"
        status_bytes = canonical_bytes(status_doc)
        status_path.write_bytes(status_bytes)

        conn.execute("VACUUM")
        conn.execute("PRAGMA journal_mode=DELETE")
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if integrity != "ok":
            raise SnapshotError(f"snapshot integrity_check failed: {integrity}")
        if journal_mode != "delete":
            conn.execute("PRAGMA journal_mode=DELETE")
            journal_mode = str(
                conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        for suffix in ("-wal", "-shm"):
            try:
                Path(str(db_out) + suffix).unlink()
            except FileNotFoundError:
                pass
    finally:
        conn.close()

    snapshot_sha = util.sha256_file(db_out)
    status_sha = util.sha256_bytes(status_bytes)
    status_generated_at = (rfc3339(status_doc.get("generated_at"))
                           or rfc3339_now())

    result = SnapshotResult(
        build_dir=build_dir,
        db_path=db_out,
        status_path=status_path,
        status_doc=status_doc,
        status_generated_at=status_generated_at,
        artifacts=artifacts,
        counts=counts,
        research_counts=research_counts,
        excluded_counts=excluded_counts,
        schema_version=schema_version,
        snapshot_sha256=snapshot_sha,
        snapshot_size=db_out.stat().st_size,
        status_sha256=status_sha,
        status_size=len(status_bytes),
        journal_mode=journal_mode,
        integrity=integrity,
        foreign_keys_ok=not fk_violations,
        foreign_key_violations=tuple(fk_violations),
        artifact_recovery={
            "publication": {"eligible": len(released),
                            "withheld": len(withheld),
                            **withheld_stats,
                            **redaction_stats},
            "recovery_error": recovery_error,
            **recovery.as_dict(),
        },
        withheld_artifacts=len(withheld),
    )

    scan_conn = sqlite3.connect(f"file:{db_out}?mode=ro", uri=True)
    scan_conn.row_factory = sqlite3.Row
    try:
        _scan_database(scan_conn, db_out, hits, withheld_fingerprints)
    finally:
        scan_conn.close()
    _scan_status(status_doc, status_bytes, hits)
    if hits:
        raise SanitizationError(hits)
    return result


def remove_build_dir(build_dir: Path) -> None:
    try:
        shutil.rmtree(build_dir)
    except FileNotFoundError:
        pass
    except OSError:
        pass
