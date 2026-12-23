"""Tests for :mod:`gochujang.net`.

Everything runs against local in-process ``ThreadingHTTPServer`` fixtures on
ephemeral loopback ports; no external network is used.  Fetch tests install a
deliberately narrow test seam (loopback is treated as public and the fixture
port is added to the allowlist).  The production defaults remain strict and
the SearXNG LAN exception is exercised without any seam.
"""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import net


# --------------------------------------------------------------------------
# local fixture server
# --------------------------------------------------------------------------

class _Request:
    __slots__ = ("path", "headers")

    def __init__(self, path: str, headers: dict[str, str]):
        self.path = path
        self.headers = headers

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class _Response:
    def __init__(self, status: int = 200, body: bytes = b"",
                 headers: dict[str, str] | None = None, *,
                 delay: float = 0.0, content_length: bool = True):
        self.status = status
        self.body = body
        self.headers = dict(headers or {})
        self.delay = delay
        self.content_length = content_length


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # keep test output clean
        return

    def do_GET(self) -> None:  # noqa: N802
        server: "_TestServer" = self.server._net_server  # type: ignore[attr-defined]
        request = _Request(
            self.path,
            {key.lower(): value for key, value in self.headers.items()},
        )
        server.requests.append((time.monotonic(), request))
        try:
            response = server.responder(request)
        except Exception:  # pragma: no cover - surfaces as a 500 response
            response = _Response(500, b"responder failure",
                                 {"Content-Type": "text/plain"})
        if response.delay:
            time.sleep(response.delay)
        try:
            self.send_response(response.status)
            for name, value in response.headers.items():
                self.send_header(name, value)
            if response.status in (204, 304):
                self.send_header("Connection", "close")
                self.close_connection = True
            elif response.content_length:
                self.send_header("Content-Length", str(len(response.body)))
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if response.body:
                self.wfile.write(response.body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class _TestServer:
    def __init__(self, responder):
        self.responder = responder
        self.requests: list[tuple[float, _Request]] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd._net_server = self  # type: ignore[attr-defined]
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    @property
    def paths(self) -> list[str]:
        return [urlsplit(request.path).path for _when, request in self.requests]

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(2)


def _text(body: bytes, content_type: str = "text/plain; charset=utf-8",
          status: int = 200) -> _Response:
    return _Response(status, body, {"Content-Type": content_type})


def _html(body: str, status: int = 200) -> _Response:
    return _Response(status, body.encode("utf-8"),
                     {"Content-Type": "text/html; charset=utf-8"})


def _search_response(payload: object) -> _Response:
    return _Response(200, json.dumps(payload).encode("utf-8"),
                     {"Content-Type": "application/json; charset=utf-8"})


class _NetTestCase(unittest.TestCase):
    def setUp(self) -> None:
        net.clear_cache()

    def start_server(self, responder) -> _TestServer:
        server = _TestServer(responder)
        self.addCleanup(server.stop)
        return server

    def policy(self, server: _TestServer | None = None, *,
               searxng: bool = False,
               **overrides: object) -> net.HttpPolicy:
        values: dict[str, object] = {
            "connect_timeout": 1.0,
            "read_timeout": 1.0,
            "per_domain_min_interval_s": 0.0,
            "cache_ttl_s": 0.0,
            "max_retry_after_s": 1.0,
        }
        # Fetch tests use the fixture server as an ordinary public target, so
        # the fixture origin must not double as the reserved SearXNG origin.
        if server is not None and searxng:
            values["searxng_origin"] = server.origin
        values.update(overrides)
        return net.HttpPolicy(**values)  # type: ignore[arg-type]

    def screening_policy(self) -> net.HttpPolicy:
        """Policy with a configured SearXNG origin that is never contacted.

        Query screening runs before any socket work, so tests can exercise it
        without a fixture server.
        """
        return self.policy(searxng_origin="http://172.16.5.2:8080")

    def allow_local(self, server: _TestServer) -> None:
        """Narrow test seam: loopback is public and this port is allowed."""
        original = net._is_public_address

        def public(address: str) -> bool:
            try:
                ip = ipaddress.ip_address(str(address).split("%")[0])
            except ValueError:
                return False
            return ip.is_loopback or original(address)

        ports = mock.patch.object(
            net, "_ALLOWED_PORTS", frozenset({80, 443, server.port}))
        predicate = mock.patch.object(net, "_is_public_address", public)
        ports.start()
        self.addCleanup(ports.stop)
        predicate.start()
        self.addCleanup(predicate.stop)


# --------------------------------------------------------------------------
# search parsing
# --------------------------------------------------------------------------

class SearchParsingTests(_NetTestCase):
    def test_search_parses_results_answers_and_unresponsive_shapes(self):
        payload = {
            "query": "anything",
            "results": [
                {"url": "https://a.example/one", "title": "First",
                 "content": "  first   snippet  ",
                 "engines": ["google", "bing"]},
                {"url": "https://b.example/two", "title": "Second",
                 "snippet": "second snippet", "engine": "duckduckgo"},
                {"url": "not-a-url", "title": "broken"},
                {"url": "mailto:x@example.com", "title": "mail"},
                {"url": "https://c.example/three", "title": "Third",
                 "engine": "x", "engines": ["y", "x"]},
            ],
            "answers": [
                "answer one",
                {"answer": "answer two", "url": "https://answers.example/"},
            ],
            "unresponsive_engines": [
                ["google", "timeout"], "bing",
                {"engine": "brave", "error": "blocked"},
            ],
        }
        server = self.start_server(lambda _request: _search_response(payload))
        response = net.search("anything", self.policy(server, searxng=True))

        self.assertEqual(len(response.results), 3)
        first, second, third = response.results
        self.assertEqual(first.url, "https://a.example/one")
        self.assertEqual(first.title, "First")
        self.assertEqual(first.snippet, "first snippet")
        self.assertEqual(first.engines, ("google", "bing"))
        self.assertEqual(first.rank, 1)
        self.assertEqual(second.engines, ("duckduckgo",))
        self.assertEqual(second.rank, 2)
        self.assertEqual(third.engines, ("y", "x"))
        self.assertEqual(third.rank, 3)
        self.assertEqual(response.answers, ("answer one", "answer two"))
        self.assertEqual(response.unresponsive_engines, (
            ("google", "timeout"),
            ("bing", "unresponsive"),
            ("brave", "blocked"),
        ))
        self.assertEqual(len(server.requests), 1)
        query = parse_qs(urlsplit(server.requests[0][1].path).query)
        self.assertEqual(query["q"], ["anything"])
        self.assertEqual(query["format"], ["json"])

    def test_search_tolerates_malformed_collections(self):
        payload = {
            "results": {"unexpected": "shape"},
            "answers": {"answer": "forty two"},
            "unresponsive_engines": {"google": "timeout"},
        }
        server = self.start_server(lambda _request: _search_response(payload))
        response = net.search("question", self.policy(server, searxng=True))
        self.assertEqual(response.results, ())
        self.assertEqual(response.answers, ("forty two",))
        self.assertEqual(response.unresponsive_engines,
                         (("google", "timeout"),))

    def test_search_rejects_non_object_payload(self):
        server = self.start_server(lambda _request: _search_response([]))
        with self.assertRaises(net.BadResponse):
            net.search("question", self.policy(server, searxng=True))

    def test_search_refuses_redirect_without_following(self):
        def responder(_request):
            return _Response(302, b"", {"Location": "/elsewhere"})

        server = self.start_server(responder)
        with self.assertRaises(net.BlockedRedirect):
            net.search("question", self.policy(server, searxng=True))
        self.assertEqual(server.paths, ["/search"])

    def test_search_requires_json_content_type(self):
        server = self.start_server(
            lambda _request: _text(b"<html>no</html>", "text/html"))
        with self.assertRaises(net.UnsupportedContentType):
            net.search("question", self.policy(server, searxng=True))

    def test_search_cache_key_separates_query_and_engines(self):
        server = self.start_server(
            lambda _request: _search_response({"results": []}))
        policy = self.policy(server, searxng=True, cache_ttl_s=60)
        net.search("q", policy)
        net.search("q", policy)
        self.assertEqual(len(server.requests), 1)
        net.search("q", policy, engines="google")
        self.assertEqual(len(server.requests), 2)
        query = parse_qs(urlsplit(server.requests[1][1].path).query)
        self.assertEqual(query["engines"], ["google"])
        net.search("other", policy)
        self.assertEqual(len(server.requests), 3)

    def test_search_sends_safesearch(self):
        server = self.start_server(
            lambda _request: _search_response({"results": []}))
        policy = self.policy(server, searxng=True, safesearch=2)
        net.search("q", policy)
        query = parse_qs(urlsplit(server.requests[0][1].path).query)
        self.assertEqual(query["safesearch"], ["2"])

    def test_search_cache_key_separates_safesearch(self):
        server = self.start_server(
            lambda _request: _search_response({"results": []}))
        net.search("q", self.policy(server, searxng=True, cache_ttl_s=60,
                                    safesearch=1))
        net.search("q", self.policy(server, searxng=True, cache_ttl_s=60,
                                    safesearch=0))
        self.assertEqual(len(server.requests), 2)
        query = parse_qs(urlsplit(server.requests[1][1].path).query)
        self.assertEqual(query["safesearch"], ["0"])

    def test_search_rejects_bad_engine_filter(self):
        server = self.start_server(
            lambda _request: _search_response({"results": []}))
        policy = self.policy(server, searxng=True)
        for engines in ("google, bing", "google;drop", "bad engine"):
            with self.subTest(engines=engines):
                with self.assertRaises(net.BlockedInput):
                    net.search("q", policy, engines=engines)
        self.assertEqual(server.requests, [])


# --------------------------------------------------------------------------
# fetch extraction
# --------------------------------------------------------------------------

class FetchExtractionTests(_NetTestCase):
    def _html_body(self) -> bytes:
        return (
            "<html><head><title> Sample   Title </title>"
            "<style>STYLEMARK</style></head>"
            "<body><header>HEADERMARK</header><nav>NAVMARK</nav>"
            "<h1>Heading</h1><p>Hello    world.</p>"
            "<script>SCRIPTMARK</script>"
            "<p><a href=\"https://example.com/a#frag\">one</a>"
            "<a href=\"https://example.com/a\">dupe</a>"
            "<a href=\"https://example.com/b\">two</a>"
            "<a href=\"/relative\">relative</a>"
            "<a href=\"http://127.0.0.1/private\">private</a>"
            "<a href=\"mailto:x@example.com\">mail</a>"
            "<a href=\"javascript:alert(1)\">js</a></p>"
            "<aside>ASIDEMARK</aside>"
            "<footer>FOOTERMARK</footer></body></html>"
        ).encode("utf-8")

    def test_fetch_html_extracts_text_title_and_links(self):
        body = self._html_body()
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "text/html; charset=utf-8"}))
        self.allow_local(server)
        result = net.fetch(server.url("/page"), self.policy(server))

        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.kind, "ok")
        self.assertEqual(result.content_type, "text/html")
        self.assertEqual(result.title, "Sample Title")
        self.assertIn("Heading", result.text)
        self.assertIn("Hello world.", result.text)
        for marker in ("STYLEMARK", "SCRIPTMARK", "NAVMARK", "HEADERMARK",
                       "FOOTERMARK", "ASIDEMARK"):
            self.assertNotIn(marker, result.text)
        self.assertEqual(result.links, (
            "https://example.com/a", "https://example.com/b"))
        self.assertEqual(result.redirect_chain, ())
        self.assertEqual(result.raw_bytes, len(body))
        self.assertEqual(result.raw_sha256, hashlib.sha256(body).hexdigest())
        self.assertFalse(result.cache_hit)
        self.assertTrue(result.retrieved_at.endswith("Z"))
        datetime.fromisoformat(result.retrieved_at.replace("Z", "+00:00"))

    def test_redirect_chain_is_recorded(self):
        def responder(request):
            path = urlsplit(request.path).path
            if path == "/a":
                return _Response(302, b"", {"Location": "/b"})
            if path == "/b":
                return _Response(307, b"", {"Location": "/c"})
            return _text(b"done")

        server = self.start_server(responder)
        self.allow_local(server)
        result = net.fetch(server.url("/a"), self.policy(server))
        self.assertEqual(result.final_url, server.url("/c"))
        self.assertEqual(result.redirect_chain,
                         (server.url("/a"), server.url("/b")))
        self.assertEqual(result.text, "done")

    def test_redirect_to_private_is_blocked_before_contact(self):
        server_holder: dict[str, _TestServer] = {}

        def responder(request):
            if urlsplit(request.path).path == "/jump":
                target = f"http://10.0.0.1:{server_holder['server'].port}/secret"
                return _Response(302, b"", {"Location": target})
            return _text(b"should not be reached")

        server = self.start_server(responder)
        server_holder["server"] = server
        self.allow_local(server)
        with self.assertRaises(net.BlockedPrivate):
            net.fetch(server.url("/jump"), self.policy(server))
        self.assertEqual(server.paths, ["/jump"])

    def test_too_many_redirects(self):
        def responder(_request):
            return _Response(302, b"", {"Location": "/loop"})

        server = self.start_server(responder)
        self.allow_local(server)
        policy = self.policy(server, max_redirects=2)
        with self.assertRaises(net.BlockedRedirect):
            net.fetch(server.url("/loop"), policy)

    def test_redirect_without_location(self):
        server = self.start_server(lambda _request: _Response(302, b""))
        self.allow_local(server)
        with self.assertRaises(net.BlockedRedirect):
            net.fetch(server.url("/x"), self.policy(server))

    def test_charset_from_header(self):
        body = "café".encode("iso-8859-1")
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "text/plain; charset=iso-8859-1"}))
        self.allow_local(server)
        result = net.fetch(server.url("/latin1"), self.policy(server))
        self.assertEqual(result.text, "café")

    def test_charset_from_bom(self):
        body = b"\xef\xbb\xbfhello"
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "text/plain"}))
        self.allow_local(server)
        result = net.fetch(server.url("/bom"), self.policy(server))
        self.assertEqual(result.text, "hello")

    def test_charset_from_meta_tag(self):
        body = (
            "<html><head><meta charset=\"iso-8859-1\"></head>"
            "<body><p>café</p></body></html>"
        ).encode("iso-8859-1")
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "text/html"}))
        self.allow_local(server)
        result = net.fetch(server.url("/meta"), self.policy(server))
        self.assertIn("café", result.text)

    def test_raw_byte_cap_enforced_without_content_length(self):
        server = self.start_server(lambda _request: _Response(
            200, b"x" * 5000, {"Content-Type": "text/plain"},
            content_length=False))
        self.allow_local(server)
        with self.assertRaises(net.TooLarge):
            net.fetch(server.url("/big"), self.policy(server, max_raw_bytes=100))

    def test_raw_byte_cap_enforced_from_declared_length(self):
        server = self.start_server(lambda _request: _Response(
            200, b"x" * 5000, {"Content-Type": "text/plain"}))
        self.allow_local(server)
        with self.assertRaises(net.TooLarge):
            net.fetch(server.url("/big"), self.policy(server, max_raw_bytes=100))

    def test_text_cap(self):
        body = ("<html><body><p>" + ("word " * 200) + "</p></body></html>")
        server = self.start_server(lambda _request: _html(body))
        self.allow_local(server)
        result = net.fetch(server.url("/text"), self.policy(
            server, max_raw_bytes=100_000, max_text_bytes=50))
        self.assertLessEqual(len(result.text.encode("utf-8")), 50)

    def test_content_encoding_is_not_decompressed_or_advertised(self):
        plain = b"compressed hello"
        cases = {
            "gzip": gzip.compress(plain),
            "deflate": zlib.compress(plain),
        }
        for encoding, body in cases.items():
            with self.subTest(encoding=encoding):
                server = self.start_server(lambda _request, body=body: _Response(
                    200, body, {"Content-Type": "text/plain",
                                "Content-Encoding": encoding}))
                self.allow_local(server)
                result = net.fetch(server.url("/encoded"),
                                   self.policy(server))
                # The body is surfaced as opaque bytes; it is never inflated.
                self.assertNotEqual(result.text, "compressed hello")
                self.assertEqual(result.raw_bytes, len(body))
                self.assertEqual(result.raw_sha256,
                                 hashlib.sha256(body).hexdigest())
                request = server.requests[0][1]
                self.assertIsNone(request.header("accept-encoding"))

    def test_unsupported_content_type(self):
        server = self.start_server(lambda _request: _Response(
            200, b"\x00\x01", {"Content-Type": "application/octet-stream"}))
        self.allow_local(server)
        with self.assertRaises(net.UnsupportedContentType):
            net.fetch(server.url("/bin"), self.policy(server))

    def test_missing_content_type_is_rejected(self):
        server = self.start_server(lambda _request: _Response(200, b"hi"))
        self.allow_local(server)
        with self.assertRaises(net.UnsupportedContentType):
            net.fetch(server.url("/none"), self.policy(server))

    def test_http_error_status(self):
        server = self.start_server(
            lambda _request: _text(b"nope", status=500))
        self.allow_local(server)
        with self.assertRaises(net.HttpError) as caught:
            net.fetch(server.url("/boom"), self.policy(server))
        self.assertEqual(caught.exception.status, 500)

    def test_read_timeout(self):
        server = self.start_server(lambda _request: _Response(
            200, b"late", {"Content-Type": "text/plain"}, delay=0.5))
        self.allow_local(server)
        policy = self.policy(server, read_timeout=0.1)
        with self.assertRaises(net.FetchTimeout):
            net.fetch(server.url("/slow"), policy)


