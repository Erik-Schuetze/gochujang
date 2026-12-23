"""Controlled network retrieval for Gochu worlds.

This module is the single place where Gochu talks to the outside world.  It is
deliberately small, stdlib-only, and suspicious by default.  Worlds call
:func:`search` and :func:`fetch`; neither function trusts its input or the
network.

Public API
----------
``HttpPolicy``
    Frozen policy object.  All limits live here so a world cannot silently
    widen them.
``SearchResult`` / ``SearchResponse`` / ``search(query, policy, *, engines=None)``
    Query a SearXNG JSON endpoint and return structured results.  ``answers``
    and ``unresponsive_engines`` are normalised but never trusted as
    instructions.
``RetrievalResult`` / ``fetch(url, policy)``
    Fetch one public http(s) resource with redirect, size, type, charset,
    extraction, caching, and rate-limit controls.
``clear_cache()``
    Drop all cached payloads (and rate-limit bookkeeping); intended for tests.
``NetError`` and subclasses
    Typed failures with a stable ``kind`` string, e.g. ``blocked_private``,
    ``blocked_scheme``, ``blocked_redirect``, ``too_large``,
    ``unsupported_content_type``, ``timeout``, ``http_error``, ``cache_only``.

Security invariants
-------------------
* Only ``http`` and ``https`` URLs are accepted.  URLs with userinfo, or with
  credential-like material / absolute local filesystem paths, are refused.
* DNS is resolved once per hop.  **Every** resolved address must be public;
  the connection is then made to the numeric address that was validated, so a
  second DNS answer (DNS rebinding) cannot redirect the socket.  Redirects are
  followed manually and re-validated (scheme, userinfo, host, port, DNS)
  before every hop.
* The only private-network exception is the exact configured SearXNG origin
  (scheme + host + port) with path ``/search``.  HTTP is permitted for that
  origin only, and only through :func:`search`: :func:`fetch` refuses the
  configured origin entirely (every path), including redirect hops.  Search
  never follows a redirect.  No other private host is reachable.
* Percent-encoding in queries and URLs is decoded repeatedly (bounded) before
  credential and local-path screening, so double/triple-encoded payloads and
  query ``+`` (space) forms cannot bypass it.
* PDF extraction streams ``pdftotext`` output under a byte cap and kills the
  child once the cap is exceeded; it never buffers unbounded output.
* HTTP environment proxies are ignored by construction: the module uses
  ``socket``/``http.client`` directly and never calls ``urllib.request``.
* ``Authorization`` headers are never added.  Request headers are limited to
  Host, User-Agent, Accept, Connection, and conditional GET validators.
* Byte caps are enforced while reading the socket, not after buffering.

Limitations
-----------
Link extraction treats hostnames as public unless they are obviously local or
a literal private IP; it does not resolve every link (that would multiply DNS
traffic).  PDF text extraction shells out to ``pdftotext`` when available and
otherwise returns ``kind == "pdf_unavailable"`` rather than failing.
"""

from __future__ import annotations

import codecs
import hashlib
import html.parser
import http.client
import ipaddress
import json
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

__all__ = [
    "HttpPolicy",
    "SearchResult",
    "SearchResponse",
    "RetrievalResult",
    "NetError",
    "BlockedPrivate",
    "BlockedScheme",
    "BlockedPort",
    "BlockedRedirect",
    "BlockedInput",
    "TooLarge",
    "UnsupportedContentType",
    "FetchTimeout",
    "HttpError",
    "ConnectionFailed",
    "CacheOnly",
    "BadResponse",
    "search",
    "fetch",
    "clear_cache",
    "cache_info",
]

# --------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------

#: Ports a normal fetch may use.  The configured SearXNG origin is exempt.
_ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})

