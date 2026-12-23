from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import net, sandbox
from gochujang.calibration import run_c1_c2
from gochujang.sandbox import RunResult
from gochujang.tools import tool_schemas
from gochujang.worlds import (DISCOVERY_SOURCES, ComputeWorld, DiscoveryWorld,
                          LocalWorld, Observation, SyntheticWorld, WebWorld,
                          WorldError, _create_private_file, _deinvert_abstract,
                          _parse_openalex, _parse_random_page,
                          _read_private_result)


# --------------------------------------------------------------------------
# local fixture HTTP server (no external network)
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
                 content_length: bool = True):
        self.status = status
        self.body = body
        self.headers = dict(headers or {})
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
        server.requests.append(request)
        try:
            response = server.responder(request)
        except Exception:  # pragma: no cover - surfaces as a 500 response
            response = _Response(500, b"responder failure",
                                 {"Content-Type": "text/plain"})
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
        self.requests: list[_Request] = []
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
        return [urlsplit(request.path).path for request in self.requests]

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


def _json_response(payload: object, status: int = 200) -> _Response:
    return _Response(status, json.dumps(payload).encode("utf-8"),
                     {"Content-Type": "application/json; charset=utf-8"})


class _NetWorldTestCase(unittest.TestCase):
    def setUp(self) -> None:
        net.clear_cache()

    def start_server(self, responder) -> _TestServer:
        server = _TestServer(responder)
        self.addCleanup(server.stop)
        return server

    def allow_local(self, server: _TestServer) -> None:
        """Narrow test seam: loopback is public and this fixture port is allowed."""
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

    @staticmethod
    def web_cfg(server: _TestServer | None = None,
                **overrides: object) -> dict[str, object]:
        cfg: dict[str, object] = {
            "search_enabled": True,
            "fetch_enabled": True,
            "timeout_s": 1,
            "max_redirects": 3,
            "max_raw_bytes": 200_000,
            "max_text_bytes": 20_000,
            "search_results": 6,
            "max_query_chars": 300,
            "cache_ttl_s": 0,
            "cache_max_bytes": 1_000_000,
            "per_domain_min_interval_s": 0.0,
            "user_agent": "gochujang-test/9",
            "max_links_in_output": 20,
        }
        if server is not None:
            cfg["searxng"] = server.origin
        cfg.update(overrides)
        return cfg

    @staticmethod
    def discovery_cfg(**overrides: object) -> dict[str, object]:
        cfg: dict[str, object] = {
            "enabled": True,
            "sources": ["wikipedia", "openalex"],
            "timeout_s": 1,
            "max_bytes": 200_000,
            "max_text_bytes": 5_000,
            "attempts": 2,
            "per_domain_min_interval_s": 0.0,
            "user_agent": "gochujang-test/9",
        }
        cfg.update(overrides)
        return cfg

    def patch_discovery_api(self, source: str, url: str) -> None:
        patcher = mock.patch.dict(DISCOVERY_SOURCES[source], {"api": url})
        patcher.start()
        self.addCleanup(patcher.stop)


# --------------------------------------------------------------------------
# synthetic and local worlds (unchanged behavior)
# --------------------------------------------------------------------------

class SyntheticWorldTests(unittest.TestCase):
    def test_deterministic_for_seed(self):
        a = SyntheticWorld(seed=42)
        b = SyntheticWorld(seed=42)
        for _ in range(5):
            oa = a.observe("probe", {"x": 0.3, "y": -0.2})
            ob = b.observe("probe", {"x": 0.3, "y": -0.2})
            self.assertEqual(oa.features, ob.features)

    def test_features_and_noise_floor(self):
        w = SyntheticWorld(seed=7, noise_sigma=0.05)
        obs = w.observe("probe", {"x": 1.0, "y": 1.0})
        self.assertEqual(set(obs.features), {"y1", "y2", "norm"})
        self.assertEqual(obs.noise_estimate, 0.05)
        self.assertFalse(obs.is_heldout)

    def test_rejects_out_of_range(self):
        w = SyntheticWorld()
        with self.assertRaises(WorldError):
            w.observe("probe", {"x": 2.0, "y": 0.0})

    def test_c1_c2_self_test(self):
        result = run_c1_c2(seed=123)
        self.assertTrue(result["c1_heldout_improvement"])
        self.assertTrue(result["c2_beats_shuffled_control"])
        self.assertLess(result["post_mae"], result["baseline_mean_mae"])
        self.assertIn("not that the local agent", result["note"])

    def test_reseeded_noise_is_independent_between_sessions(self):
        a = SyntheticWorld(seed=42)
        b = SyntheticWorld(seed=42)
        a.reseed_noise("S-one")
        b.reseed_noise("S-two")
        oa = a.observe("probe", {"x": 0.3, "y": -0.2})
        ob = b.observe("probe", {"x": 0.3, "y": -0.2})
        self.assertNotEqual(oa.features, ob.features)
        self.assertIn("noise=S-one", oa.source)
        self.assertIn("noise=S-two", ob.source)

    def test_same_reseed_reproduces_the_stream(self):
        a = SyntheticWorld(seed=42)
        c = SyntheticWorld(seed=42)
        a.reseed_noise("same")
        c.reseed_noise("same")
        for _ in range(3):
            oa = a.observe("probe", {"x": 0.3, "y": -0.2})
            oc = c.observe("probe", {"x": 0.3, "y": -0.2})
            self.assertEqual(oa.features, oc.features)

    def test_synthetic_stays_registered(self):
        from gochujang.worlds import build_registry
        from helpers import make_paths as _make_paths

        with tempfile.TemporaryDirectory() as tmp:
            paths = _make_paths(tmp)
            cfg = {"sandbox": {}, "web": {}, "discovery": {}}
            registry = build_registry(paths, cfg)
            self.assertIn("synthetic", [w["name"] for w in registry.list()])
            obs = registry.observe("synthetic", "probe", {"x": 0.0, "y": 0.0})
            self.assertEqual(obs.world, "synthetic")


class RegistrySurfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = {"sandbox": {}, "web": {}, "discovery": {}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_surface_hides_instrument_and_host_telemetry(self):
        from gochujang.worlds import build_registry

        registry = build_registry(
            self.paths, self.cfg, include_synthetic=False,
            include_host_diagnostics=False)
        names = [world["name"] for world in registry.list()]
        self.assertNotIn("synthetic", names)
        self.assertEqual(names[:1], ["local"])
        local = registry.get("local")
        self.assertEqual([a["name"] for a in local.actions()], ["workspace_tree"])
        with self.assertRaises(WorldError):
            local.observe("cpu_freq")
        obs = local.observe("cpu_freq", {"reason": "checking a rendering stall"})
        self.assertIn("reason=checking a rendering stall", obs.source)

    def test_calibration_surface_restores_the_instrument(self):
        from gochujang.worlds import build_registry

        registry = build_registry(
            self.paths, self.cfg, include_synthetic=True,
            include_host_diagnostics=True)
        names = [world["name"] for world in registry.list()]
        self.assertEqual(names[0], "synthetic")
        self.assertIn("cpu_freq",
                      [a["name"] for a in registry.get("local").actions()])


class LocalWorldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.world = LocalWorld(self.paths.lab, self.paths.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_and_cpu(self):
        obs = self.world.observe("loadavg")
        self.assertIn("load1", obs.features)
        self.assertGreater(obs.features["ncpu"], 0)
        cpu = self.world.observe("cpu_freq")
        self.assertIn("count", cpu.features)

    def test_time_probe_is_numeric(self):
        obs = self.world.observe("time_probe", {"reps": 3})
        if "error" in obs.features:
            self.skipTest("numpy unavailable")
        self.assertGreater(obs.features["mean_ms"], 0)
        self.assertEqual(obs.features["reps"], 3)

    def test_workspace_tree_does_not_follow_symlinks(self):
        """A model-planted lab symlink must not leak host size/existence."""
        host_file = Path(self.tmp.name) / "host_secret.bin"
        host_file.write_bytes(b"x" * 1_000_000)
        link = self.paths.lab / "host_link"
        os.symlink(host_file, link)
        real = self.paths.lab / "real.txt"
        real.write_bytes(b"abc")

        obs = self.world.observe("workspace_tree", {"depth": 3})
        expected_bytes = os.lstat(link).st_size + os.lstat(real).st_size
        self.assertEqual(obs.features["bytes"], expected_bytes)
        self.assertLess(obs.features["bytes"], 1_000_000)
        self.assertEqual(obs.features["files"], 2)

        disk = self.world.observe("disk")
        self.assertEqual(disk.features["workspace_bytes"], expected_bytes)


# --------------------------------------------------------------------------
# compute: harness-private probe files
# --------------------------------------------------------------------------

def _fake_run(stdout: bytes = b"fake ok\n", *, on_call=None):
    def run(command, *, lab, cfg, timeout_s=None, env=None, stdout_path=None,
            extra_ro_binds=None):
        if on_call is not None:
            on_call(command=command, lab=lab, stdout_path=stdout_path,
                    extra_ro_binds=extra_ro_binds)
        if stdout_path is not None:
            if not stdout_path.exists():
                stdout_path.write_bytes(stdout)
            elif not stdout_path.is_symlink():
                stdout_path.write_bytes(stdout)
            err = stdout_path.with_suffix(stdout_path.suffix + ".err")
            if not err.exists() and not err.is_symlink():
                err.write_bytes(b"")
        return RunResult(
            exit_code=0, stdout=stdout.decode("utf-8", "replace"), stderr="",
            wall_time=0.01, timed_out=False, truncated=False,
            argv=list(command))
    return run


class ComputeWorldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = make_paths(self.tmp.name)
        self.host_file = Path(self.tmp.name) / "host_secret.txt"
        self.host_file.write_text("HOST SECRET — must not change")
        self.world = ComputeWorld(self.paths.lab, {"wall_s": 30})

    def test_private_probe_is_random_harness_owned_and_cleaned_up(self):
        record: dict = {}

        def inspect(*, command, lab, stdout_path, extra_ro_binds):
            private = extra_ro_binds[0][0]
            record["private"] = private
            record["mount"] = extra_ro_binds[0][1]
            record["lab"] = lab
            record["command"] = list(command)
            name = command[-1].rsplit("/", 1)[-1]
            probe = private / name
            record["probe_name"] = name
            st = os.lstat(probe)
            record["probe_mode"] = stat.S_IMODE(st.st_mode)
            record["probe_uid"] = st.st_uid
            record["probe_content"] = probe.read_text()
            record["lab_files"] = sorted(
                p.name for p in Path(lab).iterdir() if p.is_file())

        with mock.patch("gochujang.worlds.sandbox_run", _fake_run(on_call=inspect)):
            obs = self.world.observe(
                "run", {"language": "python", "code": "print('ok')"})

        self.assertEqual(record["probe_content"], "print('ok')")
        self.assertRegex(record["probe_name"], r"^probe-[0-9a-f]{32}\.py$")
        self.assertEqual(record["probe_mode"], 0o600)
        self.assertEqual(record["probe_uid"], os.geteuid())
        self.assertEqual(record["mount"], "/gochujang-code")
        self.assertFalse(str(record["private"]).startswith(str(self.paths.lab)))
        self.assertEqual(record["lab_files"], [])
        self.assertFalse(record["private"].exists(),
                         "harness scratch directory must be removed")
        self.assertIn("fake ok", obs.content)

    def test_non_finite_and_non_positive_timeouts_are_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf"), 0, -1, "nope"):
            with self.subTest(timeout_s=bad):
                with self.assertRaises(WorldError):
                    self.world.observe(
                        "run", {"language": "python", "code": "print(1)",
                                "timeout_s": bad})

    def test_huge_timeout_is_clamped_to_configured_wall(self):
        recorded: list[float] = []

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            recorded.append(timeout_s)
            return RunResult(
                exit_code=0, stdout="ok", stderr="", wall_time=0.01,
                timed_out=False, truncated=False, argv=list(command))

        world = ComputeWorld(self.paths.lab, {"wall_s": 7})
        with mock.patch("gochujang.worlds.sandbox_run", fake):
            obs = world.observe(
                "run", {"language": "python", "code": "print(1)",
                        "timeout_s": 10 ** 9})
        self.assertEqual(recorded, [7.0])
        self.assertEqual(obs.features["wall_s"], 0.01)

    def test_two_probes_use_distinct_random_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first, _ = _create_private_file(directory, ".py", b"a")
            second, _ = _create_private_file(directory, ".py", b"b")
            self.assertNotEqual(first.name, second.name)
            self.assertRegex(first.name, r"^probe-[0-9a-f]{32}\.py$")

    def test_probe_creation_refuses_preexisting_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fixed = "a" * 32
            target = directory / f"probe-{fixed}.py"
            os.symlink(self.host_file, target)
            with mock.patch("gochujang.worlds.secrets.token_hex",
                            return_value=fixed):
                with self.assertRaises(WorldError) as ctx:
                    _create_private_file(directory, ".py", b"evil")
            self.assertIn("already exists", str(ctx.exception))
            self.assertEqual(self.host_file.read_text(),
                             "HOST SECRET — must not change")
            self.assertTrue(target.is_symlink())

    def test_probe_creation_refuses_symlinked_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            os.symlink(real, link)
            with self.assertRaises(WorldError) as ctx:
                _create_private_file(link, ".py", b"evil")
            self.assertIn("symlink component", str(ctx.exception))
            self.assertEqual(list(real.iterdir()), [])

    def test_result_read_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.out"
            os.symlink(self.host_file, path)
            with self.assertRaises(WorldError) as ctx:
                _read_private_result(path)
            self.assertIn("not a regular file", str(ctx.exception))

    def test_tampered_result_file_fails_closed_without_reading_host_file(self):
        def tamper(*, command, lab, stdout_path, extra_ro_binds):
            os.unlink(stdout_path)
            os.symlink(self.host_file, stdout_path)

        with mock.patch("gochujang.worlds.sandbox_run",
                        _fake_run(on_call=tamper)):
            with self.assertRaises(WorldError) as ctx:
                self.world.observe(
                    "run", {"language": "python", "code": "print('ok')"})
        self.assertIn("not a regular file", str(ctx.exception))
        self.assertNotIn("HOST SECRET", str(ctx.exception))
        self.assertEqual(self.host_file.read_text(),
                         "HOST SECRET — must not change")

    def test_legacy_fixed_probe_symlink_cannot_overwrite_host_file(self):
        """Regression for Critical 1: the old fixed lab path is never used."""
        plant = self.paths.lab / ".compute_probe.py"
        os.symlink(self.host_file, plant)
        calls: list[dict] = []
        with mock.patch("gochujang.worlds.sandbox_run",
                        _fake_run(on_call=lambda **kw: calls.append(kw))):
            obs = self.world.observe(
                "run", {"language": "python", "code": "print('innocuous')"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.host_file.read_text(),
                         "HOST SECRET — must not change")
        self.assertTrue(plant.is_symlink())
        self.assertIn("fake ok", obs.content)

    @unittest.skipUnless(sandbox.available(), "bwrap unavailable")
    def test_symlink_attack_end_to_end_in_real_sandbox(self):
        plant = self.paths.lab / ".compute_probe.py"
        os.symlink(self.host_file, plant)
        obs = self.world.observe(
            "run", {"language": "python", "code": "print('sandbox ok')"})
        self.assertIn("sandbox ok", obs.content)
        self.assertEqual(obs.features["exit_code"], 0)
        self.assertEqual(self.host_file.read_text(),
                         "HOST SECRET — must not change")
        self.assertTrue(plant.is_symlink())
        # The harness scratch file/dir is gone, and nothing was written to lab.
        self.assertEqual(
            [p.name for p in self.paths.lab.iterdir() if p.is_file()],
            [".compute_probe.py"])

    @unittest.skipUnless(sandbox.available(), "bwrap unavailable")
    def test_shell_snippet_runs_from_private_mount(self):
        obs = self.world.observe(
            "run", {"language": "shell", "code": "echo shell-ok"})
        self.assertIn("shell-ok", obs.content)
        self.assertEqual(obs.features["exit_code"], 0)


# --------------------------------------------------------------------------
# observation contract
# --------------------------------------------------------------------------

class ObservationContractTests(unittest.TestCase):
    def test_new_fields_are_optional_and_serialized_only_when_set(self):
        base = Observation(world="w", action="a", content="c", features={"f": 1},
                           source="s", trust="external")
        serialized = base.as_dict()
        for key in ("requested_url", "final_url", "retrieved_at", "http_status",
                    "content_type", "raw_sha256", "provenance", "sources"):
            self.assertNotIn(key, serialized)
        self.assertEqual(serialized["source"], "s")
        self.assertEqual(serialized["trust"], "external")

        full = Observation(
            world="w", action="a", content="c", features={"f": 1},
            source="s", trust="external",
            requested_url="https://example.org/start",
            final_url="https://example.org/final",
            retrieved_at="2026-12-03T00:00:00Z",
            http_status=200,
            content_type="text/html",
            raw_sha256="ab" * 32,
            provenance={"redirect_chain": [], "cache_hit": False},
            sources=[{"rank": 1, "url": "https://example.org/"}],
        )
        serialized = full.as_dict()
        self.assertEqual(serialized["requested_url"], "https://example.org/start")
        self.assertEqual(serialized["final_url"], "https://example.org/final")
        self.assertEqual(serialized["http_status"], 200)
        self.assertEqual(serialized["raw_sha256"], "ab" * 32)
        self.assertEqual(serialized["provenance"], {"redirect_chain": [],
                                                    "cache_hit": False})
        self.assertEqual(serialized["sources"][0]["rank"], 1)

    def test_empty_provenance_and_sources_are_omitted(self):
        obs = Observation(world="w", action="a", content="c", features={},
                          source="s", trust="external", provenance={}, sources=[])
        serialized = obs.as_dict()
        self.assertNotIn("provenance", serialized)
        self.assertNotIn("sources", serialized)


# --------------------------------------------------------------------------
# web search
# --------------------------------------------------------------------------

class WebSearchTests(_NetWorldTestCase):
    def _search_payload(self) -> dict:
        return {
            "results": [
                {"url": "https://a.example/one", "title": " First ",
                 "content": "  snippet   one  ", "engines": ["alpha", "beta"]},
                {"url": "https://b.example/two", "title": "Second",
                 "snippet": "snippet two", "engine": "gamma"},
                {"url": "mailto:x@example.com", "title": "not a link"},
            ],
            "answers": ["answer one", {"answer": "answer two"}],
            "unresponsive_engines": [["alpha", "timeout"], "gamma"],
        }

    def test_search_parsing_sources_and_features(self):
        server = self.start_server(lambda _request: _json_response(self._search_payload()))
        world = WebWorld(self.web_cfg(server))
        obs = world.observe("search", {"q": "mudskippers"})

        self.assertEqual(obs.world, "web")
        self.assertEqual(obs.action, "search")
        self.assertEqual(obs.trust, "external")
        self.assertIn("UNTRUSTED EXTERNAL DATA", obs.content)
        self.assertIn("1. First", obs.content)
        self.assertIn("https://a.example/one", obs.content)
        self.assertEqual(obs.source, "searxng:q=mudskippers")

        self.assertEqual(obs.features["result_count"], 2)
        self.assertEqual(obs.features["distinct_domains"], 2)
        self.assertEqual(obs.features["top_domain"], "a.example")
        self.assertEqual(obs.features["answer_count"], 2)
        self.assertEqual(obs.features["unresponsive_count"], 2)

        self.assertEqual(len(obs.sources), 2)
        first = obs.sources[0]
        self.assertEqual(first["rank"], 1)
        self.assertEqual(first["url"], "https://a.example/one")
        self.assertEqual(first["title"], "First")
        self.assertEqual(first["snippet"], "snippet one")
        self.assertEqual(first["engine"], "alpha,beta")
        self.assertEqual(first["retrieved_at"], obs.retrieved_at)
        self.assertTrue(obs.retrieved_at)
        self.assertEqual(obs.provenance["query"], "mudskippers")
        self.assertEqual(obs.provenance["engines"], ["alpha", "beta", "gamma"])
        self.assertEqual(obs.provenance["answers"], ["answer one", "answer two"])

        serialized = obs.as_dict()
        self.assertEqual(serialized["sources"], obs.sources)
        self.assertIn("retrieved_at", serialized)
        self.assertNotIn("requested_url", serialized)

        # The endpoint saw the screened query as a structured SearXNG request.
        query = parse_qs(urlsplit(server.requests[0].path).query)
        self.assertEqual(server.paths, ["/search"])
        self.assertEqual(query["q"], ["mudskippers"])
        self.assertEqual(query["format"], ["json"])

    def test_search_disabled_fails_closed_without_a_request(self):
        server = self.start_server(lambda _request: _json_response({}))
        world = WebWorld(self.web_cfg(server, search_enabled=False))
        with self.assertRaises(WorldError) as ctx:
            world.observe("search", {"q": "anything"})
        self.assertIn("search_disabled", str(ctx.exception))
        self.assertIn("search_enabled=false", str(ctx.exception))
        self.assertEqual(server.requests, [])

    def test_search_query_length_is_capped(self):
        server = self.start_server(lambda _request: _json_response({}))
        world = WebWorld(self.web_cfg(server, max_query_chars=10))
        with self.assertRaises(WorldError) as ctx:
            world.observe("search", {"q": "x" * 11})
        self.assertIn("blocked_input", str(ctx.exception))
        self.assertEqual(server.requests, [])

    def test_search_empty_query_and_missing_endpoint(self):
        with self.assertRaises(WorldError):
            WebWorld({}).observe("search", {"q": "  "})
        with self.assertRaises(WorldError) as ctx:
            WebWorld({"search_enabled": True}).observe("search", {"q": "ok"})
        self.assertIn("blocked_input", str(ctx.exception))

    def test_search_http_error_is_structured(self):
        server = self.start_server(lambda _request: _text(b"down", status=500))
        world = WebWorld(self.web_cfg(server))
        with self.assertRaises(WorldError) as ctx:
            world.observe("search", {"q": "anything"})
        self.assertIn("http_error", str(ctx.exception))

    def test_search_bad_json_is_structured(self):
        server = self.start_server(lambda _request: _text(
            b"not json", content_type="application/json"))
        world = WebWorld(self.web_cfg(server))
        with self.assertRaises(WorldError) as ctx:
            world.observe("search", {"q": "anything"})
        self.assertIn("bad_response", str(ctx.exception))

    def test_search_uses_net_core_not_urllib(self):
        response = net.SearchResponse(results=(
            net.SearchResult(url="https://example.org/", title="T",
                             snippet="S", engines=("a",), rank=1),
        ))
        with mock.patch.object(net, "search", return_value=response) as search_mock, \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("urllib.request was used")):
            world = WebWorld(self.web_cfg())
            obs = world.observe("search", {"q": "x"})
        self.assertEqual(search_mock.call_count, 1)
        self.assertEqual(search_mock.call_args.args[0], "x")
        self.assertIsInstance(search_mock.call_args.args[1], net.HttpPolicy)
        self.assertEqual(obs.features["result_count"], 1)


# --------------------------------------------------------------------------
# web fetch
# --------------------------------------------------------------------------

class WebFetchTests(_NetWorldTestCase):
    def test_fetch_success_with_links_and_all_provenance(self):
        body = (
            "<html><head><title>Mudskipper Notes</title></head><body>"
            "<nav>menu ignored</nav>"
            "<h1>Mudskipper</h1>"
            "<p>Mudskippers are amphibious fish.</p>"
            '<a href="https://a.example/one">One</a>'
            '<a href="https://ref.example/two">Two</a>'
            '<a href="https://a.example/one">Duplicate</a>'
            '<a href="javascript:alert(1)">Bad</a>'
            '<a href="http://localhost/secret">Local</a>'
            "</body></html>"
        ).encode("utf-8")
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "text/html; charset=utf-8"}))
        self.allow_local(server)
        url = server.url("/article")
        obs = WebWorld(self.web_cfg()).observe("fetch", {"url": url})

        self.assertEqual(obs.world, "web")
        self.assertEqual(obs.action, "fetch")
        self.assertIn("UNTRUSTED EXTERNAL DATA", obs.content)
        self.assertIn("Mudskippers are amphibious fish.", obs.content)
        self.assertNotIn("menu ignored", obs.content)
        self.assertEqual(obs.source, url)
        self.assertEqual(obs.requested_url, url)
        self.assertEqual(obs.final_url, url)
        self.assertTrue(obs.retrieved_at)
        self.assertEqual(obs.http_status, 200)
        self.assertEqual(obs.content_type, "text/html")
        self.assertEqual(obs.raw_sha256, hashlib.sha256(body).hexdigest())

        expected_links = ["https://a.example/one", "https://ref.example/two"]
        self.assertEqual(obs.features["link_count"], 2)
        self.assertEqual(obs.features["link_domains"], 2)
        self.assertEqual(obs.features["links"], expected_links)
        self.assertEqual(obs.provenance["redirect_chain"], [])
        self.assertIs(obs.provenance["cache_hit"], False)
        self.assertEqual(obs.provenance["extractor"], "html")
        self.assertEqual(obs.provenance["title"], "Mudskipper Notes")
        self.assertEqual(obs.provenance["links"], expected_links)
        self.assertEqual(obs.provenance["raw_bytes"], len(body))
        # Extracted links are model-facing so Gochu can follow references.
        for link in expected_links:
            self.assertIn(link, obs.content)

        serialized = obs.as_dict()
        for key in ("requested_url", "final_url", "retrieved_at", "http_status",
                    "content_type", "raw_sha256", "provenance"):
            self.assertIn(key, serialized)

    def test_fetch_redirect_records_final_url_and_chain(self):
        server = self.start_server(
            lambda request: _Response(302, b"", {"Location": "/final"})
            if urlsplit(request.path).path == "/start"
            else _html("<title>Final</title><p>arrived</p>"))
        self.allow_local(server)
        start = server.url("/start")
        final = server.url("/final")
        obs = WebWorld(self.web_cfg()).observe("fetch", {"url": start})

        self.assertEqual(obs.requested_url, start)
        self.assertEqual(obs.final_url, final)
        self.assertEqual(obs.source, final)
        self.assertEqual(obs.provenance["redirect_chain"], [start])
        self.assertIn(f"requested: {start}", obs.content)
        self.assertIn(f"url: {final}", obs.content)
        self.assertIn("arrived", obs.content)
        self.assertEqual(server.paths, ["/start", "/final"])

    def test_fetch_pdf_unavailable_is_structured_not_a_crash(self):
        body = b"%PDF-1.4 fake payload"
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "application/pdf"}))
        self.allow_local(server)
        with mock.patch.object(net.shutil, "which", return_value=None):
            obs = WebWorld(self.web_cfg()).observe(
                "fetch", {"url": server.url("/doc.pdf")})

        self.assertEqual(obs.features["kind"], "pdf_unavailable")
        self.assertIs(obs.features["pdf_available"], False)
        self.assertEqual(obs.provenance["extractor"], "pdf_unavailable")
        self.assertEqual(obs.http_status, 200)
        self.assertEqual(obs.content_type, "application/pdf")
        self.assertEqual(obs.raw_sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(obs.features["text_chars"], 0)
        self.assertIn("PDF text extraction is unavailable", obs.content)
        # The observation is still fully addressable for follow-up.
        self.assertEqual(obs.final_url, server.url("/doc.pdf"))

    def test_fetch_disabled_fails_closed_without_a_request(self):
        server = self.start_server(lambda _request: _html("<p>nope</p>"))
        world = WebWorld(self.web_cfg(server, fetch_enabled=False))
        with self.assertRaises(WorldError) as ctx:
            world.observe("fetch", {"url": server.url("/x")})
        self.assertIn("fetch_disabled", str(ctx.exception))
        self.assertIn("fetch_enabled=false", str(ctx.exception))
        self.assertEqual(server.requests, [])

    def test_fetch_structured_error_kinds(self):
        server = self.start_server(lambda request: (
            _Response(200, b"PK\x03\x04", {"Content-Type": "application/zip"})
            if urlsplit(request.path).path == "/zip"
            else _text(b"missing", status=404)))
        self.allow_local(server)
        world = WebWorld(self.web_cfg())
        cases = [
            ("file:///etc/passwd", "blocked_scheme"),
            ("http://10.0.0.1/", "blocked_private"),
            ("http://169.254.169.254/latest/meta-data", "blocked_private"),
            (server.url("/zip"), "unsupported_content_type"),
            (server.url("/missing"), "http_error"),
        ]
        for url, kind in cases:
            with self.subTest(url=url):
                with self.assertRaises(WorldError) as ctx:
                    world.observe("fetch", {"url": url})
                self.assertIn(kind, str(ctx.exception))

    def test_fetch_json_xml_csv_and_text_caps(self):
        responder = lambda request: {
            "/data.json": _json_response({"a": 1, "message": "hello json"}),
            "/feed.xml": _text(b"<root><message>hello xml</message></root>",
                               "application/xml"),
            "/table.csv": _text(b"a,b\n1,2\n", "text/csv"),
        }[urlsplit(request.path).path]
        server = self.start_server(responder)
        self.allow_local(server)
        world = WebWorld(self.web_cfg())
        for path, extractor, needle in (
                ("/data.json", "json", "hello json"),
                ("/feed.xml", "xml", "hello xml"),
                ("/table.csv", "csv", "a,b")):
            with self.subTest(path=path):
                obs = world.observe("fetch", {"url": server.url(path)})
                self.assertEqual(obs.provenance["extractor"], extractor)
                self.assertIn(needle, obs.content)
                self.assertEqual(obs.features["kind"], "ok")

        capped = WebWorld(self.web_cfg(max_text_bytes=16))
        big = self.start_server(lambda _request: _text(b"x" * 5000))
        self.allow_local(big)
        obs = capped.observe("fetch", {"url": big.url("/big")})
        self.assertLessEqual(obs.features["text_chars"], 16)

    def test_fetch_links_are_deduped_and_capped_in_output(self):
        anchors = "".join(f'<a href="https://ref.example/p/{index}">L{index}</a>'
                          for index in range(6))
        server = self.start_server(lambda _request: _html(
            f"<html><title>Many</title><body>{anchors}"
            '<a href="https://ref.example/p/0">again</a></body></html>'))
        self.allow_local(server)
        obs = WebWorld(self.web_cfg(max_links_in_output=3)).observe(
            "fetch", {"url": server.url("/many")})
        self.assertEqual(obs.features["link_count"], 6)
        self.assertEqual(len(obs.features["links"]), 3)
        self.assertEqual(len(obs.provenance["links"]), 3)
        self.assertEqual(len({link for link in obs.features["links"]}), 3)

    def test_fetch_uses_net_core_not_urllib(self):
        result = net.RetrievalResult(
            requested_url="https://example.org/x",
            final_url="https://example.org/x",
            retrieved_at="2026-12-03T00:00:00Z",
            http_status=200, content_type="text/plain", raw_bytes=2,
            raw_sha256="ab" * 32, text="hi", title="", links=(),
            redirect_chain=(), cache_hit=False, kind="ok")
        with mock.patch.object(net, "fetch", return_value=result) as fetch_mock, \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("urllib.request was used")):
            obs = WebWorld(self.web_cfg()).observe(
                "fetch", {"url": "https://example.org/x"})
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertIsInstance(fetch_mock.call_args.args[1], net.HttpPolicy)
        self.assertEqual(obs.final_url, "https://example.org/x")
        self.assertEqual(obs.features["text_chars"], 2)