# --------------------------------------------------------------------------
# caching, rate limiting, retries, headers
# --------------------------------------------------------------------------

class CacheRateRetryTests(_NetTestCase):
    def test_cache_hit_avoids_second_request(self):
        server = self.start_server(lambda _request: _text(b"cached body"))
        self.allow_local(server)
        policy = self.policy(server, cache_ttl_s=60)
        first = net.fetch(server.url("/c"), policy)
        second = net.fetch(server.url("/c"), policy)
        self.assertEqual(len(server.requests), 1)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(second.text, first.text)
        self.assertEqual(second.raw_sha256, first.raw_sha256)
        self.assertEqual(second.requested_url, first.requested_url)

    def test_ttl_expiry_revalidates_with_etag(self):
        def responder(request):
            if request.header("if-none-match") == '"abc"':
                return _Response(304, b"", {"ETag": '"abc"'})
            return _text(b"body", "text/plain; charset=utf-8")

        server = self.start_server(responder)
        # Add the validator to the 200 response.
        original = server.responder

        def with_etag(request):
            response = original(request)
            if response.status == 200:
                response.headers["ETag"] = '"abc"'
            return response

        server.responder = with_etag
        self.allow_local(server)
        policy = self.policy(server, cache_ttl_s=0.05)
        first = net.fetch(server.url("/etag"), policy)
        second = net.fetch(server.url("/etag"), policy)
        self.assertTrue(second.cache_hit)
        self.assertEqual(len(server.requests), 1)
        time.sleep(0.08)
        third = net.fetch(server.url("/etag"), policy)
        self.assertTrue(third.cache_hit)
        self.assertEqual(third.text, first.text)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(server.requests[1][1].header("if-none-match"), '"abc"')

    def test_ttl_expiry_refetches_without_validators(self):
        server = self.start_server(lambda _request: _text(b"body"))
        self.allow_local(server)
        policy = self.policy(server, cache_ttl_s=0.05)
        net.fetch(server.url("/plain"), policy)
        time.sleep(0.08)
        second = net.fetch(server.url("/plain"), policy)
        self.assertFalse(second.cache_hit)
        self.assertEqual(len(server.requests), 2)

    def test_clear_cache_forces_a_new_request(self):
        server = self.start_server(lambda _request: _text(b"body"))
        self.allow_local(server)
        policy = self.policy(server, cache_ttl_s=60)
        net.fetch(server.url("/x"), policy)
        net.clear_cache()
        net.fetch(server.url("/x"), policy)
        self.assertEqual(len(server.requests), 2)

    def test_cache_byte_budget_evicts_lru(self):
        bodies = {"/a": b"a" * 400, "/b": b"b" * 100}

        def responder(request):
            path = urlsplit(request.path).path
            return _Response(200, bodies[path],
                             {"Content-Type": "text/plain"})

        server = self.start_server(responder)
        self.allow_local(server)
        first_policy = self.policy(server, cache_ttl_s=60,
                                   cache_max_bytes=100_000)
        net.fetch(server.url("/a"), first_policy)
        budget = net.cache_info()["bytes"]
        self.assertGreater(budget, 0)
        second_policy = self.policy(server, cache_ttl_s=60,
                                    cache_max_bytes=budget)
        net.fetch(server.url("/b"), second_policy)
        info = net.cache_info()
        self.assertEqual(info["entries"], 1)
        self.assertLessEqual(info["bytes"], budget)
        # /a was the LRU entry and must have been evicted.
        result = net.fetch(server.url("/a"), second_policy)
        self.assertEqual(result.text, "a" * 400)
        self.assertEqual(len(server.requests), 3)

    def test_cache_only_never_contacts_network(self):
        server = self.start_server(lambda _request: _text(b"body"))
        self.allow_local(server)
        with self.assertRaises(net.CacheOnly):
            net.fetch(server.url("/x"), self.policy(
                server, cache_only=True, cache_ttl_s=60))
        self.assertEqual(server.requests, [])
        net.fetch(server.url("/x"), self.policy(server, cache_ttl_s=60))
        hit = net.fetch(server.url("/x"), self.policy(
            server, cache_only=True, cache_ttl_s=60))
        self.assertTrue(hit.cache_hit)
        self.assertEqual(len(server.requests), 1)

    def test_per_domain_rate_limit_spacing(self):
        server = self.start_server(lambda _request: _text(b"body"))
        self.allow_local(server)
        policy = self.policy(server, per_domain_min_interval_s=0.15)
        net.fetch(server.url("/one"), policy)
        net.fetch(server.url("/two"), policy)
        self.assertEqual(len(server.requests), 2)
        spacing = server.requests[1][0] - server.requests[0][0]
        self.assertGreaterEqual(spacing, 0.12)

    def test_retry_after_429_then_success(self):
        calls = {"count": 0}

        def responder(_request):
            calls["count"] += 1
            if calls["count"] == 1:
                return _Response(429, b"", {"Retry-After": "0"})
            return _text(b"ok")

        server = self.start_server(responder)
        self.allow_local(server)
        result = net.fetch(server.url("/retry"), self.policy(
            server, max_retry_after_s=1.0))
        self.assertEqual(result.text, "ok")
        self.assertEqual(calls["count"], 2)

    def test_retry_after_503_is_bounded_and_not_infinite(self):
        calls = {"count": 0}

        def responder(_request):
            calls["count"] += 1
            return _Response(429, b"", {"Retry-After": "100"})

        server = self.start_server(responder)
        self.allow_local(server)
        started = time.monotonic()
        with self.assertRaises(net.HttpError):
            net.fetch(server.url("/busy"), self.policy(
                server, max_retry_after_s=0.05))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(calls["count"], 2)

    def test_503_is_retried_once(self):
        calls = {"count": 0}

        def responder(_request):
            calls["count"] += 1
            if calls["count"] == 1:
                return _Response(503, b"")
            return _text(b"recovered")

        server = self.start_server(responder)
        self.allow_local(server)
        result = net.fetch(server.url("/flaky"), self.policy(server))
        self.assertEqual(result.text, "recovered")
        self.assertEqual(calls["count"], 2)

    def test_environment_proxies_are_ignored(self):
        server = self.start_server(lambda _request: _text(b"direct"))
        self.allow_local(server)
        proxy_env = {
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "ALL_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "",
        }
        with mock.patch.dict(os.environ, proxy_env, clear=False):
            result = net.fetch(server.url("/proxy"), self.policy(server))
        self.assertEqual(result.text, "direct")

    def test_request_headers_never_include_authorization(self):
        server = self.start_server(lambda _request: _text(b"ok"))
        self.allow_local(server)
        policy = self.policy(server, user_agent="gochujang-test/9")
        net.fetch(server.url("/headers"), policy)
        request = server.requests[0][1]
        self.assertNotIn("authorization", request.headers)
        self.assertNotIn("cookie", request.headers)
        self.assertEqual(request.headers["user-agent"], "gochujang-test/9")
        self.assertIn("host", request.headers)