DEFAULT_CONTENT_TYPES: frozenset[str] = frozenset({
    "text/html",
    "text/plain",
    "application/json",
    "application/xml",
    "text/xml",
    "application/pdf",
    "text/csv",
})

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True, slots=True)
class HttpPolicy:
    """Immutable network policy.  Defaults are intentionally conservative.

    ``searxng_origin`` is a canonical ``scheme://host[:port]`` base (no path,
    query, fragment, or userinfo).  When set, that exact origin and port are
    allowed to be private for ``/search`` only.
    """

    connect_timeout: float = 10.0
    read_timeout: float = 15.0
    max_redirects: int = 3
    max_raw_bytes: int = 2_000_000
    max_text_bytes: int = 20_000
    max_links: int = 200
    user_agent: str = "gochujang/0.1"
    allowed_content_types: frozenset[str] = DEFAULT_CONTENT_TYPES
    searxng_origin: str | None = None
    cache_ttl_s: float = 300.0
    cache_max_bytes: int = 8_000_000
    per_domain_min_interval_s: float = 1.0
    max_query_chars: int = 400
    max_search_results: int = 10
    # SearXNG safe-search level: 0 off, 1 moderate, 2 strict.
    safesearch: int = 1
    max_retry_after_s: float = 5.0
    pdf_timeout_s: float = 10.0
    max_pdf_bytes: int = 5_000_000
    cache_only: bool = False

    def __post_init__(self) -> None:
        for name in ("connect_timeout", "read_timeout", "cache_ttl_s",
                     "per_domain_min_interval_s", "max_retry_after_s",
                     "pdf_timeout_s"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        for name in ("max_redirects", "max_raw_bytes", "max_text_bytes",
                     "max_links", "cache_max_bytes", "max_query_chars",
                     "max_search_results", "max_pdf_bytes"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.max_raw_bytes < 1:
            raise ValueError("max_raw_bytes must be at least 1")
        ua = self.user_agent
        if not ua or any(ord(ch) < 32 for ch in ua):
            raise ValueError("user_agent must be non-empty and control-free")
        if self.safesearch not in (0, 1, 2):
            raise ValueError("safesearch must be 0, 1, or 2")
        object.__setattr__(
            self, "allowed_content_types",
            frozenset(str(t).split(";")[0].strip().lower()
                      for t in self.allowed_content_types))
        if self.searxng_origin is not None:
            try:
                canonical = _canonical_origin(str(self.searxng_origin))
            except ValueError as exc:
                raise ValueError(f"invalid searxng_origin: {exc}") from None
            object.__setattr__(self, "searxng_origin", canonical)

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any], **overrides: Any) -> "HttpPolicy":
        """Build a policy from a ``[web]``-style config mapping."""
        timeout = float(cfg.get("timeout_s", 15))
        try:
            safesearch = int(cfg.get("safesearch", 1))
        except (TypeError, ValueError):
            safesearch = 1
        values: dict[str, Any] = {
            "connect_timeout": float(cfg.get("connect_timeout_s", timeout)),
            "read_timeout": float(cfg.get("read_timeout_s", timeout)),
            "max_redirects": int(cfg.get("max_redirects", 3)),
            "max_raw_bytes": int(cfg.get("max_raw_bytes", 2_000_000)),
            "max_text_bytes": int(cfg.get("max_text_bytes", 20_000)),
            "max_links": int(cfg.get("max_links", 200)),
            "user_agent": str(cfg.get("user_agent") or "gochujang/0.1"),
            "searxng_origin": cfg.get("searxng") or None,
            "cache_ttl_s": float(cfg.get("cache_ttl_s", 300)),
            "cache_max_bytes": int(cfg.get("cache_max_bytes", 8_000_000)),
            "per_domain_min_interval_s": float(
                cfg.get("per_domain_min_interval_s", 1.0)),
            "max_query_chars": int(cfg.get("max_query_chars", 400)),
            "max_search_results": int(cfg.get("search_results", 10)),
            "safesearch": max(0, min(2, safesearch)),
            "max_retry_after_s": float(cfg.get("max_retry_after_s", 5.0)),
            "pdf_timeout_s": float(cfg.get("pdf_timeout_s", 10.0)),
            "max_pdf_bytes": int(cfg.get("max_pdf_bytes", 5_000_000)),
        }
        values.update(overrides)
        return cls(**values)


# --------------------------------------------------------------------------
# results
# --------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SearchResult:
    """One structured search result or SearXNG answer."""

    url: str
    title: str
    snippet: str
    engines: tuple[str, ...]
    rank: int