class WebPolicyTests(unittest.TestCase):
    def test_private_hosts_rejected_without_external_network(self):
        world = WebWorld({"fetch_enabled": True, "max_redirects": 3})
        for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data",
                    "http://10.0.0.1/", "file:///etc/passwd"):
            with self.assertRaises(WorldError):
                world.observe("fetch", {"url": url})

    def test_empty_search_rejected(self):
        with self.assertRaises(WorldError):
            WebWorld({}).observe("search", {"q": "  "})


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def _wiki_payload(title="Mudskipper", pageid=12345, extract=None):
    return {"query": {"pages": [{
        "pageid": pageid,
        "title": title,
        "extract": extract or ("Mudskippers are amphibious fish. " * 12),
        "fullurl": f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
        "categories": [{"title": "Category:Amphibious fish"},
                       {"title": "Category:Gobioidei"}],
    }]}}


def _openalex_payload(word_count=30):
    words = ("mudskippers are amphibious fish that walk on land and use "
             "their pectoral fins to move across mud flats and mangrove "
             "forests during low tide").split()
    words = (words * ((word_count // len(words)) + 1))[:word_count]
    inverted: dict[str, list[int]] = {}
    for position, word in enumerate(words):
        inverted.setdefault(word, []).append(position)
    return {"results": [
        {  # too-short abstract: below the substance floor
            "id": "https://openalex.org/W-short",
            "title": "Too Short",
            "abstract_inverted_index": {"tiny": [0], "abstract": [1]},
            "primary_location": {"landing_page_url":
                                 "https://example.org/short"},
            "topics": [{"display_name": "Ignored"}],
            "publication_year": 2026,
        },
        {  # no addressable URL: cannot be followed
            "title": "No URL",
            "abstract_inverted_index": inverted,
            "primary_location": {},
            "topics": [],
            "publication_year": 2026,
        },
        {  # the only qualifying random work
            "id": "https://openalex.org/W123",
            "doi": "https://doi.org/10.1234/example",
            "title": "  Mudskipper locomotion  ",
            "abstract_inverted_index": inverted,
            "primary_location": {"landing_page_url":
                                 "https://example.org/mudskipper"},
            "topics": [{"display_name": "Amphibious fish"},
                       {"display_name": "Locomotion"}],
            "publication_year": 2026,
        },
    ]}


class DiscoveryParsingTests(unittest.TestCase):
    def test_parses_mediawiki_random_article(self):
        page = _parse_random_page(_wiki_payload())
        self.assertIsNotNone(page)
        self.assertEqual(page["title"], "Mudskipper")
        self.assertEqual(page["pageid"], 12345)
        self.assertEqual(page["url"],
                         "https://en.wikipedia.org/wiki/Mudskipper")
        self.assertEqual(page["categories"],
                         ["Amphibious fish", "Gobioidei"])

    def test_rejects_thin_or_disambiguation_pages(self):
        thin = {"query": {"pages": [{"title": "Empty", "extract": ""}]}}
        self.assertIsNone(_parse_random_page(thin))
        disambiguation = _wiki_payload()
        disambiguation["query"]["pages"][0]["pageprops"] = {
            "disambiguation": ""}
        self.assertIsNone(_parse_random_page(disambiguation))

    def test_deinverts_openalex_abstract(self):
        index = {"mudskippers": [0], "are": [1], "amphibious": [2],
                 "fish": [3]}
        self.assertEqual(_deinvert_abstract(index),
                         "mudskippers are amphibious fish")
        self.assertEqual(_deinvert_abstract(None), "")

    def test_openalex_quality_floor_selects_substantive_addressable_work(self):
        page = _parse_openalex(_openalex_payload(), min_abstract_words=25)
        self.assertIsNotNone(page)
        self.assertEqual(page["title"], "Mudskipper locomotion")
        self.assertEqual(page["url"], "https://example.org/mudskipper")
        self.assertEqual(page["work_id"], "https://openalex.org/W123")
        self.assertEqual(page["doi"], "https://doi.org/10.1234/example")
        self.assertEqual(page["categories"],
                         ["Amphibious fish", "Locomotion"])
        self.assertGreaterEqual(len(page["extract"].split()), 25)

    def test_openalex_with_no_qualifying_work_returns_none(self):
        payload = _openalex_payload()
        payload["results"] = payload["results"][:2]
        self.assertIsNone(_parse_openalex(payload, min_abstract_words=25))


class DiscoveryWorldTests(_NetWorldTestCase):
    def test_wikipedia_random_via_net_fetch_records_provenance(self):
        body = json.dumps(_wiki_payload()).encode("utf-8")
        server = self.start_server(lambda _request: _Response(
            200, body, {"Content-Type": "application/json; charset=utf-8"}))
        self.allow_local(server)
        self.patch_discovery_api("wikipedia", server.url("/w/api.php"))
        world = DiscoveryWorld(self.discovery_cfg(sources=["wikipedia"]))
        obs = world.observe("random", {"source": "wikipedia"})

        self.assertEqual(obs.world, "discover")
        self.assertEqual(obs.trust, "external")
        self.assertIn("UNTRUSTED EXTERNAL DATA", obs.content)
        self.assertIn("Mudskipper", obs.content)
        self.assertIn("Amphibious fish", obs.content)
        article_url = "https://en.wikipedia.org/wiki/Mudskipper"
        self.assertEqual(obs.source, article_url)
        # final_url describes the API response we actually fetched, never the
        # (unfetched) human article URL.
        self.assertEqual(obs.final_url, obs.requested_url)
        self.assertTrue(obs.final_url.startswith(server.url("/w/api.php")))
        self.assertNotEqual(obs.final_url, article_url)
        self.assertTrue(obs.retrieved_at)
        self.assertEqual(obs.http_status, 200)
        self.assertEqual(obs.content_type, "application/json")
        self.assertEqual(obs.raw_sha256, hashlib.sha256(body).hexdigest())
        # A structured citation row must survive for the sampled article; its
        # URL is the article, never the API response actually fetched.
        self.assertEqual(len(obs.sources), 1)
        source = obs.sources[0]
        self.assertEqual(source["rank"], 1)
        self.assertEqual(source["url"], article_url)
        self.assertEqual(source["title"], "Mudskipper")
        self.assertEqual(source["engine"], "Wikipedia")
        self.assertEqual(source["retrieved_at"], obs.retrieved_at)
        self.assertNotEqual(source["url"], obs.final_url)

        self.assertEqual(obs.features["title"], "Mudskipper")
        self.assertEqual(obs.features["category_count"], 2)
        self.assertEqual(obs.features["source"], "wikipedia")
        self.assertEqual(obs.provenance["source"], "wikipedia")
        self.assertEqual(obs.provenance["title"], "Mudskipper")
        self.assertEqual(obs.provenance["url"], article_url)
        self.assertEqual(obs.provenance["article_url"], article_url)
        self.assertEqual(obs.provenance["api_final_url"], obs.final_url)
        self.assertEqual(obs.provenance["requested_url"], obs.requested_url)
        self.assertEqual(obs.provenance["retrieved_at"], obs.retrieved_at)
        self.assertIn("CC BY-SA", obs.provenance["attribution"])
        self.assertEqual(obs.provenance["http_status"], 200)
        self.assertEqual(obs.provenance["raw_sha256"], obs.raw_sha256)
        self.assertIn("retrieved:", obs.content)
        self.assertIn("attribution:", obs.content)

        query = parse_qs(urlsplit(server.requests[0].path).query)
        self.assertEqual(server.paths, ["/w/api.php"])
        self.assertEqual(query["generator"], ["random"])

    def test_openalex_random_via_net_fetch_records_provenance(self):
        server = self.start_server(
            lambda _request: _json_response(_openalex_payload()))
        self.allow_local(server)
        self.patch_discovery_api("openalex", server.url("/works"))
        world = DiscoveryWorld(self.discovery_cfg(sources=["openalex"]))
        obs = world.observe("random", {"source": "openalex"})

        self.assertIn("OpenAlex", obs.content)
        self.assertIn("Mudskipper locomotion", obs.content)
        self.assertEqual(obs.source, "https://example.org/mudskipper")
        self.assertEqual(obs.features["source"], "openalex")
        self.assertEqual(obs.features["category_count"], 2)
        self.assertEqual(obs.provenance["work_id"], "https://openalex.org/W123")
        self.assertEqual(obs.provenance["doi"], "https://doi.org/10.1234/example")
        self.assertEqual(obs.provenance["source"], "openalex")
        self.assertTrue(obs.requested_url.startswith(server.url("/works")))
        self.assertTrue(obs.retrieved_at)
        self.assertEqual(obs.http_status, 200)
        self.assertIn("OpenAlex", obs.provenance["attribution"])
        self.assertEqual(len(obs.sources), 1)
        self.assertEqual(obs.sources[0]["url"], "https://example.org/mudskipper")
        self.assertEqual(obs.sources[0]["engine"], "OpenAlex")
        self.assertEqual(obs.sources[0]["title"], "Mudskipper locomotion")
        self.assertNotEqual(obs.sources[0]["url"], obs.final_url)

        query = parse_qs(urlsplit(server.requests[0].path).query)
        self.assertEqual(query["sample"], ["10"])

    def test_article_url_is_distinct_from_fetched_api_final_url(self):
        body = json.dumps(_wiki_payload()).encode("utf-8")

        def responder(request):
            if urlsplit(request.path).path == "/w/api.php":
                return _Response(302, b"", {"Location": "/w/final.php"})
            return _Response(200, body,
                             {"Content-Type": "application/json; charset=utf-8"})

        server = self.start_server(responder)
        self.allow_local(server)
        self.patch_discovery_api("wikipedia", server.url("/w/api.php"))
        world = DiscoveryWorld(self.discovery_cfg(sources=["wikipedia"]))
        obs = world.observe("random", {"source": "wikipedia"})

        article_url = "https://en.wikipedia.org/wiki/Mudskipper"
        self.assertEqual(obs.source, article_url)
        self.assertEqual(obs.provenance["article_url"], article_url)
        self.assertTrue(obs.requested_url.startswith(server.url("/w/api.php")))
        self.assertEqual(obs.final_url, server.url("/w/final.php"))
        self.assertEqual(obs.provenance["api_final_url"], obs.final_url)
        self.assertNotEqual(obs.final_url, article_url)
        self.assertEqual(obs.http_status, 200)
        self.assertEqual(obs.content_type, "application/json")
        self.assertEqual(obs.raw_sha256, hashlib.sha256(body).hexdigest())

    def test_explicit_source_is_confined_to_configured_allowlist(self):
        world = _ScriptedDiscovery(
            [], cfg={"enabled": True, "sources": ["wikipedia"], "attempts": 1})
        with self.assertRaises(WorldError) as ctx:
            world.observe("random", {"source": "openalex"})
        self.assertIn("not allowed", str(ctx.exception))
        self.assertIn("wikipedia", str(ctx.exception))
        self.assertEqual(world.calls, 0)

        with self.assertRaises(WorldError) as ctx:
            world.observe("random", {"source": "not-a-source"})
        self.assertIn("unknown discovery source", str(ctx.exception))
        self.assertEqual(world.calls, 0)

    def test_discovery_network_errors_are_structured(self):
        server = self.start_server(lambda _request: _text(b"no", status=403))
        self.allow_local(server)
        self.patch_discovery_api("wikipedia", server.url("/w/api.php"))
        world = DiscoveryWorld(self.discovery_cfg(attempts=1))
        with self.assertRaises(WorldError) as ctx:
            world.observe("random", {"source": "wikipedia"})
        self.assertIn("http_error", str(ctx.exception))
        self.assertIn("after 1 attempts", str(ctx.exception))

    def test_discovery_uses_net_fetch_not_urllib(self):
        body = json.dumps(_wiki_payload()).encode("utf-8")
        result = net.RetrievalResult(
            requested_url="https://example.org/w/api.php",
            final_url="https://example.org/w/api.php",
            retrieved_at="2026-12-03T00:00:00Z",
            http_status=200, content_type="application/json", raw_bytes=len(body),
            raw_sha256=hashlib.sha256(body).hexdigest(), text=body.decode(),
            title="", links=(), redirect_chain=(), cache_hit=False, kind="ok")
        with mock.patch.object(net, "fetch", return_value=result) as fetch_mock, \
                mock.patch("urllib.request.urlopen",
                           side_effect=AssertionError("urllib.request was used")):
            world = DiscoveryWorld(self.discovery_cfg(sources=["wikipedia"]))
            obs = world.observe("random", {"source": "wikipedia"})
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertIsInstance(fetch_mock.call_args.args[1], net.HttpPolicy)
        self.assertGreaterEqual(fetch_mock.call_args.args[1].max_text_bytes,
                                len(body))
        self.assertEqual(obs.provenance["title"], "Mudskipper")

    def test_discovery_retries_past_unusable_material(self):
        world = _ScriptedDiscovery([(None, {}), (_page("Mudskipper"), _meta())])
        obs = world.observe("random", {"source": "wikipedia"})
        self.assertEqual(world.calls, 2)
        self.assertEqual(obs.features["title"], "Mudskipper")

    def test_discovery_gives_up_after_bounded_attempts(self):
        world = _ScriptedDiscovery(
            [(None, {}), (None, {}), (None, {})],
            cfg={"enabled": True, "attempts": 2})
        with self.assertRaises(WorldError) as ctx:
            world.observe("random", {"source": "wikipedia"})
        self.assertEqual(world.calls, 2)
        self.assertIn("after 2 attempts", str(ctx.exception))

    def test_discovery_retries_errors_and_dedupes_seen_material(self):
        first = _page("First", dedupe_key="wiki:1")
        second = _page("Second", dedupe_key="wiki:2")
        world = _ScriptedDiscovery([
            WorldError("transient failure"),
            (first, _meta()),
            (first, _meta()),
            (second, _meta()),
        ])
        obs1 = world.observe("random", {"source": "wikipedia"})
        self.assertEqual(obs1.features["title"], "First")
        obs2 = world.observe("random", {"source": "wikipedia"})
        self.assertEqual(obs2.features["title"], "Second")
        self.assertEqual(world.calls, 4)

    def test_unknown_source_and_disabled_are_rejected(self):
        with self.assertRaises(WorldError):
            DiscoveryWorld({"enabled": True}).observe(
                "random", {"source": "nope"})
        with self.assertRaises(WorldError):
            DiscoveryWorld({"enabled": False}).observe("random")

    def test_discover_tool_is_advertised(self):
        tools = {t["function"]["name"]: t for t in tool_schemas()}
        self.assertIn("discover", tools)
        enum = tools["discover"]["function"]["parameters"]["properties"]["source"]["enum"]
        self.assertEqual(enum, ["wikipedia", "openalex"])

    def test_discovery_advertises_added_source(self):
        actions = DiscoveryWorld({"enabled": True}).actions()
        self.assertEqual(actions[0]["name"], "random")
        self.assertIn("wikipedia", actions[0]["params"]["source"])
        self.assertIn("openalex", actions[0]["params"]["source"])


def _page(title: str, *, dedupe_key: str | None = None) -> dict:
    return {
        "pageid": None,
        "title": title,
        "extract": title + " " + ("substantive text " * 20),
        "url": f"https://example.org/{title.lower()}",
        "categories": ["Example"],
        "dedupe_key": dedupe_key or f"wiki:{title}",
    }


def _meta() -> dict:
    return {
        "requested_url": "https://example.org/api",
        "api_final_url": "https://example.org/api",
        "retrieved_at": "2026-12-03T00:00:00Z",
        "http_status": 200,
        "content_type": "application/json",
        "raw_sha256": "ab" * 32,
    }


class _ScriptedDiscovery(DiscoveryWorld):
    """Subclass seam: replace the network fetch with a scripted sequence."""

    def __init__(self, results, cfg=None):
        super().__init__(cfg or {"enabled": True, "attempts": 3})
        self.results = list(results)
        self.calls = 0

    def _fetch_source(self, spec):
        self.calls += 1
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


if __name__ == "__main__":
    unittest.main()