# --------------------------------------------------------------------------
# PDF handling
# --------------------------------------------------------------------------

class PdfTests(_NetTestCase):
    def _fake_tool(self, script: str) -> str:
        """Create an executable ``pdftotext`` stand-in and return its path."""
        directory = tempfile.mkdtemp(prefix="gochujang-pdftotext-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "pdftotext")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)
        return path

    def _pdf_server(self) -> _TestServer:
        body = b"%PDF-1.4 fake payload"
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "application/pdf"}))
        self.allow_local(server)
        return server

    def test_pdf_without_pdftotext_is_structured(self):
        body = b"%PDF-1.4 fake payload"
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "application/pdf"}))
        self.allow_local(server)
        with mock.patch.object(net.shutil, "which", return_value=None):
            result = net.fetch(server.url("/doc.pdf"), self.policy(server))
        self.assertEqual(result.kind, "pdf_unavailable")
        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.content_type, "application/pdf")
        self.assertEqual(result.raw_bytes, len(body))
        self.assertEqual(result.raw_sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(result.text, "")

    def test_pdf_uses_pdftotext_with_fixed_argv(self):
        server = self._pdf_server()
        executable = self._fake_tool('printf "PDF text here"')
        real_popen = subprocess.Popen
        seen: dict[str, object] = {}

        def recording_popen(*args, **kwargs):
            seen["args"] = args
            seen["kwargs"] = kwargs
            return real_popen(*args, **kwargs)

        policy = self.policy(server, pdf_timeout_s=3.0, max_pdf_bytes=1000)
        with mock.patch.object(net.shutil, "which", return_value=executable), \
                mock.patch.object(net.subprocess, "Popen",
                                  side_effect=recording_popen):
            result = net.fetch(server.url("/doc.pdf"), policy)
        self.assertEqual(result.kind, "ok")
        self.assertEqual(result.text, "PDF text here")
        self.assertEqual(seen["args"][0], [executable, "-", "-"])
        kwargs = seen["kwargs"]
        self.assertIs(kwargs.get("shell"), False)
        self.assertEqual(kwargs.get("stdin"), subprocess.PIPE)
        self.assertEqual(kwargs.get("stdout"), subprocess.PIPE)
        self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)

    def test_pdf_input_is_capped(self):
        body = b"%PDF-1.4 " + b"x" * 5000
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "application/pdf"}))
        self.allow_local(server)
        capture = os.path.join(
            tempfile.mkdtemp(prefix="gochujang-pdf-capture-"), "input.bin")
        self.addCleanup(shutil.rmtree, os.path.dirname(capture), True)
        executable = self._fake_tool('cat > "$GOCHUJANG_PDF_CAPTURE"')
        policy = self.policy(
            server, pdf_timeout_s=3.0, max_raw_bytes=100_000,
            max_pdf_bytes=1234)
        with mock.patch.object(net.shutil, "which", return_value=executable), \
                mock.patch.dict(os.environ,
                                {"GOCHUJANG_PDF_CAPTURE": capture}):
            result = net.fetch(server.url("/doc.pdf"), policy)
        self.assertEqual(result.kind, "ok")
        with open(capture, "rb") as handle:
            self.assertEqual(len(handle.read()), 1234)

    def test_pdf_unbounded_output_is_truncated_and_killed(self):
        server = self._pdf_server()
        cap = 1000
        executable = self._fake_tool(
            "while :; do printf 'AAAAAAAAAAAAAAAA'; done")
        real_popen = subprocess.Popen
        procs: list[subprocess.Popen] = []

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            procs.append(proc)
            return proc

        policy = self.policy(server, pdf_timeout_s=5.0, max_text_bytes=cap,
                             max_pdf_bytes=1_000_000, max_raw_bytes=100_000)
        with mock.patch.object(net.shutil, "which", return_value=executable), \
                mock.patch.object(net.subprocess, "Popen",
                                  side_effect=recording_popen):
            result = net.fetch(server.url("/doc.pdf"), policy)
        self.assertEqual(result.kind, "ok")
        self.assertLessEqual(len(result.text.encode("utf-8")), cap)
        self.assertTrue(procs)
        # The child was killed as soon as the cap was exceeded (SIGKILL).
        self.assertEqual(procs[0].returncode, -signal.SIGKILL)

    def test_pdf_timeout_kills_child_and_returns_unavailable(self):
        server = self._pdf_server()
        executable = self._fake_tool("exec sleep 30")
        real_popen = subprocess.Popen
        procs: list[subprocess.Popen] = []

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            procs.append(proc)
            return proc

        policy = self.policy(server, pdf_timeout_s=0.3)
        started = time.monotonic()
        with mock.patch.object(net.shutil, "which", return_value=executable), \
                mock.patch.object(net.subprocess, "Popen",
                                  side_effect=recording_popen):
            result = net.fetch(server.url("/doc.pdf"), policy)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(result.kind, "pdf_unavailable")
        self.assertEqual(result.text, "")
        self.assertTrue(procs)
        self.assertEqual(procs[0].returncode, -signal.SIGKILL)

    def test_pdf_nonzero_exit_returns_unavailable(self):
        server = self._pdf_server()
        executable = self._fake_tool("exit 3")
        with mock.patch.object(net.shutil, "which", return_value=executable):
            result = net.fetch(server.url("/doc.pdf"), self.policy(server))
        self.assertEqual(result.kind, "pdf_unavailable")