@dataclass(frozen=True, slots=True)
class SearchResponse:
    """Normalised SearXNG payload.

    ``answers`` is separate from organic ``results``; callers that only want
    links can read ``response.results``.
    """

    results: tuple[SearchResult, ...] = ()
    answers: tuple[str, ...] = ()
    unresponsive_engines: tuple[tuple[str, str], ...] = ()

    # Convenience: ``for result in search(...)`` iterates organic results.
    def __iter__(self):
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)

    def __getitem__(self, index):
        return self.results[index]


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Outcome of one public fetch.

    ``raw_bytes`` is the byte length of the body; ``raw_sha256`` is its digest.
    ``kind`` is ``"ok"`` normally and ``"pdf_unavailable"`` when a PDF could
    not be converted (URL, status, byte count, and hash are still populated).
    ``retrieved_at`` is the time the body was originally retrieved; cache hits
    keep the original time and set ``cache_hit``.
    """

    requested_url: str
    final_url: str
    retrieved_at: str
    http_status: int
    content_type: str
    raw_bytes: int
    raw_sha256: str
    text: str
    title: str
    links: tuple[str, ...]
    redirect_chain: tuple[str, ...]
    cache_hit: bool
    kind: str = "ok"


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

class NetError(Exception):
    """Base class for typed retrieval failures.

    Messages are intentionally generic and never include local filesystem
    paths or matched secret material.
    """

    kind = "net_error"

    def as_dict(self) -> dict[str, str]:
        return {"error": self.kind, "message": str(self)}


class BlockedPrivate(NetError):
    kind = "blocked_private"


class BlockedScheme(NetError):
    kind = "blocked_scheme"


class BlockedPort(NetError):
    kind = "blocked_port"


class BlockedRedirect(NetError):
    kind = "blocked_redirect"


class BlockedInput(NetError):
    kind = "blocked_input"


class TooLarge(NetError):
    kind = "too_large"


class UnsupportedContentType(NetError):
    kind = "unsupported_content_type"


class FetchTimeout(NetError):
    kind = "timeout"


class ConnectionFailed(NetError):
    kind = "connection_error"


class CacheOnly(NetError):
    kind = "cache_only"


class BadResponse(NetError):
    kind = "bad_response"


class HttpError(NetError):
    kind = "http_error"

    def __init__(self, status: int, message: str | None = None) -> None:
        self.status = int(status)
        super().__init__(message or f"HTTP status {self.status}")


# --------------------------------------------------------------------------
# outbound screening
# --------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN[ A-Z0-9]*PRIVATE KEY-----", re.IGNORECASE),
    re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|"
        r"password|passwd)\s*[=:]\s*[^\s&]{4,}",
        re.IGNORECASE,
    ),
)

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\s\"'=(;,])(?:/home|/Users|/etc|/root|/private|/var|"
               r"/opt|/tmp)/", re.IGNORECASE),
    re.compile(r"\b[A-Za-z]:\\+(?:Users|Windows)\\*", re.IGNORECASE),
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEADER_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENGINES_RE = re.compile(r"^[A-Za-z0-9_.\-]+(?:,[A-Za-z0-9_.\-]+)*$")


def _safe_header_value(value: str | None) -> str | None:
    """Keep a server-provided validator only if it is header-safe."""
    if not value or _HEADER_CONTROL_RE.search(value):
        return None
    return value


#: Percent-decoding is repeated at most this many times while screening.
#: Three rounds cover double- and triple-encoded payloads without allowing an
#: adversarial string to make screening loop.
_MAX_DECODE_ROUNDS = 3


def _percent_variants(text: str, *, plus_as_space: bool = False) -> list[str]:
    """Return ``text`` plus its repeatedly percent-decoded forms.

    ``plus_as_space`` additionally applies form-style ``+`` -> space
    normalisation, as used for query strings.  Decoding stops as soon as a
    round makes no change.
    """
    variants = [text]
    current = text
    for _ in range(_MAX_DECODE_ROUNDS):
        try:
            decoded = (urllib.parse.unquote_plus(current) if plus_as_space
                       else urllib.parse.unquote(current))
        except (ValueError, UnicodeDecodeError):
            break
        if decoded == current:
            break
        variants.append(decoded)
        current = decoded
    return variants


def _screening_variants(text: str) -> list[str]:
    """All plain and query-style decoding variants used for screening."""
    variants = _percent_variants(text)
    variants.extend(_percent_variants(text, plus_as_space=True))
    return variants


def _contains_secret(text: str) -> bool:
    return any(pattern.search(candidate)
               for candidate in _screening_variants(text)
               for pattern in _SECRET_PATTERNS)


def _contains_local_path(text: str) -> bool:
    for candidate in _screening_variants(text):
        # Decoded encoded slashes can produce ``//home``; collapse runs of
        # slashes so the boundary patterns still recognise the path.
        candidate = re.sub(r"/{2,}", "/", candidate)
        if any(pattern.search(candidate)
               for pattern in _LOCAL_PATH_PATTERNS):
            return True
    return False


def _path_is_local(path: str) -> bool:
    """True if any decoded form of a URL path is an absolute local path."""
    for variant in _percent_variants(path):
        variant = re.sub(r"/{2,}", "/", variant)
        if re.match(r"^/(?:home|Users|etc|root|private|var|opt|tmp)(?:/|$)",
                    variant, re.IGNORECASE):
            return True
    return False


def screen_query(query: str, policy: HttpPolicy) -> str:
    """Validate a search query or raise :class:`BlockedInput`.

    Rejects empty/oversized queries, control characters, credential-like
    material, and absolute local filesystem paths.  The offending text is
    never echoed in the error.
    """
    if not isinstance(query, str):
        raise BlockedInput("query must be text")
    query = query.strip()
    if not query:
        raise BlockedInput("query is empty")
    if len(query) > policy.max_query_chars:
        raise BlockedInput("query exceeds the configured length cap")
    if _CONTROL_RE.search(query):
        raise BlockedInput("query contains control characters")
    if _contains_secret(query):
        raise BlockedInput("query contains credential-like material")
    if _contains_local_path(query):
        raise BlockedInput("query contains an absolute local path")
    return query


def screen_url(url: str, policy: HttpPolicy) -> str:
    """Validate an outbound URL or raise a typed :class:`NetError`."""
    if not isinstance(url, str):
        raise BlockedInput("URL must be text")
    url = url.strip()
    if not url:
        raise BlockedInput("URL is empty")
    if _CONTROL_RE.search(url):
        raise BlockedInput("URL contains control characters")
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise BlockedScheme("only http and https URLs are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise BlockedInput("URL must not contain userinfo")
    if not parsed.hostname:
        raise BlockedInput("URL has no host")
    if _contains_secret(url):
        raise BlockedInput("URL contains credential-like material")
    if _contains_local_path(url):
        raise BlockedInput("URL contains an absolute local path")
    # A URL path such as ``/home/alice`` is preceded by the host, so the
    # generic boundary regex above cannot see it; check every decoded form of
    # the path directly (double/triple percent-encoding included).
    if _path_is_local(parsed.path):
        raise BlockedInput("URL contains an absolute local path")
    return url


# --------------------------------------------------------------------------
# address validation
# --------------------------------------------------------------------------

def _public_ip(addr: str) -> bool:
    """True only for globally routable unicast addresses.

    IPv4-mapped IPv6 addresses are evaluated against their embedded IPv4
    address so ``::ffff:127.0.0.1`` cannot slip past loopback checks.
    """
    try:
        ip = ipaddress.ip_address(str(addr).split("%")[0])
    except ValueError:
        return False
    candidates = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)
    for candidate in candidates:
        if (candidate.is_private or candidate.is_loopback
                or candidate.is_link_local or candidate.is_multicast
                or candidate.is_reserved or candidate.is_unspecified):
            return False
        if not candidate.is_global:
            return False
    return True


# Public indirection so tests (and future call sites) can substitute a
# resolver policy without touching the socket code.  Production uses the
# strict implementation above.
_is_public_address: Callable[[str], bool] = _public_ip


def _resolve_addresses(host: str, port: int) -> list[str]:
    """Resolve ``host`` once and return unique numeric addresses."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for _family, _type, _proto, _canonname, sockaddr in infos:
        addr = str(sockaddr[0]).split("%")[0]
        if addr not in addresses:
            addresses.append(addr)
    return addresses


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _canonical_origin(value: str) -> str:
    parsed = urllib.parse.urlsplit(str(value).strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("origin must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("origin must not contain userinfo")
    host = parsed.hostname
    if not host:
        raise ValueError("origin has no host")
    if parsed.path not in ("", "/"):
        raise ValueError("origin must not contain a path")
    if parsed.query or parsed.fragment:
        raise ValueError("origin must not contain a query or fragment")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("origin has an invalid port") from None
    if port is None:
        port = _default_port(scheme)
    host = host.lower().rstrip(".")
    netloc = f"[{host}]" if ":" in host else host
    if port != _default_port(scheme):
        netloc = f"{netloc}:{port}"
    return f"{scheme}://{netloc}"


def _origin_tuple(value: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(value)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port
    if port is None:
        port = _default_port(scheme)
    return scheme, host, int(port)


def _is_searxng_origin(parsed: urllib.parse.SplitResult,
                       policy: HttpPolicy) -> bool:
    """True for the exact configured SearXNG origin (any path)."""
    if not policy.searxng_origin:
        return False
    origin_scheme, origin_host, origin_port = _origin_tuple(policy.searxng_origin)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None:
        port = _default_port(scheme)
    return (scheme == origin_scheme and host == origin_host
            and int(port) == origin_port)


def _is_searxng_endpoint(parsed: urllib.parse.SplitResult,
                         policy: HttpPolicy) -> bool:
    """True for the exact configured SearXNG origin and ``/search`` path."""
    path = parsed.path or "/"
    return _is_searxng_origin(parsed, policy) and path == "/search"


def _validate_target(url: str, policy: HttpPolicy, *,
                     allow_searxng: bool = True
                     ) -> tuple[urllib.parse.SplitResult, int, str]:
    """Validate scheme/host/port/DNS and return ``(parts, port, pinned_ip)``.

    Every resolved address must be public unless this URL is the exact
    SearXNG endpoint.  The returned address is the one the caller must
    connect to; it is checked again immediately before connecting.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise BlockedScheme("only http and https URLs are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise BlockedInput("URL must not contain userinfo")
    host = parsed.hostname
    if not host:
        raise BlockedInput("URL has no host")
    try:
        port = parsed.port
    except ValueError:
        raise BlockedPort("URL has an invalid port") from None
    if port is None:
        port = _default_port(scheme)
    searxng = allow_searxng and _is_searxng_endpoint(parsed, policy)
    if port not in _ALLOWED_PORTS and not searxng:
        raise BlockedPort("port is not on the allowlist")
    try:
        addresses = _resolve_addresses(host, port)
    except OSError as exc:
        raise ConnectionFailed(
            f"name resolution failed ({type(exc).__name__})") from None
    if not addresses:
        raise ConnectionFailed("host did not resolve to an address")
    if not searxng:
        for address in addresses:
            if not _is_public_address(address):
                raise BlockedPrivate("host resolves to a non-public address")
    return parsed, int(port), addresses[0]


# --------------------------------------------------------------------------
# rate limiting
# --------------------------------------------------------------------------

_rate_state_lock = threading.Lock()
_rate_last: dict[str, float] = {}
_rate_locks: dict[str, threading.Lock] = {}


def _rate_limit(host: str, policy: HttpPolicy) -> None:
    interval = policy.per_domain_min_interval_s
    if interval <= 0:
        return
    key = host.lower().rstrip(".")
    with _rate_state_lock:
        lock = _rate_locks.setdefault(key, threading.Lock())
    with lock:
        with _rate_state_lock:
            last = _rate_last.get(key)
        now = time.monotonic()
        if last is not None:
            wait = interval - (now - last)
            if wait > 0:
                time.sleep(wait)
        with _rate_state_lock:
            _rate_last[key] = time.monotonic()


# --------------------------------------------------------------------------
# bounded TTL + LRU cache
# --------------------------------------------------------------------------

@dataclass(slots=True)
class _CacheEntry:
    payload: Any
    cost: int
    expires_at: float
    etag: str | None = None
    last_modified: str | None = None


class _Cache:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: "OrderedDict[tuple[Any, ...], _CacheEntry]" = OrderedDict()
        self._bytes = 0

    def get(self, key: tuple[Any, ...]) -> _CacheEntry | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is not None:
                self._data.move_to_end(key)
            return entry

    def put(self, key: tuple[Any, ...], entry: _CacheEntry,
            budget: int) -> None:
        with self._lock:
            previous = self._data.pop(key, None)
            if previous is not None:
                self._bytes -= previous.cost
            if budget <= 0 or entry.cost > budget:
                return
            self._data[key] = entry
            self._bytes += entry.cost
            while self._bytes > budget and self._data:
                _old_key, old = self._data.popitem(last=False)
                self._bytes -= old.cost

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._bytes = 0

    def info(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._data), "bytes": self._bytes}


_CACHE = _Cache()


def clear_cache() -> None:
    """Clear cached payloads and rate-limit bookkeeping (for tests)."""
    _CACHE.clear()
    with _rate_state_lock:
        _rate_last.clear()


def cache_info() -> dict[str, int]:
    """Return ``{"entries": n, "bytes": n}`` for diagnostics and tests."""
    return _CACHE.info()


# --------------------------------------------------------------------------
# canonicalisation
# --------------------------------------------------------------------------

def canonical_url(url: str) -> str:
    """Canonical cache key form: lowercase scheme/host, no fragment/default port."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not host:
        return url
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _default_port(scheme):
        netloc = f"{netloc}:{port}"
    return urllib.parse.urlunsplit(
        (scheme, netloc, parsed.path or "/", parsed.query, ""))


# --------------------------------------------------------------------------
# HTTP client (raw sockets; environment proxies are never consulted)
# --------------------------------------------------------------------------

def _host_header(host: str, port: int, scheme: str) -> str:
    host = host.lower().rstrip(".")
    display = f"[{host}]" if ":" in host else host
    if port != _default_port(scheme):
        return f"{display}:{port}"
    return display


def _request_target(parsed: urllib.parse.SplitResult) -> str:
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    # Percent-encode anything outside the RFC 3986 safe set, which also
    # prevents request-line injection through path/query.
    return urllib.parse.quote(target, safe="/?=&%:@!$'()*+,;~-._")


def _read_capped(response: http.client.HTTPResponse, cap: int) -> bytes:
    length = response.getheader("Content-Length")
    if length:
        try:
            if int(length) > cap:
                raise TooLarge("response exceeds the raw byte cap")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = cap + 1 - total
        if remaining <= 0:
            raise TooLarge("response exceeds the raw byte cap")
        chunk = response.read(min(65536, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise TooLarge("response exceeds the raw byte cap")
        chunks.append(chunk)
    return b"".join(chunks)


def _perform_request(parsed: urllib.parse.SplitResult, port: int, pinned: str,
                     policy: HttpPolicy, extra_headers: Mapping[str, str]
                     ) -> tuple[int, dict[str, str], bytes]:
    """Open one connection to the pinned address and return status/headers/body."""
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    conn: http.client.HTTPConnection | None = None
    sock: socket.socket | None = None
    try:
        # Connection is made to the already-validated numeric address.
        sock = socket.create_connection(
            (pinned, port), timeout=policy.connect_timeout)
        sock.settimeout(policy.read_timeout)
        if scheme == "https":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=host)
            sock.settimeout(policy.read_timeout)
        conn = http.client.HTTPConnection(host, port,
                                          timeout=policy.read_timeout)
        conn.sock = sock
        conn.putrequest("GET", _request_target(parsed), skip_host=True,
                        skip_accept_encoding=True)
        conn.putheader("Host", _host_header(host, port, scheme))
        conn.putheader("User-Agent", policy.user_agent)
        conn.putheader("Accept", "*/*")
        conn.putheader("Connection", "close")
        for name, value in extra_headers.items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        status = int(response.status)
        headers = {key.lower(): value for key, value in response.getheaders()}
        raw = b""
        if 200 <= status < 300:
            raw = _read_capped(response, policy.max_raw_bytes)
        return status, headers, raw
    except (TimeoutError, socket.timeout):
        raise FetchTimeout("request timed out") from None
    except ssl.SSLError:
        raise ConnectionFailed("TLS handshake failed") from None
    except (http.client.HTTPException, OSError, ValueError, UnicodeError) as exc:
        raise ConnectionFailed(
            f"connection failed ({type(exc).__name__})") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        elif sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _parse_retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def _request_with_retries(parsed: urllib.parse.SplitResult, port: int,
                          pinned: str, policy: HttpPolicy,
                          extra_headers: Mapping[str, str]
                          ) -> tuple[int, dict[str, str], bytes]:
    """Issue a request, retrying at most once on 429/503 after a bounded wait."""
    retries_left = 1
    while True:
        status, headers, raw = _perform_request(
            parsed, port, pinned, policy, extra_headers)
        if status in (429, 503) and retries_left > 0:
            retries_left -= 1
            delay = _parse_retry_after(headers.get("retry-after"))
            delay = min(delay, max(0.0, policy.max_retry_after_s))
            if delay > 0:
                time.sleep(delay)
            continue
        return status, headers, raw


# --------------------------------------------------------------------------
# decoding / extraction
# --------------------------------------------------------------------------

def _base_content_type(value: str | None) -> str:
    if not value:
        return ""
    return value.split(";")[0].strip().lower()


def _header_charset(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"charset\s*=\s*\"?([A-Za-z0-9._:\-]+)\"?", value,
                      re.IGNORECASE)
    return match.group(1) if match else None


def _decode_body(raw: bytes, content_type_header: str | None) -> str:
    charset = _header_charset(content_type_header)
    if not charset:
        if raw.startswith(codecs.BOM_UTF8):
            charset = "utf-8-sig"
        elif raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(
                codecs.BOM_UTF16_BE):
            charset = "utf-16"
        else:
            head = raw[:4096]
            match = re.search(
                rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9._:\-]+)",
                head, re.IGNORECASE)
            if match:
                charset = match.group(1).decode("ascii", "ignore")
    if charset:
        try:
            codecs.lookup(charset)
        except LookupError:
            charset = None
    return raw.decode(charset or "utf-8", "replace")


def _truncate_bytes(text: str, cap: int) -> str:
    if cap <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= cap:
        return text
    return encoded[:cap].decode("utf-8", "ignore")


class _HtmlExtractor(html.parser.HTMLParser):
    """Extract main text, the document title, and absolute http(s) links."""

    SKIP = frozenset({
        "script", "style", "noscript", "svg", "nav", "header", "footer",
        "aside", "form", "template", "head",
    })
    BLOCK = frozenset({
        "p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5",
        "h6", "tr", "td", "th", "section", "article", "main", "blockquote",
        "pre", "table", "hr",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.raw_links: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in self.SKIP:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "a":
            for name, value in attrs:
                if name.lower() == "href" and value:
                    self.raw_links.append(value)
                    break
            self.parts.append(" ")
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in self.SKIP:
            if self._skip:
                self._skip -= 1
            return
        if self._skip:
            return
        if tag == "a":
            self.parts.append(" ")
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip:
            return
        self.parts.append(data)

    def title(self) -> str:
        return " ".join("".join(self.title_parts).split())

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _normalise_text(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _literal_ip_is_public(host: str) -> bool:
    """Literal-IP public check used by link extraction (not patchable)."""
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return True
    return _public_ip(str(ip))


def _is_local_name(host: str) -> bool:
    name = host.lower().rstrip(".")
    return (name == "localhost" or name.endswith(".localhost")
            or name.endswith(".local") or name.endswith(".internal")
            or name.endswith(".home.arpa") or name == "")


def _extract_links(base_url: str, raw_links: Iterable[str],
                   max_links: int) -> list[str]:
    seen: set[str] = set()
    links: list[str] = []
    for href in raw_links:
        href = str(href).strip()
        if not href:
            continue
        absolute = urllib.parse.urljoin(base_url, href)
        parsed = urllib.parse.urlsplit(absolute)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        if parsed.username is not None or parsed.password is not None:
            continue
        host = parsed.hostname
        if not host or _is_local_name(host):
            continue
        if not _literal_ip_is_public(host):
            continue
        canonical = canonical_url(absolute)
        if canonical in seen:
            continue
        seen.add(canonical)
        links.append(canonical)
        if len(links) >= max_links:
            break
    return links


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def _kill_process(proc: subprocess.Popen) -> None:
    """Best-effort kill and reap of a child process."""
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=1.0)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _extract_pdf(raw: bytes, policy: HttpPolicy) -> tuple[str, bool]:
    """Return ``(text, ok)``; ``ok`` is False when extraction fails.

    ``pdftotext`` is spawned with a fixed argv (``- -``), no shell, and its
    output is streamed rather than buffered: at most ``max_text_bytes + 1``
    bytes are read, after which the child is killed.  This keeps a crafted
    PDF from exhausting harness memory.  Input is capped at
    ``max_pdf_bytes`` and the whole operation is bounded by
    ``pdf_timeout_s``.
    """
    try:
        executable = shutil.which("pdftotext")
    except (OSError, AttributeError):
        executable = None
    if not executable:
        return "", False
    cap = max(0, int(policy.max_text_bytes))
    data = raw[:max(0, int(policy.max_pdf_bytes))]
    try:
        proc = subprocess.Popen(
            [executable, "-", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "", False

    collected = bytearray()
    exceeded = threading.Event()

    def feed() -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.write(data)
                proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def drain() -> None:
        try:
            while proc.stdout is not None:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                room = cap + 1 - len(collected)
                if room > 0:
                    collected.extend(chunk[:room])
                if len(collected) > cap:
                    exceeded.set()
                    break
        except (OSError, ValueError):
            pass

    feeder = threading.Thread(target=feed, daemon=True)
    reader = threading.Thread(target=drain, daemon=True)
    deadline = time.monotonic() + max(0.0, float(policy.pdf_timeout_s))
    feeder.start()
    reader.start()

    timed_out = False
    try:
        reader.join(max(0.0, deadline - time.monotonic()))
        if reader.is_alive():
            timed_out = True
        if timed_out or exceeded.is_set():
            _kill_process(proc)
        else:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _kill_process(proc)
                timed_out = True
    finally:
        if proc.returncode is None:
            _kill_process(proc)
        feeder.join(timeout=0.5)
        reader.join(timeout=0.5)
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    if timed_out:
        return "", False
    if exceeded.is_set():
        text = collected[:cap].decode("utf-8", "replace")
        return _truncate_bytes(_normalise_text(text), cap), True
    if proc.returncode != 0:
        return "", False
    text = collected.decode("utf-8", "replace")
    return _truncate_bytes(_normalise_text(text), cap), True


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

def _engine_names(item: Mapping[str, Any]) -> tuple[str, ...]:
    names: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            if value and value not in names:
                names.append(value)
        elif isinstance(value, Mapping):
            for key, present in value.items():
                if present:
                    add(str(key))
        elif isinstance(value, (list, tuple)):
            for entry in value:
                add(entry)

    add(item.get("engines"))
    add(item.get("engine"))
    return tuple(names)


def _normalise_answers(value: Any) -> list[str]:
    answers: list[str] = []

    def add(entry: Any) -> None:
        if isinstance(entry, str):
            text = " ".join(entry.split())
            if text:
                answers.append(text)
        elif isinstance(entry, Mapping):
            for key in ("answer", "text", "snippet"):
                if key in entry:
                    add(entry[key])
                    return
        elif isinstance(entry, (list, tuple)):
            for item in entry:
                add(item)

    add(value)
    return answers[:20]


def _normalise_unresponsive(value: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def add(entry: Any) -> None:
        if isinstance(entry, str):
            out.append((entry, "unresponsive"))
        elif isinstance(entry, Mapping):
            engine = entry.get("engine") or entry.get("name")
            error = entry.get("error") or entry.get("message")
            if engine is not None:
                out.append((str(engine), str(error or "unresponsive")))
            else:
                for key, detail in entry.items():
                    out.append((str(key), str(detail)))
        elif isinstance(entry, (list, tuple)) and entry:
            engine = str(entry[0])
            error = str(entry[1]) if len(entry) > 1 else "unresponsive"
            out.append((engine, error))

    if isinstance(value, Mapping):
        for engine, error in value.items():
            out.append((str(engine), str(error)))
    elif isinstance(value, (list, tuple)):
        for entry in value:
            add(entry)
    else:
        add(value)
    return out[:50]


def _parse_search_payload(payload: Any,
                          max_results: int) -> SearchResponse:
    if not isinstance(payload, Mapping):
        raise BadResponse("search response was not a JSON object")
    raw_results = payload.get("results")
    if not isinstance(raw_results, (list, tuple)):
        raw_results = []
    results: list[SearchResult] = []
    rank = 0
    for item in raw_results:
        if not isinstance(item, Mapping):
            continue
        url = item.get("url") or item.get("link") or ""
        if not isinstance(url, str):
            continue
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        rank += 1
        title = " ".join(str(item.get("title") or "").split())
        snippet = " ".join(str(item.get("content")
                               or item.get("snippet") or "").split())
        results.append(SearchResult(
            url=url, title=title, snippet=snippet,
            engines=_engine_names(item), rank=rank))
        if len(results) >= max_results:
            break
    return SearchResponse(
        results=tuple(results),
        answers=tuple(_normalise_answers(payload.get("answers"))),
        unresponsive_engines=tuple(
            _normalise_unresponsive(payload.get("unresponsive_engines"))),
    )


def _search_cache_cost(response: SearchResponse) -> int:
    cost = 128
    for result in response.results:
        cost += (len(result.url) + len(result.title) + len(result.snippet)
                 + sum(len(name) for name in result.engines) + 32)
    cost += sum(len(answer) + 8 for answer in response.answers)
    return cost


def search(query: str, policy: HttpPolicy, *,
           engines: str | None = None) -> SearchResponse:
    """Search the configured SearXNG endpoint and return structured results.

    ``engines`` is an optional comma-separated engine filter; it participates
    in the cache key.  The endpoint's exact origin may be private/LAN, but no
    other private host is reachable.  Redirects are never followed.
    """
    if not policy.searxng_origin:
        raise BlockedInput("SearXNG is not configured")
    cleaned = screen_query(query, policy)
    engine_filter: str | None = None
    if engines:
        engine_filter = str(engines).strip()
        if not _ENGINES_RE.fullmatch(engine_filter):
            raise BlockedInput("engines must be a comma-separated name list")
        if len(engine_filter) > policy.max_query_chars:
            raise BlockedInput("engines exceeds the configured length cap")
        if _contains_secret(engine_filter):
            raise BlockedInput("engines contains credential-like material")

    params: dict[str, str] = {
        "q": cleaned,
        "format": "json",
        "safesearch": str(policy.safesearch),
    }
    if engine_filter:
        params["engines"] = engine_filter
    url = f"{policy.searxng_origin}/search?{urllib.parse.urlencode(params)}"

    key = ("search", policy.searxng_origin, cleaned, engine_filter or "",
           policy.max_search_results, policy.safesearch)
    entry = _CACHE.get(key)
    now = time.monotonic()
    if entry is not None and entry.expires_at > now:
        return entry.payload
    if policy.cache_only:
        raise CacheOnly("no fresh cached search result and cache_only is set")

    parsed, port, pinned = _validate_target(url, policy, allow_searxng=True)
    _rate_limit(parsed.hostname or "", policy)
    status, headers, raw = _request_with_retries(
        parsed, port, pinned, policy, {})
    if status in _REDIRECT_STATUSES:
        raise BlockedRedirect("SearXNG endpoint returned a redirect")
    if not 200 <= status < 300:
        raise HttpError(status)
    content_type = _base_content_type(headers.get("content-type"))
    if content_type != "application/json":
        raise UnsupportedContentType(
            f"SearXNG returned unsupported content type {content_type!r}")
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise BadResponse("SearXNG response was not valid JSON") from None
    response = _parse_search_payload(payload, policy.max_search_results)
    cost = _search_cache_cost(response)
    _CACHE.put(key, _CacheEntry(
        payload=response, cost=cost,
        expires_at=time.monotonic() + policy.cache_ttl_s),
        policy.cache_max_bytes)
    return response


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------

def _result_cost(result: RetrievalResult) -> int:
    return (len(result.text.encode("utf-8")) + len(result.title.encode("utf-8"))
            + len(result.final_url) + len(result.requested_url) + 256)


def _build_result(requested_url: str, final_url: str, status: int,
                  content_type: str, raw: bytes, text: str, title: str,
                  links: Iterable[str], redirect_chain: Iterable[str],
                  *, kind: str = "ok") -> RetrievalResult:
    return RetrievalResult(
        requested_url=requested_url,
        final_url=final_url,
        retrieved_at=datetime.now(UTC).isoformat(
            timespec="seconds").replace("+00:00", "Z"),
        http_status=status,
        content_type=content_type,
        raw_bytes=len(raw),
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        text=text,
        title=title,
        links=tuple(links),
        redirect_chain=tuple(redirect_chain),
        cache_hit=False,
        kind=kind,
    )


def _decode_and_extract(raw: bytes, content_type_header: str | None,
                        policy: HttpPolicy, final_url: str
                        ) -> tuple[str, str, list[str], bool]:
    """Return ``(text, title, links, pdf_ok)`` for one successful response."""
    content_type = _base_content_type(content_type_header)
    decoded = _decode_body(raw, content_type_header)
    if content_type == "text/html":
        extractor = _HtmlExtractor()
        try:
            extractor.feed(decoded)
            extractor.close()
            text = extractor.text()
            title = extractor.title()
            links = _extract_links(final_url, extractor.raw_links,
                                   policy.max_links)
        except Exception:  # HTMLParser is lenient; never crash on bad markup.
            text = _normalise_text(decoded)
            title = ""
            links = []
        return _truncate_bytes(text, policy.max_text_bytes), title, links, True
    if content_type == "application/pdf":
        text, ok = _extract_pdf(raw, policy)
        return text, "", [], ok
    return _truncate_bytes(decoded, policy.max_text_bytes), "", [], True


def fetch(url: str, policy: HttpPolicy) -> RetrievalResult:
    """Fetch one public http(s) URL.

    Raises a typed :class:`NetError` subclass on refusal or failure.  Redirect
    targets are screened and validated before every hop.  The final result's
    ``redirect_chain`` lists the URLs visited before the final response.

    The configured SearXNG origin is refused outright, for every path: it is
    reachable only through :func:`search`, which applies query screening and
    honours ``web.search_enabled`` at a higher layer.
    """
    requested_url = screen_url(url, policy)
    if _is_searxng_origin(urllib.parse.urlsplit(requested_url), policy):
        raise BlockedInput(
            "the configured SearXNG origin is reserved for search()")
    current = requested_url
    redirect_chain: list[str] = []
    key = ("url", canonical_url(requested_url))

    entry = _CACHE.get(key)
    now = time.monotonic()
    if entry is not None and entry.expires_at > now:
        return replace(entry.payload, cache_hit=True)
    if policy.cache_only:
        raise CacheOnly("no fresh cached response and cache_only is set")

    validators = entry
    hop = 0
    while True:
        # A redirect may not lead back to the reserved SearXNG origin either.
        if _is_searxng_origin(urllib.parse.urlsplit(current), policy):
            raise BlockedInput(
                "the configured SearXNG origin is reserved for search()")
        parsed, port, pinned = _validate_target(current, policy,
                                                allow_searxng=False)
        # Re-check the pinned literal immediately before connecting.
        if not _is_public_address(pinned):
            raise BlockedPrivate("validated address is no longer public")
        extra: dict[str, str] = {}
        if hop == 0 and validators is not None:
            if validators.etag:
                extra["If-None-Match"] = validators.etag
            if validators.last_modified:
                extra["If-Modified-Since"] = validators.last_modified
        _rate_limit(parsed.hostname or "", policy)
        status, headers, raw = _request_with_retries(
            parsed, port, pinned, policy, extra)

        if status in _REDIRECT_STATUSES:
            if _is_searxng_endpoint(parsed, policy):
                raise BlockedRedirect(
                    "refusing to follow a redirect from the SearXNG endpoint")
            if len(redirect_chain) >= policy.max_redirects:
                raise BlockedRedirect("too many redirects")
            location = headers.get("location")
            if not location:
                raise BlockedRedirect("redirect response without Location")
            redirect_chain.append(current)
            target = urllib.parse.urljoin(current, location)
            current = screen_url(target, policy)
            hop += 1
            continue

        if status == 304:
            if validators is None:
                raise BadResponse("unexpected 304 response")
            refreshed = _CacheEntry(
                payload=validators.payload,
                cost=validators.cost,
                expires_at=time.monotonic() + policy.cache_ttl_s,
                etag=validators.etag,
                last_modified=validators.last_modified,
            )
            _CACHE.put(key, refreshed, policy.cache_max_bytes)
            return replace(validators.payload, cache_hit=True)

        if not 200 <= status < 300:
            raise HttpError(status)

        content_type_header = headers.get("content-type")
        content_type = _base_content_type(content_type_header)
        if content_type not in policy.allowed_content_types:
            raise UnsupportedContentType(
                f"unsupported content type {content_type!r}")

        text, title, links, pdf_ok = _decode_and_extract(
            raw, content_type_header, policy, current)
        kind = "ok" if pdf_ok else "pdf_unavailable"
        result = _build_result(
            requested_url, current, status, content_type, raw, text, title,
            links, redirect_chain, kind=kind)
        _CACHE.put(key, _CacheEntry(
            payload=result,
            cost=_result_cost(result),
            expires_at=time.monotonic() + policy.cache_ttl_s,
            etag=_safe_header_value(headers.get("etag")),
            last_modified=_safe_header_value(headers.get("last-modified")),
        ), policy.cache_max_bytes)
        return result