# --------------------------------------------------------------------------
# security: schemes, addresses, SearXNG exception, screening
# --------------------------------------------------------------------------

class SecurityTests(_NetTestCase):
    def test_non_http_schemes_are_blocked(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x",
                    "gopher://example.com/", "data:text/plain,hi",
                    "//example.com/x"):
            with self.subTest(url=url):
                with self.assertRaises((net.BlockedScheme, net.BlockedInput)):
                    net.fetch(url, self.policy())

    def test_userinfo_is_blocked(self):
        for url in ("http://user:pass@example.com/",
                    "http://user@example.com/",
                    "http://user%40host@example.com/",
                    "http://example.com:443@127.0.0.1/"):
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedInput):
                    net.fetch(url, self.policy())

    def test_disallowed_ports_are_blocked(self):
        for url in ("http://example.com:8080/", "http://example.com:22/",
                    "https://example.com:8443/"):
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedPort):
                    net.fetch(url, self.policy())

    def test_private_and_special_addresses_are_blocked(self):
        urls = (
            "http://127.0.0.1/",
            "http://10.0.0.1/",
            "http://172.16.5.4/",
            "http://172.16.5.1/",
            "http://169.254.10.20/",
            "http://224.0.0.1/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:10.0.0.1]/",
            "http://[::ffff:172.16.5.5]/",
            "http://[::ffff:169.254.1.1]/",
            "http://[::ffff:0.0.0.0]/",
            "http://0.0.0.0/",
            "http://198.18.0.1/",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedPrivate):
                    net.fetch(url, self.policy())
        for address in ("::ffff:127.0.0.1", "::ffff:10.0.0.1",
                        "::ffff:172.16.5.5", "::ffff:169.254.1.1",
                        "::ffff:0.0.0.0", "::ffff:224.0.0.1"):
            with self.subTest(address=address):
                self.assertFalse(net._public_ip(address))

    def test_every_resolved_address_must_be_public(self):
        with mock.patch.object(
                net, "_resolve_addresses",
                return_value=["8.8.8.8", "10.1.2.3"]):
            with self.assertRaises(net.BlockedPrivate):
                net.fetch("http://example.com/", self.policy())

    def test_dns_rebinding_pins_the_validated_address(self):
        server = self.start_server(lambda _request: _text(b"pinned"))
        self.allow_local(server)
        calls: list[str] = []

        def resolver(host: str, port: int) -> list[str]:
            calls.append(host)
            return ["127.0.0.1"] if len(calls) == 1 else ["10.0.0.1"]

        with mock.patch.object(net, "_resolve_addresses", resolver):
            result = net.fetch(f"http://rebind.test:{server.port}/ok",
                               self.policy(server))
        self.assertEqual(result.text, "pinned")
        self.assertEqual(calls, ["rebind.test"])

    def test_searxng_origin_is_reserved_for_search(self):
        server = self.start_server(lambda _request: _search_response(
            {"results": [{"url": "https://example.com/", "title": "T"}]}))
        policy = self.policy(server, searxng=True)
        response = net.search("lan query", policy)
        self.assertEqual(len(response.results), 1)
        self.assertEqual(server.requests[0][1].path.split("?")[0], "/search")

        # fetch() refuses the exact configured origin on every path,
        # including /search; search() is the only entry point.
        for path in ("/search?q=x&format=json", "/search", "/other", "/"):
            with self.subTest(path=path):
                with self.assertRaises(net.BlockedInput) as caught:
                    net.fetch(server.url(path), policy)
                self.assertIn("search", str(caught.exception).lower())
        self.assertEqual(server.paths, ["/search"])

        # A private host on a normal port is still blocked.
        with self.assertRaises(net.BlockedPrivate):
            net.fetch("http://127.0.0.1/", policy)
        with self.assertRaises(net.BlockedPrivate):
            net.fetch("http://172.16.5.5/", policy)
        # A different private host on the SearXNG port is not exempt.
        with self.assertRaises(net.BlockedPort):
            net.fetch(f"http://172.16.5.5:{server.port}/search", policy)

    def test_redirect_to_searxng_origin_is_refused(self):
        searxng = self.start_server(
            lambda _request: _search_response({"results": []}))
        target = searxng.url("/search?q=leak")
        other = self.start_server(
            lambda _request: _Response(302, b"", {"Location": target}))

        def responder(request):
            if urlsplit(request.path).path == "/jump":
                return _Response(302, b"", {"Location": target})
            return _text(b"plain")

        other.responder = responder
        self.allow_local(other)
        policy = self.policy(searxng, searxng=True)
        with self.assertRaises(net.BlockedInput):
            net.fetch(other.url("/jump"), policy)
        # Neither the redirect source's second hop nor the SearXNG origin
        # itself was contacted.
        self.assertEqual(other.paths, ["/jump"])
        self.assertEqual(searxng.requests, [])

    def test_searxng_redirects_are_refused(self):
        server = self.start_server(
            lambda _request: _Response(302, b"", {"Location": "/next"}))
        policy = self.policy(server, searxng=True)
        with self.assertRaises(net.BlockedRedirect):
            net.search("query", policy)
        # fetch() refuses the origin outright, before it can see a redirect.
        with self.assertRaises(net.BlockedInput):
            net.fetch(server.url("/search?q=x"), policy)
        self.assertNotIn("/next", server.paths)

    def test_outbound_credentials_are_rejected(self):
        queries = (
            "api_key=supersecret123",
            "token=abcd1234",
            "Bearer abcdefghijklmnop",
            "Basic dXNlcjpwYXNz",
            "-----BEGIN RSA PRIVATE KEY-----",
        )
        for query in queries:
            with self.subTest(query=query):
                with self.assertRaises(net.BlockedInput):
                    net.search(query, self.screening_policy())
        urls = (
            "http://example.com/?api_key=abcdef1234",
            "http://example.com/?token=abcd1234",
            "http://example.com/?q=Bearer%20abcdefgh",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedInput):
                    net.fetch(url, self.policy())

    def test_outbound_local_paths_are_rejected(self):
        urls = (
            "http://example.com/home/alice",
            "http://example.com/Users/alice",
            "http://example.com/etc/passwd",
            "http://example.com/root/secret",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedInput):
                    net.fetch(url, self.policy())
        for query in ("read /home/alice/notes", "show /etc/passwd"):
            with self.subTest(query=query):
                with self.assertRaises(net.BlockedInput):
                    net.search(query, self.screening_policy())

    def test_repeatedly_encoded_local_paths_are_rejected(self):
        urls = (
            "http://example.com/%2Fhome/alice",
            "http://example.com/%252Fhome/alice",
            "http://example.com/%25252Fhome/alice",
            "http://example.com/?path=%252Fetc/passwd",
            "http://example.com/?path=%25252Fetc/passwd",
            "http://example.com/%252FUsers/alice",
            "http://example.com/%252Fprivate/var/db",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedInput):
                    net.fetch(url, self.policy())
        queries = (
            "read %252Fhome/alice/notes",
            "show %25252Fetc/passwd",
        )
        for query in queries:
            with self.subTest(query=query):
                with self.assertRaises(net.BlockedInput):
                    net.search(query, self.screening_policy())

    def test_repeatedly_encoded_secrets_are_rejected(self):
        urls = (
            "http://example.com/?api_key%3Dabcdef1234",
            "http://example.com/?api_key%253Dabcdef1234",
            "http://example.com/?api_key%25253Dabcdef1234",
            "http://example.com/?token=%2523abcdef1234",
        )
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(net.BlockedInput):
                    net.fetch(url, self.policy())

    def test_plus_is_treated_as_space_when_screening(self):
        # Without ``+`` -> space normalisation the bearer pattern would miss
        # the space-separated credential.
        with self.assertRaises(net.BlockedInput):
            net.fetch("http://example.com/?q=Bearer+abcdefghijklmnop",
                      self.policy())
        with self.assertRaises(net.BlockedInput):
            net.fetch("http://example.com/?token%3Dabcd+efgh", self.policy())

    def test_screening_errors_do_not_leak_paths(self):
        with self.assertRaises(net.BlockedInput) as caught:
            net.fetch("http://example.com/home/alice/private", self.policy())
        message = str(caught.exception)
        self.assertNotIn("/home", message)
        self.assertNotIn("alice", message)

    def test_control_characters_are_rejected(self):
        with self.assertRaises(net.BlockedInput):
            net.fetch("http://example.com/\r\nX-Injected: yes", self.policy())
        with self.assertRaises(net.BlockedInput):
            net.search("hello\r\nworld", self.screening_policy())

    def test_query_length_cap(self):
        server = self.start_server(
            lambda _request: _search_response({"results": []}))
        policy = self.policy(server, searxng=True, max_query_chars=10)
        with self.assertRaises(net.BlockedInput):
            net.search("x" * 11, policy)
        with self.assertRaises(net.BlockedInput):
            net.search("   ", policy)
        self.assertEqual(server.requests, [])

    def test_policy_origin_validation(self):
        for origin in ("http://127.0.0.1:8080/search", "ftp://example.com",
                       "http://user@example.com",
                       "http://example.com/?q=1"):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    net.HttpPolicy(searxng_origin=origin)

    def test_from_config(self):
        policy = net.HttpPolicy.from_config({
            "searxng": "http://172.16.5.2:8080",
            "timeout_s": 7,
            "max_redirects": 2,
            "max_raw_bytes": 1234,
            "search_results": 4,
        })
        self.assertEqual(policy.searxng_origin, "http://172.16.5.2:8080")
        self.assertEqual(policy.connect_timeout, 7.0)
        self.assertEqual(policy.read_timeout, 7.0)
        self.assertEqual(policy.max_redirects, 2)
        self.assertEqual(policy.max_raw_bytes, 1234)
        self.assertEqual(policy.max_search_results, 4)


class SafesearchPolicyTests(_NetTestCase):
    def test_default_safesearch_is_moderate(self):
        self.assertEqual(net.HttpPolicy().safesearch, 1)
        self.assertEqual(net.HttpPolicy.from_config({}).safesearch, 1)

    def test_safesearch_rejects_out_of_range_values(self):
        for value in (-1, 3, 10):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    net.HttpPolicy(safesearch=value)

    def test_from_config_clamps_safesearch(self):
        cases = (
            (9, 2),
            (-3, 0),
            ("2", 2),
            ("not-a-number", 1),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                policy = net.HttpPolicy.from_config({"safesearch": value})
                self.assertEqual(policy.safesearch, expected)

    def test_config_loader_clamps_safesearch(self):
        from gochujang.config import load as load_config

        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            cfg_path = paths.config / "gochujang.toml"
            text = cfg_path.read_text(encoding="utf-8").replace(
                "safesearch = 1", "safesearch = 9")
            cfg_path.write_text(text, encoding="utf-8")
            self.assertEqual(load_config(paths).get("web.safesearch"), 2)


class DoctorWebSearchTests(unittest.TestCase):
    def _checks(self, search):
        from gochujang import doctor
        from gochujang.config import load as load_config

        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            cfg = load_config(paths)
            with mock.patch.object(
                    net, "fetch",
                    side_effect=AssertionError("doctor must use search()")), \
                 mock.patch.object(net, "search", search):
                report = doctor.run_doctor(
                    paths, cfg, include_sandbox=False)
        return {check["name"]: check for check in report["checks"]}

    def test_web_search_uses_search_and_reports_result_count(self):
        result = net.SearchResult(
            url="https://example.com/", title="t", snippet="s",
            engines=(), rank=1)
        search = mock.Mock(
            return_value=net.SearchResponse(results=(result, result)))
        check = self._checks(search)["web_search"]
        self.assertTrue(check["ok"])
        self.assertFalse(check["required"])
        self.assertEqual(check["detail"]["results"], 2)
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], "gochujang connectivity check")

    def test_web_search_failure_is_reported_without_breaking_doctor(self):
        check = self._checks(
            mock.Mock(side_effect=net.HttpError(503)))["web_search"]
        self.assertFalse(check["ok"])
        self.assertFalse(check["required"])
        self.assertIn("HttpError", check["detail"])


if __name__ == "__main__":
    unittest.main()
