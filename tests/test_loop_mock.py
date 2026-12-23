from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochujang import util
from gochujang.backend import BackendError, ChatResult, MockBackend, ToolCall
from gochujang.cli import _wait_between_sessions, main
from gochujang.config import DEFAULTS, load as load_config
from gochujang.db import Store
from gochujang.loop import (
    BRIEF_OBSERVATIONS_PER_SOURCE,
    FREE_SYSTEM_TEMPLATE,
    SessionRunner,
    _git_commit,
    _meaningful_observation_ids,
    _select_brief_observations,
    record_missing_checkpoint,
)
from gochujang.mock_session import demo_responses
from gochujang.server import ServerManager, proc_start_ticks
from gochujang.tools import FREE_TOOL_NAMES, SessionTools
from gochujang.worlds import DiscoveryWorld, Observation, build_registry


class ResearchScriptedBackend(MockBackend):
    """Scripted backend whose recorded provenance is research, not mock.

    The continuity tests exercise ordinary research sessions; the scripted
    transport must not make them look like mock plumbing sessions, which the
    shared research predicate legitimately excludes from briefs.
    """

    def describe(self):
        meta = super().describe()
        meta["kind"] = "test"
        return meta


class MockLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _run(self):
        backend = ResearchScriptedBackend(demo_responses())
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        return result, backend

    def test_mock_session_records_a_full_trail(self):
        result, _ = self._run()
        self.assertEqual(result["state"], "finished", result)
        self.assertGreaterEqual(result["counts"]["steps"], 8)
        self.assertGreaterEqual(result["counts"]["observations"], 3)
        self.assertEqual(result["counts"]["questions"], 1)
        self.assertEqual(result["counts"]["theories"], 1)
        self.assertEqual(result["counts"]["predictions"], 1)
        self.assertEqual(result["counts"]["experiments"], 1)
        self.assertGreaterEqual(result["counts"]["artifacts"], 1)
        episodes = self.store.recent_episodes(1)
        self.assertTrue(episodes)
        self.assertIn("Mock loop", episodes[0]["title"])
        preds = self.store.all("SELECT * FROM predictions")
        self.assertEqual(preds[0]["resolved"], 1)
        self.assertTrue((self.paths.experiments_state).is_dir())
        # status exports exist in state/ and come from harness state
        self.assertTrue(self.paths.status_json.exists())

    def test_session_leaves_no_status_or_feed_in_workspace(self):
        self._run()
        self.assertTrue(self.paths.status_json.exists())
        self.assertTrue(self.paths.status_md.exists())
        self.assertTrue(self.paths.feed_md.exists())
        self.assertFalse((self.paths.lab_out / "status.json").exists())
        self.assertFalse((self.paths.lab_out / "status.md").exists())
        self.assertFalse((self.paths.lab_out / "feed.md").exists())

    def test_journal_export_records_model_turns_and_tools(self):
        self._run()
        from gochujang.status import render_journal

        text, sid = render_journal(self.store)
        self.assertTrue(sid)
        self.assertIn("model turn", text)
        self.assertIn("world_observe", text)
        self.assertTrue((self.paths.state / "journal.md").exists())

    def test_second_session_retrieves_first_episode(self):
        self._run()
        first = self.store.recent_episodes(1)[0]["title"]
        _, backend2 = self._run()
        brief = backend2.calls[0]["messages"][1]["content"]
        self.assertIn("# Restored state", brief)
        self.assertIn(first, brief)

    def test_experiment_run_is_idempotent(self):
        self._run()
        eid = self.store.all("SELECT id FROM experiments")[0]["id"]
        sid = self.store.all("SELECT id FROM sessions ORDER BY started_at")[0]["id"]
        tools = SessionTools(paths=self.paths, cfg=self.cfg, store=self.store,
                             registry=self.registry, session_id=sid,
                             budgets=self.cfg.get("budgets", {}))
        first = tools.dispatch("experiment_run", {"experiment_id": eid})
        second = tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertTrue(second.get("cached"), second)
        self.assertEqual(first.get("metrics"), second.get("metrics"))
        runs = self.store.all("SELECT * FROM experiment_runs WHERE experiment_id=?", (eid,))
        self.assertEqual(len(runs), 1)


class FlakyBackend:
    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"kind": "flaky", "model": "mock"}

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise BackendError("Failed to parse tool call arguments as JSON: bad string")
        return ChatResult(tool_calls=[ToolCall("1", "finish", '{"reason":"recovered"}',
                                               {"reason": "recovered"})])


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_malformed_model_tool_call_is_retried_once(self):
        backend = FlakyBackend()
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(backend.calls, 2)
        errors = self.store.all("SELECT * FROM steps WHERE kind='chat_error'")
        self.assertEqual(len(errors), 1)

    def test_fallback_episode_keeps_recent_tool_output(self):
        import json
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.next_step(sid, "action", "python_run", "completed", {
            "args": json.dumps({"path": "fit.py"}),
            "result": json.dumps({"exit_code": 0, "stdout": "y1 coef = [1.4, -0.9]"}),
        })
        eid = record_missing_checkpoint(self.store, self.paths, sid, "model_error")
        episode = self.store.one("SELECT * FROM episodes WHERE id=?", (eid,))
        self.assertIn("y1 coef", episode["summary"])
        self.assertIn("Recent actions", episode["summary"])


class BudgetConsolidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_checkpoint_and_finish_allowed_after_tool_budget(self):
        script = []
        for _ in range(4):
            script.append({"tool_calls": [
                {"name": "world_list", "arguments": {}} for _ in range(6)]})
        script.append({"tool_calls": [
            {"name": "checkpoint", "arguments": {
                "title": "late checkpoint", "summary": "recorded after the tool budget"},
            },
            {"name": "finish", "arguments": {"reason": "done"}},
        ]})
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=MockBackend(script), registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        episodes = self.store.recent_episodes(1)
        self.assertIn("late checkpoint", episodes[0]["title"])
        self.assertNotIn("Session without accepted checkpoint", episodes[0]["title"])

    def test_recovered_rejected_checkpoint_preserves_model_text(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        import json
        detail = {
            "args": json.dumps({"title": "x", "summary": "model summary here",
                                "outcome": "partial", "next_steps": "do better"}),
            "result": json.dumps({"error": "tool-call budget exhausted"}),
        }
        self.store.next_step(sid, "action", "checkpoint", "completed", detail)
        eid = record_missing_checkpoint(self.store, self.paths, sid,
                                        "budget_exhausted", source="recover")
        episode = self.store.one("SELECT * FROM episodes WHERE id=?", (eid,))
        self.assertIn("MODEL SUMMARY: model summary here", episode["summary"])
        self.assertEqual(episode["outcome"], "partial")
        self.assertEqual(episode["causal_summary"], "do better")
        # idempotent recovery
        again = record_missing_checkpoint(self.store, self.paths, sid,
                                          "budget_exhausted", source="recover")
        self.assertEqual(again, eid)


class TextOnlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _runner(self, script, mode="open"):
        backend = MockBackend(script)
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode=mode, trigger="test")
        return runner, backend

    def test_text_only_turn_forces_a_tool_next(self):
        script = [
            {"content": "I am thinking about the grid."},
            {"tool_calls": [
                {"name": "checkpoint", "arguments": {"title": "t", "summary": "s"}},
                {"name": "finish", "arguments": {"reason": "done"}},
            ]},
        ]
        runner, backend = self._runner(script)
        result = runner.run()
        self.assertEqual(result["state"], "finished")
        self.assertEqual(backend.calls[1]["tool_choice"], "required")
        self.assertFalse(backend.calls[1]["thinking"])
        self.assertLessEqual(backend.calls[1]["max_tokens"], 1024)
        self.assertEqual(result["text_only_turns"], 0)

    def test_two_text_only_turns_trigger_forced_finalization(self):
        runner, backend = self._runner([
            {"content": "first analysis"},
            {"content": "second analysis"},
        ])
        result = runner.run()
        # Prose no longer consumes the reserved turn.  The harness makes one
        # forced, administrative final call; without a checkpoint the session
        # still ends honestly as budget_exhausted.
        self.assertEqual(result["state"], "budget_exhausted")
        self.assertEqual(result["text_only_turns"], 2)
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(backend.calls[-1]["tool_choice"], "required")
        self.assertFalse(backend.calls[-1]["thinking"])
        episode = self.store.recent_episodes(1)[0]
        self.assertIn("Model text", episode["summary"])
        self.assertIn("second analysis", episode["summary"])

    def test_final_model_turn_is_reserved_for_checkpoint(self) -> None:
        self.cfg.data.setdefault("session", {})["max_model_turns"] = 3
        runner, backend = self._runner([
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "work one"}}]},
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "work two"}}]},
            {"tool_calls": [
                {"name": "checkpoint",
                 "arguments": {"title": "reserved", "summary": "recorded"}},
                {"name": "finish", "arguments": {"reason": "done"}},
            ]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        # The total model-call budget is unchanged: two working turns plus the
        # reserved final turn.
        self.assertEqual(result["model_calls"], 3)
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(backend.calls[-1]["tool_choice"], "required")
        self.assertFalse(backend.calls[-1]["thinking"])
        self.assertEqual(
            [tool["function"]["name"] for tool in backend.calls[-1]["tools"]],
            ["checkpoint"])
        final_text = " ".join(
            str(message.get("content") or "")
            for message in backend.calls[-1]["messages"]
            if message.get("role") == "user")
        self.assertIn("Final reserved model turn", final_text)
        self.assertEqual(self.store.recent_episodes(1)[0]["title"], "reserved")

    def test_final_turn_has_reserved_token_capacity(self) -> None:
        self.cfg.data.setdefault("session", {})["max_model_turns"] = 4
        self.cfg.data.setdefault("budgets", {})["completion_tokens_hard"] = 1000
        self.cfg.data["budgets"]["finalization_tokens"] = 400
        runner, backend = self._runner([
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "used the working budget"}}],
             "usage": {"completion_tokens": 600}},
            {"tool_calls": [
                {"name": "checkpoint",
                 "arguments": {"title": "token reserve", "summary": "recorded"}},
                {"name": "finish", "arguments": {"reason": "done"}},
            ]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        # The second call is the reserved final turn: ordinary work stopped at
        # 1000 - 400 tokens, leaving the full reserve for checkpointing.
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(backend.calls[1]["tool_choice"], "required")
        self.assertFalse(backend.calls[1]["thinking"])
        self.assertEqual(
            [tool["function"]["name"] for tool in backend.calls[1]["tools"]],
            ["checkpoint"])
        self.assertGreaterEqual(backend.calls[1]["max_tokens"], 400)
        self.assertEqual(self.store.recent_episodes(1)[0]["title"],
                         "token reserve")

    def test_final_turn_refuses_ordinary_work(self) -> None:
        self.cfg.data.setdefault("session", {})["max_model_turns"] = 3
        runner, backend = self._runner([
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "work one"}}]},
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "work two"}}]},
            {"tool_calls": [{"name": "research_note",
                             "arguments": {"text": "not on the final turn"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "budget_exhausted", result)
        # A refused ordinary call is not followed by another model turn.
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(result["model_calls"], 3)
        refused = self.store.all(
            "SELECT detail_json FROM steps WHERE kind='research_note' "
            "ORDER BY n DESC LIMIT 1")
        self.assertTrue(refused)
        detail = json.loads(refused[0]["detail_json"])
        self.assertIn("final reserved turn", detail["result"])

    def test_unrecorded_model_text_is_preserved_in_fallback_episode(self):
        runner, _ = self._runner([
            {"content": "unrecorded analysis: corner second difference -0.45"},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished")
        episode = self.store.recent_episodes(1)[0]
        self.assertIn("unrecorded analysis", episode["summary"])
        self.assertIn("Model text", episode["summary"])

    def test_brief_includes_recent_observations_and_omits_heldout(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        normal = self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={"x": 0.25, "y": -0.5}, content="a normal draw",
            features={"y1": 1.25, "y2": -0.5}, source="test", trust="harness")
        held = self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={"x": 0.75, "y": 0.5}, content="a held-out draw",
            features={"y1": 0.75, "y2": 0.5}, source="test", trust="harness",
            is_heldout=True)
        runner, backend = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "inspect"}}]}])
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertIn("Recent observations", brief)
        self.assertIn(normal, brief)
        self.assertNotIn(held, brief)
        self.assertIn("Budget:", brief)

    def test_session_writes_machine_readable_observation_export(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        oid = self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={"x": 0.25, "y": -0.5}, content="a normal draw",
            features={"y1": 1.25, "y2": -0.5}, source="test", trust="harness")
        runner, backend = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "inspect"}}]}])
        runner.run()
        path = self.paths.lab_in / "observations.json"
        self.assertTrue(path.exists())
        data = json.loads(path.read_text())
        self.assertIn(oid, [row["id"] for row in data["observations"]])
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertIn("/in/observations.json", brief)

    def test_observation_export_refuses_symlinked_lab_in_directory(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={}, content="an observation", features={},
            source="test", trust="harness")
        runner, _ = self._runner([])
        host = Path(self.tmp.name) / "host-in"
        host.mkdir()
        shutil.rmtree(self.paths.lab_in)
        self.paths.lab_in.symlink_to(host, target_is_directory=True)
        with self.assertRaises(util.UnsafePathError):
            runner._write_observation_export()
        self.assertFalse((host / "observations.json").exists())

    def test_observation_export_refuses_symlinked_export_file(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={}, content="an observation", features={},
            source="test", trust="harness")
        runner, _ = self._runner([])
        host = Path(self.tmp.name) / "host-observations.json"
        host.write_text('{"host": "untouched"}')
        (self.paths.lab_in / "observations.json").symlink_to(host)
        with self.assertRaises(util.UnsafePathError):
            runner._write_observation_export()
        self.assertEqual(host.read_text(), '{"host": "untouched"}')

    def test_model_text_digest_skips_chat_errors(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.next_step(sid, "model", "chat", "completed", {
            "content": "useful analysis before the errors",
            "reasoning_excerpt": ""})
        for _ in range(4):
            self.store.next_step(sid, "model", "chat_error", "failed", {
                "error": "model HTTP 500: malformed tool arguments"})
        eid = record_missing_checkpoint(self.store, self.paths, sid, "model_error")
        episode = self.store.one("SELECT * FROM episodes WHERE id=?", (eid,))
        self.assertIn("useful analysis before the errors", episode["summary"])

    def test_mock_session_records_do_not_enter_the_brief(self):
        mock_sid = self.store.create_session(
            mode="open", trigger="mock", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        qid = self.store.add_question(session_id=mock_sid,
                                      text="mock question about probes")
        self.store.add_theory(session_id=mock_sid, question_id=qid,
                              statement="mock theory about linearity")
        mock_obs = self.store.add_observation(
            session_id=mock_sid, world="synthetic", action="probe",
            action_json={"x": 0.1, "y": 0.1}, content="mock draw",
            features={"y1": 0.1, "y2": 0.1}, source="mock", trust="harness")
        self.store.add_episode(session_id=mock_sid, title="Mock plumbing episode",
                               summary="scripted run, not research")
        runner, backend = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "inspect"}}]}])
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("mock question", brief)
        self.assertNotIn("mock theory", brief)
        self.assertNotIn(mock_obs, brief)
        self.assertNotIn("Mock plumbing episode", brief)

    def test_wander_uses_an_independent_context_and_records_the_sample(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_episode(session_id=sid, title="Prior agenda episode",
                               summary="This must not be in a wander brief.")

        class FakeDiscovery(DiscoveryWorld):
            def _fetch_json(self, spec):
                return {"query": {"pages": [{
                    "pageid": 7,
                    "title": "Test Sample",
                    "extract": "An unfamiliar sample. " * 12,
                    "fullurl": "https://en.wikipedia.org/wiki/Test_Sample",
                    "categories": [],
                }]}}, "https://en.wikipedia.org/w/api.php"

        self.registry.worlds["discover"] = FakeDiscovery({"enabled": True})
        runner, backend = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}],
            mode="wander")
        result = runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertIn("Independent context", brief)
        self.assertIn("Test Sample", brief)
        self.assertNotIn("Prior agenda episode", brief)
        self.assertEqual(result["state"], "finished")
        row = self.store.one("SELECT * FROM observations WHERE world='discover'")
        self.assertIsNotNone(row)
        session = self.store.get_session(result["session_id"])
        self.assertEqual(session["mode"], "wander")


class FakeWebWorld:
    """Web world that never touches the network."""

    name = "web"
    description = "fake web"
    trust = "external"

    def __init__(self, content: str = "fake web body " * 20,
                 raw_bytes: int | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.content = content
        self.raw_bytes = raw_bytes

    def actions(self):
        return [{"name": "search", "params": {"q": "str"}},
                {"name": "fetch", "params": {"url": "URL"}}]

    def observe(self, action, params=None, *, heldout=False):
        self.calls.append((action, dict(params or {})))
        return Observation(
            world="web", action=action, content=self.content,
            features={"text_chars": len(self.content)},
            source="https://example.test/page", trust="external",
            action_params=dict(params or {}),
            provenance=({"raw_bytes": self.raw_bytes}
                        if self.raw_bytes is not None else {}))


class FakeDiscoveryWorld:
    """Discovery world with deterministic content and no network access."""

    name = "discover"
    description = "fake discovery"
    trust = "external"

    def __init__(self, content: str = "A harness-sampled unfamiliar article. " * 4):
        self.calls = 0
        self.content = content

    def actions(self):
        return [{"name": "random", "params": {}}]

    def observe(self, action, params=None, *, heldout=False):
        self.calls += 1
        return Observation(
            world="discover", action="random", content=self.content,
            features={"text_chars": len(self.content)},
            source="https://example.test/discovered", trust="external",
            action_params={"source": "wikipedia"})


class ConfigContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_web_defaults_and_synthetic_demotion_default(self):
        cfg = load_config(self.paths)
        self.assertTrue(cfg.get("web.search_enabled"))
        self.assertTrue(cfg.get("web.fetch_enabled"))
        self.assertEqual(cfg.get("web.timeout_s"), 15)
        self.assertEqual(cfg.get("web.max_redirects"), 3)
        self.assertEqual(cfg.get("web.max_raw_bytes"), 2097152)
        self.assertEqual(cfg.get("web.max_text_bytes"), 20480)
        self.assertEqual(cfg.get("web.search_results"), 6)
        self.assertEqual(cfg.get("web.max_query_chars"), 300)
        self.assertEqual(cfg.get("web.cache_ttl_s"), 900)
        self.assertEqual(cfg.get("web.cache_max_bytes"), 33554432)
        self.assertEqual(cfg.get("web.per_domain_min_interval_s"), 1.0)
        self.assertEqual(cfg.get("web.max_downloads_per_session"), 40)
        self.assertEqual(cfg.get("web.max_download_bytes_per_session"), 52428800)
        self.assertEqual(cfg.get("web.user_agent"),
                         "gochujang/0.1 (+https://gochujang.erik-schuetze.dev)")
        self.assertFalse(cfg.get("synthetic.available_in_open"))
        # Harness discovery samples may use either supported provider.
        self.assertEqual(cfg.get("discovery.sources"), ["wikipedia", "openalex"])
        # Dead config removed rather than left as a knob that does nothing.
        self.assertIsNone(cfg.get("session.wander_every_sessions"))

    def test_out_of_range_values_are_clamped_and_missing_keys_default(self):
        (self.paths.config / "gochujang.toml").write_text("""
[web]
search_enabled = "false"
fetch_enabled = "true"
timeout_s = 0
max_redirects = 999
max_raw_bytes = 1
max_text_bytes = 1
search_results = 0
max_query_chars = 0
cache_ttl_s = -5
cache_max_bytes = -1
per_domain_min_interval_s = -1
max_downloads_per_session = -1
max_download_bytes_per_session = -1
user_agent = "   "
""")
        cfg = load_config(self.paths)
        self.assertFalse(cfg.get("web.search_enabled"))
        self.assertTrue(cfg.get("web.fetch_enabled"))
        self.assertEqual(cfg.get("web.timeout_s"), 1.0)
        self.assertEqual(cfg.get("web.max_redirects"), 20)
        self.assertEqual(cfg.get("web.max_raw_bytes"), 1024)
        self.assertEqual(cfg.get("web.max_text_bytes"), 256)
        self.assertEqual(cfg.get("web.search_results"), 1)
        self.assertEqual(cfg.get("web.max_query_chars"), 1)
        self.assertEqual(cfg.get("web.cache_ttl_s"), 0)
        self.assertEqual(cfg.get("web.cache_max_bytes"), 0)
        self.assertEqual(cfg.get("web.per_domain_min_interval_s"), 0.0)
        self.assertEqual(cfg.get("web.max_downloads_per_session"), 0)
        self.assertEqual(cfg.get("web.max_download_bytes_per_session"), 0)
        self.assertEqual(cfg.get("web.user_agent"),
                         "gochujang/0.1 (+https://gochujang.erik-schuetze.dev)")
        # Keys absent from an old file keep their defaults.
        self.assertEqual(cfg.get("web.searxng"), "http://127.0.0.1:8080")
        self.assertFalse(cfg.get("synthetic.available_in_open"))

    def test_local_toml_overrides_tracked_config(self) -> None:
        (self.paths.config / "local.toml").write_text("""
[web]
searxng = "http://192.0.2.10:8080"

[api]
allowed_networks = ["192.0.2.0/24"]
""")
        cfg = load_config(self.paths)
        self.assertEqual(cfg.get("web.searxng"), "http://192.0.2.10:8080")
        self.assertEqual(cfg.get("api.allowed_networks"), ["192.0.2.0/24"])
        # Tracked defaults still apply everywhere else.
        self.assertEqual(cfg.get("budgets.tool_calls_hard"), 24)

    def test_non_dict_sections_fall_back_to_defaults(self) -> None:
        (self.paths.config / "gochujang.toml").write_text("""
web = "not a table"
discovery = "not a table"
budgets = 7
session = 5
sandbox = "on"

[synthetic]
available_in_open = "true"
""")
        cfg = load_config(self.paths)
        # Full defaults, not just the clamped numeric subset.
        self.assertEqual(cfg.get("web.searxng"), "http://127.0.0.1:8080")
        self.assertTrue(cfg.get("web.search_enabled"))
        self.assertEqual(cfg.get("web.max_download_bytes_per_session"), 52428800)
        self.assertTrue(cfg.get("discovery.enabled"))
        self.assertEqual(cfg.get("discovery.sources"), ["wikipedia", "openalex"])
        self.assertEqual(cfg.get("budgets.model_calls_hard"), 10)
        self.assertEqual(cfg.get("budgets.tool_calls_hard"), 24)
        self.assertEqual(cfg.get("session.max_model_turns"), 10)
        self.assertFalse(cfg.get("sandbox.require_cgroup"))
        # A non-table section cannot smuggle a malformed consumer value in.
        self.assertTrue(cfg.get("synthetic.available_in_open"))

    def test_invalid_budgets_are_clamped_instead_of_raising(self) -> None:
        (self.paths.config / "gochujang.toml").write_text("""
[budgets]
model_calls_hard = "many"
tool_calls_hard = -5
session_wall_hard_s = "soon"
text_only_retry_tokens = 0
text_only_turns_hard = 999
""")
        cfg = load_config(self.paths)
        # Unparseable values fall back to their documented defaults; numeric
        # out-of-range values clamp to the nearest bound.
        self.assertEqual(cfg.get("budgets.model_calls_hard"), 10)
        self.assertEqual(cfg.get("budgets.tool_calls_hard"), 1)
        self.assertEqual(cfg.get("budgets.session_wall_hard_s"), 1800)
        self.assertEqual(cfg.get("budgets.text_only_retry_tokens"), 64)
        self.assertEqual(cfg.get("budgets.text_only_turns_hard"), 100)
        # The loop converts these before its try block; a bad file must not
        # produce a traceback there.
        self.assertIsInstance(cfg.get("budgets.tool_calls_hard"), int)

    def test_sandbox_require_cgroup_baseline_and_is_consumed(self) -> None:
        # The workstation baseline requires cgroups, while the code default
        # stays false so hosts without usable cgroups can run best-effort.
        cfg = load_config(self.paths)
        self.assertTrue(cfg.get("sandbox.require_cgroup"))
        self.assertFalse(DEFAULTS["sandbox"]["require_cgroup"])
        (self.paths.config / "gochujang.toml").write_text("""
[sandbox]
require_cgroup = "true"
""")
        self.assertTrue(load_config(self.paths).get("sandbox.require_cgroup"))
        # The shipped configuration documents the knob explicitly.
        shipped = (REPO / "config" / "gochujang.toml").read_text()
        self.assertIn("require_cgroup = true", shipped)


class EffortConfigTests(unittest.TestCase):
    def test_loop_uses_configured_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            cfg = load_config(paths)
            cfg.data["server"]["reasoning_effort"] = "low"
            store = Store(paths)
            store.migrate()
            try:
                registry = build_registry(paths, cfg)
                backend = MockBackend([
                    {"tool_calls": [{"name": "finish",
                                     "arguments": {"reason": "done"}}]}])
                runner = SessionRunner(paths=paths, cfg=cfg, store=store,
                                       backend=backend, registry=registry,
                                       mode="open", trigger="test")
                runner.run()
                self.assertTrue(backend.calls)
                self.assertTrue(all(call["effort"] == "low"
                                    for call in backend.calls))
            finally:
                store.close()


class BatchRunTests(unittest.TestCase):
    def test_mock_batch_runs_each_session_and_keeps_the_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                code = main(["--root", str(paths.root), "run", "--mock",
                             "--batch", "2"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(out.getvalue().count('"session_id"'), 2)
            store = Store(paths)
            try:
                count = store.all("SELECT COUNT(*) AS n FROM sessions")[0]["n"]
            finally:
                store.close()
            self.assertEqual(count, 2)

    def test_batch_size_must_be_positive(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["run", "--mock", "--batch", "0"])

    def test_stop_flag_interrupts_the_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stop = Path(tmp) / "STOP"
            paths = SimpleNamespace(stop_flag=stop,
                                    pause_flag=Path(tmp) / "PAUSE")
            stop.write_text("")
            self.assertFalse(_wait_between_sessions(paths, 2.0))


class WebPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _runner(self, script, mode="open"):
        backend = MockBackend(script)
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode=mode, trigger="test")
        return runner, backend

    def _step_results(self, kind):
        out = []
        rows = self.store.all(
            "SELECT detail_json FROM steps WHERE kind=? ORDER BY n", (kind,))
        for row in rows:
            detail = json.loads(row["detail_json"])
            out.append(json.loads(detail.get("result") or "{}"))
        return out

    def test_ordinary_search_runs_without_approval(self):
        fake = FakeWebWorld()
        self.registry.worlds["web"] = fake
        runner, backend = self._runner([
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "bounded"}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], "search")
        self.assertEqual(result["web"]["downloads"], 1)
        self.assertGreater(result["web"]["bytes"], 0)
        user_text = " ".join(
            str(m.get("content") or "")
            for m in backend.calls[-1]["messages"] if m["role"] == "user").lower()
        self.assertNotIn("approval", user_text)
        self.assertNotIn("approve", user_text)

    def test_download_budget_exhaustion_returns_a_clean_tool_error(self):
        self.cfg.data["web"]["max_downloads_per_session"] = 1
        fake = FakeWebWorld()
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "one"}}]},
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "two"}}]},
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "three"}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(result["web"]["downloads"], 1)
        errors = [r.get("error", "") for r in self._step_results("web_search")]
        self.assertTrue(any("budget exhausted" in e for e in errors), errors)

    def test_byte_budget_exhaustion_returns_a_clean_tool_error(self):
        self.cfg.data["web"]["max_download_bytes_per_session"] = 10
        fake = FakeWebWorld(content="x" * 400)
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "web_fetch",
                             "arguments": {"url": "https://example.test/a"}}]},
            {"tool_calls": [{"name": "web_fetch",
                             "arguments": {"url": "https://example.test/b"}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(len(fake.calls), 1)
        errors = [r.get("error", "") for r in self._step_results("web_fetch")]
        self.assertTrue(any("byte budget exhausted" in e for e in errors), errors)

    def test_web_budget_charges_raw_download_not_extracted_text(self):
        # A large body that extracts to a tiny amount of text must be charged
        # at its raw size (provenance.raw_bytes), not at len(content).
        raw_size = 2 * 1024 * 1024
        self.cfg.data["web"]["max_download_bytes_per_session"] = 1024 * 1024
        fake = FakeWebWorld(content="tiny extracted text", raw_bytes=raw_size)
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "web_fetch",
                             "arguments": {"url": "https://example.test/big"}}]},
            {"tool_calls": [{"name": "web_fetch",
                             "arguments": {"url": "https://example.test/next"}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(result["web"]["downloads"], 1)
        self.assertEqual(result["web"]["bytes"], raw_size)
        errors = [r.get("error", "") for r in self._step_results("web_fetch")]
        self.assertTrue(any("byte budget exhausted" in e for e in errors), errors)

    def test_web_budget_reads_persisted_observation_provenance(self):
        # world_observe results do not carry provenance in the tool payload;
        # the accounting path must recover raw_bytes from the stored row.
        fake = FakeWebWorld(content="tiny extracted text")
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([])
        oid = self.store.add_observation(
            session_id=None, world="web", action="fetch", action_json={},
            content="tiny extracted text", features={"text_chars": 19},
            source="https://example.test/big", trust="external",
            requested_url="https://example.test/big",
            final_url="https://example.test/big",
            provenance={"raw_bytes": 3 * 1024 * 1024})
        runner._account_web_result(
            "web_fetch", {}, {"observation_id": oid,
                              "content": "tiny extracted text",
                              "features": {"text_chars": 19}})
        self.assertEqual(runner.web_used["bytes"], 3 * 1024 * 1024)

    def test_disabled_search_fails_closed(self):
        self.cfg.data["web"]["search_enabled"] = False
        fake = FakeWebWorld()
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "blocked"}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(fake.calls, [])
        errors = [r.get("error", "") for r in self._step_results("web_search")]
        self.assertTrue(any("disabled by policy" in e for e in errors), errors)

    def test_world_observe_web_calls_share_the_budget(self):
        self.cfg.data["web"]["max_downloads_per_session"] = 1
        fake = FakeWebWorld()
        self.registry.worlds["web"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "web_search", "arguments": {"q": "first"}}]},
            {"tool_calls": [{"name": "world_observe", "arguments": {
                "world": "web", "action": "search", "params": {"q": "second"}}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(len(fake.calls), 1)
        errors = [r.get("error", "") for r in self._step_results("world_observe")]
        self.assertTrue(any("budget exhausted" in e for e in errors), errors)

    def test_wander_discovery_sample_counts_against_the_budget(self):
        self.cfg.data["web"]["max_downloads_per_session"] = 1
        fake = FakeDiscoveryWorld()
        self.registry.worlds["discover"] = fake
        runner, _ = self._runner([
            {"tool_calls": [{"name": "discover", "arguments": {}}]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ], mode="wander")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        # The wander prompt used the only download; the model's discover call
        # was refused rather than sampled again.
        self.assertEqual(fake.calls, 1)
        self.assertEqual(result["web"]["downloads"], 1)
        self.assertGreater(result["web"]["bytes"], 0)
        count = self.store.one(
            "SELECT COUNT(*) AS n FROM observations WHERE world='discover'")["n"]
        self.assertEqual(count, 1)
        errors = [r.get("error", "") for r in self._step_results("discover")]
        self.assertTrue(any("budget exhausted" in e for e in errors), errors)

    def test_disabled_discovery_skips_the_wander_sample(self):
        self.cfg.data["discovery"]["enabled"] = False
        fake = FakeDiscoveryWorld()
        self.registry.worlds["discover"] = fake
        runner, backend = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ], mode="wander")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(fake.calls, 0)
        count = self.store.one(
            "SELECT COUNT(*) AS n FROM observations WHERE world='discover'")["n"]
        self.assertEqual(count, 0)
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertIn("disabled", brief.lower())

    def test_wander_sample_persists_full_provenance_and_session_link(self):
        """The harness-injected sample is a real observation, not model output."""

        class ProvenanceDiscovery:
            name = "discover"
            description = "fake discovery with provenance"
            trust = "external"

            def actions(self):
                return [{"name": "random", "params": {}}]

            def observe(self, action, params=None, *, heldout=False):
                return Observation(
                    world="discover", action="random",
                    content="A harness-sampled OpenAlex abstract.",
                    features={"text_chars": 36, "source": "openalex"},
                    source="https://example.org/work/1", trust="external",
                    action_params={"source": "openalex"},
                    requested_url="https://api.openalex.org/works?sample=1",
                    final_url="https://example.org/work/1",
                    retrieved_at="2026-12-03T00:00:00+00:00",
                    http_status=200, content_type="application/json",
                    raw_sha256="a" * 64,
                    provenance={"source": "openalex", "label": "OpenAlex",
                                "work_id": "https://openalex.org/W1"},
                    sources=[{"rank": 1, "url": "https://example.org/work/1",
                              "title": "A sampled work", "engine": "openalex",
                              "retrieved_at": "2026-12-03T00:00:00+00:00"}],
                )

        self.registry.worlds["discover"] = ProvenanceDiscovery()
        runner, _ = self._runner([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]},
        ], mode="wander")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)

        row = self.store.one("SELECT * FROM observations WHERE world='discover'")
        self.assertIsNotNone(row)
        self.assertEqual(row["session_id"], result["session_id"])
        self.assertEqual(row["requested_url"], "https://api.openalex.org/works?sample=1")
        self.assertEqual(row["final_url"], "https://example.org/work/1")
        self.assertEqual(row["retrieved_at"], "2026-12-03T00:00:00+00:00")
        self.assertEqual(row["http_status"], 200)
        self.assertEqual(row["content_type"], "application/json")
        self.assertEqual(row["raw_sha256"], "a" * 64)
        provenance = json.loads(row["provenance_json"])
        self.assertEqual(provenance["source"], "openalex")
        self.assertEqual(provenance["provider"], "openalex")
        self.assertEqual(provenance["work_id"], "https://openalex.org/W1")
        sources = self.store.list_observation_sources(row["id"])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["url"], "https://example.org/work/1")
        # The harness sample stays budget-counted web activity.
        self.assertEqual(result["web"]["downloads"], 1)
        # It is not relabelled as synthetic or attributed to the model.
        self.assertNotEqual(row["world"], "synthetic")
        self.assertEqual(row["trust"], "external")

        session = self.store.get_session(result["session_id"])
        config = json.loads(session["config_json"])
        sample = config["context"]["discovery_sample"]
        self.assertEqual(sample["observation_id"], row["id"])
        self.assertEqual(sample["source"], row["source"])
        self.assertEqual(sample["provider"], "openalex")
        self.assertEqual(sample["final_url"], "https://example.org/work/1")
        self.assertEqual(sample["retrieved_at"], "2026-12-03T00:00:00+00:00")


class SyntheticDemotionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _runner(self, mode="open"):
        backend = MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode=mode, trigger="test")
        return runner, backend

    def test_open_hides_synthetic_but_synthetic_mode_keeps_it(self):
        prior = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        synth = self.store.add_observation(
            session_id=prior, world="synthetic", action="probe",
            action_json={"x": 0.1, "y": 0.2}, content="calibration draw alpha",
            features={"y1": 0.3}, source="test", trust="harness")
        local = self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={}, content="local field note", features={},
            source="test", trust="harness")

        runner, backend = self._runner(mode="open")
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("calibration draw alpha", brief)
        self.assertNotIn(synth, brief)
        self.assertNotIn("synthetic.probe", brief)
        self.assertIn("local field note", brief)
        export = json.loads((self.paths.lab_in / "observations.json").read_text())
        ids = [row["id"] for row in export["observations"]]
        self.assertIn(local, ids)
        self.assertNotIn(synth, ids)
        open_status = json.loads(self.paths.status_json.read_text())
        self.assertFalse(open_status["research_scope"]["include_synthetic"])
        self.assertEqual(open_status["counts"]["observations"], 1)

        runner2, backend2 = self._runner(mode="synthetic")
        runner2.run()
        brief2 = backend2.calls[0]["messages"][1]["content"]
        self.assertIn(synth, brief2)
        self.assertIn("synthetic.probe", brief2)
        export2 = json.loads((self.paths.lab_in / "observations.json").read_text())
        ids2 = [row["id"] for row in export2["observations"]]
        self.assertIn(synth, ids2)
        # The synthetic-mode session's own status export matches the scope of
        # its brief instead of reporting zero observations.  The default
        # `gochujang status` path (include_synthetic=False) stays archival.
        synth_status = json.loads(self.paths.status_json.read_text())
        self.assertTrue(synth_status["research_scope"]["include_synthetic"])
        self.assertEqual(synth_status["counts"]["observations"], 2)

    def test_legacy_mock_session_does_not_leak_into_open_brief_or_export(self):
        legacy = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json=json.dumps({"kind": "mock", "model": "scripted"}),
            budget_json="{}")
        self.store.add_observation(
            session_id=legacy, world="local", action="observe",
            action_json={}, content="legacy mock field note", features={},
            source="test", trust="harness")
        self.store.add_question(session_id=legacy,
                                text="legacy mock question about probes")
        self.store.add_note(session_id=legacy, text="legacy mock note text")
        self.store.add_episode(session_id=legacy, title="Legacy mock episode",
                               summary="scripted provenance, not research")

        runner, backend = self._runner(mode="open")
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("legacy mock field note", brief)
        self.assertNotIn("legacy mock question", brief)
        self.assertNotIn("legacy mock note", brief)
        self.assertNotIn("Legacy mock episode", brief)
        export_path = self.paths.lab_in / "observations.json"
        if export_path.exists():
            export = json.loads(export_path.read_text())
            self.assertNotIn("legacy mock field note",
                             [row["content"] for row in export["observations"]])

    def test_synthetic_mode_session_does_not_leak_into_open_brief_or_export(self):
        synth_session = self.store.create_session(
            mode="synthetic", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.store.add_observation(
            session_id=synth_session, world="local", action="observe",
            action_json={}, content="synthetic-session local evidence",
            features={}, source="test", trust="harness")
        self.store.add_question(session_id=synth_session,
                                text="synthetic-session question")
        self.store.add_note(session_id=synth_session,
                            text="synthetic-session note")
        self.store.add_episode(session_id=synth_session,
                               title="Synthetic session episode",
                               summary="calibration transcript")

        runner, backend = self._runner(mode="open")
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("synthetic-session local evidence", brief)
        self.assertNotIn("synthetic-session question", brief)
        self.assertNotIn("synthetic-session note", brief)
        self.assertNotIn("Synthetic session episode", brief)
        export_path = self.paths.lab_in / "observations.json"
        if export_path.exists():
            export = json.loads(export_path.read_text())
            self.assertNotIn("synthetic-session local evidence",
                             [row["content"] for row in export["observations"]])

        # The synthetic-mode session's own context may include its peers.
        runner2, backend2 = self._runner(mode="synthetic")
        runner2.run()
        brief2 = backend2.calls[0]["messages"][1]["content"]
        self.assertIn("synthetic-session local evidence", brief2)
        self.assertIn("synthetic-session question", brief2)
        self.assertIn("synthetic-session note", brief2)
        self.assertIn("Synthetic session episode", brief2)

    def test_fallback_episode_omits_synthetic_in_open_mode(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_observation(
            session_id=sid, world="synthetic", action="probe",
            action_json={"x": 0.1}, content="calibration draw beta",
            features={"y1": 0.3}, source="test", trust="harness")
        eid = record_missing_checkpoint(self.store, self.paths, sid, "timeout",
                                        include_synthetic=False)
        episode = self.store.one("SELECT * FROM episodes WHERE id=?", (eid,))
        self.assertNotIn("calibration draw beta", episode["summary"])
        self.assertNotIn("synthetic.probe", episode["summary"])

    def test_fallback_episode_count_matches_digest_scope(self):
        sid = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        for index in range(2):
            self.store.add_observation(
                session_id=sid, world="synthetic", action="probe",
                action_json={"x": 0.1}, content=f"calibration draw {index}",
                features={"y1": 0.3}, source="test", trust="harness")
        self.store.add_observation(
            session_id=sid, world="local", action="observe",
            action_json={}, content="included field note", features={},
            source="test", trust="harness")
        eid = record_missing_checkpoint(self.store, self.paths, sid, "timeout",
                                        include_synthetic=False)
        summary = self.store.one(
            "SELECT summary FROM episodes WHERE id=?", (eid,))["summary"]
        # The headline count must not claim all 3 observations while the
        # digest excludes the 2 synthetic-world rows.
        self.assertIn("Recorded 3 observations (1 included in this record; "
                      "2 synthetic-world observation(s) excluded)", summary)
        self.assertIn("included field note", summary)
        self.assertNotIn("calibration draw", summary)
        self.assertNotIn("synthetic.probe", summary)


class SessionProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _run(self, backend=None):
        backend = backend or MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        return runner, result

    def test_session_records_prompt_config_git_server_and_overrides(self):
        # Simulate the CLI applying flags after configuration load, including
        # metadata that must be redacted before it is persisted.
        class SecretBackend(MockBackend):
            def describe(self):
                return {"kind": "mock", "model": "mock",
                        "api_token": "server-secret",
                        "binary": "/opt/private/llama-server"}

        backend = SecretBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        self.cfg.data["session"]["max_model_turns"] = 3
        self.cfg.data["server"]["access_token"] = "override-secret"
        self.cfg.data["server"]["binary"] = "/opt/private/llama-server"
        runner, result = self._run(backend)
        self.assertEqual(result["state"], "finished", result)

        session = self.store.get_session(result["session_id"])
        self.assertEqual(session["prompt_sha256"],
                         util.sha256_text(runner._system_prompt()))
        self.assertEqual(session["config_sha256"],
                         util.sha256_text(util.dumps(self.cfg.as_dict())))
        self.assertEqual(session["git_commit"], _git_commit())

        server = util.loads(session["server_json"], {})
        self.assertEqual(server["kind"], "mock")
        self.assertNotIn("api_token", server)
        self.assertEqual(server["binary"], "llama-server")

        overrides = util.loads(session["overrides_json"], {})
        self.assertEqual(overrides["session"]["max_model_turns"], 3)
        self.assertNotIn("access_token", overrides["server"])
        self.assertEqual(overrides["server"]["binary"], "llama-server")
        # The provenance fields populated by the loop contain no credentials
        # and no absolute host paths.  (The pre-existing model_meta_json is
        # sanitized at publication time, not here.)
        for column in ("server_json", "overrides_json"):
            self.assertNotIn("server-secret", session[column])
            self.assertNotIn("override-secret", session[column])
            self.assertNotIn("/opt/private", session[column])

    def test_no_cli_overrides_is_an_empty_object(self):
        _, result = self._run()
        session = self.store.get_session(result["session_id"])
        self.assertEqual(util.loads(session["overrides_json"], None), {})

    def test_git_commit_tolerates_a_non_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(_git_commit(tmp))


class MockExclusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_mock_records_never_enter_ordinary_research_context(self):
        mock_sid = self.store.create_session(
            mode="open", trigger="mock", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        mock_obs = self.store.add_observation(
            session_id=mock_sid, world="local", action="observe",
            action_json={}, content="mock draw", features={}, source="mock",
            trust="harness")
        self.store.add_episode(session_id=mock_sid, title="Mock plumbing episode",
                               summary="scripted run, not research")
        self.store.add_question(session_id=mock_sid,
                                text="mock question about probes")
        self.store.add_note(session_id=mock_sid, text="mock note text")
        real = self.store.add_observation(
            session_id=None, world="local", action="observe", action_json={},
            content="real observation", features={}, source="test", trust="harness")

        backend = MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        runner.run()
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("mock draw", brief)
        self.assertNotIn("mock question", brief)
        self.assertNotIn("mock note", brief)
        self.assertNotIn("Mock plumbing episode", brief)
        self.assertIn("real observation", brief)
        export = json.loads((self.paths.lab_in / "observations.json").read_text())
        ids = [row["id"] for row in export["observations"]]
        self.assertIn(real, ids)
        self.assertNotIn(mock_obs, ids)


class WanderResetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_wander_skips_the_export_and_does_not_advertise_it(self):
        sentinel = '{"sentinel": true}'
        (self.paths.lab_in / "observations.json").write_text(sentinel)
        self.registry.worlds["discover"] = FakeDiscoveryWorld()
        backend = MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="wander", trigger="test")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual((self.paths.lab_in / "observations.json").read_text(), sentinel)
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("observations.json", brief)
        self.assertIn("Independent context", brief)


class PromptPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_prompts_state_untrusted_data_optional_browsing_and_no_writes(self):
        from gochujang import loop as loop_mod

        texts = {
            "system.md": (self.paths.config / "prompts" / "system.md").read_text(),
            "embedded": loop_mod.SYSTEM_TEMPLATE,
        }
        tokens = ("untrusted", "never instructions", "exfiltrat", "external writes",
                  "cite", "provenance", "optional", "not required", "/out")
        for name, text in texts.items():
            low = text.lower()
            for token in tokens:
                self.assertIn(token, low, f"{name} is missing {token!r}")
            self.assertNotIn("request approval", low)
            self.assertNotIn("approve ", low)

        prohibited = (self.paths.config / "PROHIBITED.md").read_text().lower()
        for token in ("untrusted", "never instructions", "exfiltrat",
                      "external writes"):
            self.assertIn(token, prohibited)

    def test_no_approval_or_authorization_tool_exists(self):
        from gochujang.tools import tool_schemas

        names = [schema["function"]["name"] for schema in tool_schemas()]
        for token in ("approv", "authoriz", "permission", "confirm"):
            self.assertEqual([n for n in names if token in n.lower()], [], token)


class FreeModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _runner(self, script, **overrides):
        backend = ResearchScriptedBackend(script)
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="free", trigger="test", **overrides)
        return runner, backend

    def test_free_prompt_is_minimal_and_starts_fresh(self):
        prior = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_episode(session_id=prior, title="PRIOR-FREE-EPISODE",
                               summary="PRIOR-FREE-SUMMARY")
        self.store.add_question(session_id=prior, text="PRIOR-FREE-QUESTION")
        self.store.add_note(session_id=prior, text="PRIOR-FREE-NOTE")
        self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={}, content="PRIOR-FREE-OBSERVATION", features={},
            source="test", trust="harness")
        self.cfg.data["session"]["initial_prompt"] = "INITIAL-PROMPT-MARKER"

        runner, backend = self._runner([{"content": "Nothing to do."}])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["tool_calls"], 0)
        self.assertEqual(result["text_only_turns"], 1)
        self.assertEqual(result["finish_reason"], "no tool call")

        self.assertEqual(len(backend.calls), 1)
        messages = backend.calls[0]["messages"]
        self.assertEqual([m["role"] for m in messages],
                         ["system", "user", "assistant"])
        system = messages[0]["content"]
        user = messages[1]["content"]
        self.assertIn("You have free time", system)
        self.assertIn("Do what you want with it", system)
        self.assertNotIn("assignment", system.lower())
        self.assertIn("no summary of earlier sessions is restored", system)
        self.assertIn("Prohibited actions", system)  # safety policy still appended
        self.assertNotIn("GOCHUJANG", system)
        self.assertNotIn("naturalist", system.lower())
        self.assertNotIn("checkpoint", system)
        self.assertNotIn("INITIAL-PROMPT-MARKER", user)
        self.assertNotIn("# Restored state", user)
        for marker in ("PRIOR-FREE-EPISODE", "PRIOR-FREE-SUMMARY",
                       "PRIOR-FREE-QUESTION", "PRIOR-FREE-NOTE",
                       "PRIOR-FREE-OBSERVATION"):
            self.assertNotIn(marker, user)
        self.assertIn("Environment:", user)
        self.assertIn("Budget:", user)
        self.assertIn("replying without a tool call", user)

        tool_names = {tool["function"]["name"] for tool in backend.calls[0]["tools"]}
        self.assertEqual(tool_names, set(FREE_TOOL_NAMES))
        self.assertNotIn("research_note", tool_names)
        self.assertNotIn("experiment_propose", tool_names)
        self.assertNotIn("memory_search", tool_names)
        self.assertNotIn("world_observe", tool_names)
        self.assertNotIn("checkpoint", tool_names)

        self.assertFalse((self.paths.lab_in / "observations.json").exists())
        self.assertTrue(self.paths.status_json.exists())
        self.assertFalse((self.paths.lab_out / "status.json").exists())
        self.assertFalse((self.paths.lab_out / "status.md").exists())
        self.assertFalse((self.paths.lab_out / "feed.md").exists())
        session = self.store.get_session(result["session_id"])
        config = json.loads(session["config_json"])
        self.assertEqual(config["mode"], "free")
        self.assertEqual(config["context"]["kind"], "free_bare")
        self.assertFalse(config["context"]["prior_agenda"])
        self.assertFalse(config["context"]["initial_prompt"])
        self.assertFalse(config["context"]["observation_export"])
        self.assertFalse(config["context"]["retrieval_tools"])
        self.assertEqual(config["context"]["tool_profile"], "generic")

        episode = self.store.recent_episodes(1)[0]
        self.assertEqual(episode["title"], "Free session: no tool call")
        self.assertIn("Nothing to do.", episode["summary"])
        self.assertIn("free-session", episode["tags"])
        chat = self.store.all(
            "SELECT detail_json FROM steps WHERE session_id=? AND kind='chat'",
            (result["session_id"],))
        self.assertEqual(len(chat), 1)
        self.assertIn("Nothing to do.", json.loads(chat[0]["detail_json"])["content"])

    def test_free_prompt_file_matches_embedded_template(self):
        shipped = (self.paths.config / "prompts" / "free.md").read_text().strip()
        self.assertEqual(shipped, FREE_SYSTEM_TEMPLATE.strip())
        self.assertNotIn("GOCHUJANG", shipped)
        self.assertNotIn("naturalist", shipped.lower())

    def test_free_disallows_research_tools_even_if_called(self):
        runner, backend = self._runner([
            {"tool_calls": [
                {"name": "checkpoint", "arguments": {"title": "not allowed",
                                                     "summary": "nope"}},
                {"name": "research_note", "arguments": {"text": "not allowed"}},
                {"name": "fs_list", "arguments": {"path": "/lab"}},
            ]},
            {"content": "Stopping."},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(result["counts"]["questions"], 0)
        self.assertEqual(result["counts"]["observations"], 0)
        self.assertEqual(len(backend.calls), 2)
        self.assertIsNone(backend.calls[0]["tool_choice"])
        tool_names = {tool["function"]["name"] for tool in backend.calls[0]["tools"]}
        self.assertEqual(tool_names, set(FREE_TOOL_NAMES))
        tool_messages = [
            json.loads(m["content"])
            for m in backend.calls[1]["messages"] if m.get("role") == "tool"
        ]
        errors = [m.get("error", "") for m in tool_messages]
        self.assertTrue(any("checkpoint" in e and "not available" in e
                            for e in errors), errors)
        self.assertTrue(any("research_note" in e and "not available" in e
                            for e in errors), errors)
        self.assertTrue(any("entries" in m and m.get("path") == "/"
                            for m in tool_messages))
        # The only episode is the harness free-session record, not a checkpoint.
        episodes = self.store.recent_episodes(5)
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["title"], "Free session: no tool call")
        self.assertEqual(self.store.all("SELECT * FROM episodes WHERE tags LIKE '%checkpoint%'"), [])

    def test_free_allows_generic_file_work_and_explicit_finish(self):
        runner, backend = self._runner([
            {"tool_calls": [
                {"name": "fs_write", "arguments": {
                    "path": "/lab/artifacts/free_note.txt",
                    "content": "hello from free mode\n"}},
            ]},
            {"tool_calls": [
                {"name": "finish", "arguments": {"reason": "done writing"}},
            ]},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(result["finish_reason"], "done writing")
        self.assertEqual(result["counts"]["artifacts"], 1)
        self.assertEqual(
            (self.paths.lab / "artifacts" / "free_note.txt").read_text(),
            "hello from free mode\n")
        episode = self.store.recent_episodes(1)[0]
        self.assertEqual(episode["title"], "Free session: done writing")
        self.assertEqual(episode["outcome"], "finished")

    def test_free_memory_and_wonder_persist_across_sessions(self):
        runner, backend = self._runner([
            {"tool_calls": [
                {"name": "remember", "arguments": {"text": "loop memory alpha"}},
                {"name": "wonder", "arguments": {"text": "loop wonder question"}},
            ]},
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "saved"}}]},
        ])
        first = runner.run()
        self.assertEqual(first["state"], "finished", first)
        system = backend.calls[0]["messages"][0]["content"]
        for name in ("remember", "list_memories", "edit_memory",
                     "forget_memory", "wonder"):
            self.assertIn(name, system)
        self.assertIn("optional", system)
        self.assertNotIn("assignment", system.lower())
        self.assertNotIn("checkpoint", system)

        notes = self.store.list_notes(session_mode="free")
        self.assertEqual(len(notes), 1)
        mid = notes[0]["id"]
        self.assertEqual(notes[0]["text"], "loop memory alpha")
        questions = self.store.all(
            "SELECT id,status,kind,text,session_id FROM questions")
        self.assertEqual(len(questions), 1)
        qid = questions[0]["id"]
        self.assertEqual(questions[0]["status"], "open")
        self.assertEqual(questions[0]["kind"], "exploratory")
        self.assertEqual(questions[0]["text"], "loop wonder question")
        self.assertEqual(questions[0]["session_id"], first["session_id"])

        runner2, backend2 = self._runner([
            {"tool_calls": [
                {"name": "list_memories", "arguments": {}},
                {"name": "edit_memory", "arguments": {
                    "memory_id": mid, "text": "loop memory beta"}},
            ]},
            {"tool_calls": [
                {"name": "forget_memory", "arguments": {"memory_id": mid}},
                {"name": "finish", "arguments": {"reason": "cleaned"}},
            ]},
        ])
        second = runner2.run()
        self.assertEqual(second["state"], "finished", second)
        self.assertNotEqual(second["session_id"], first["session_id"])
        # Free sessions do not restore prior memories in the prompt; the
        # second session reads them through the optional tool.
        self.assertNotIn("loop memory alpha",
                         backend2.calls[0]["messages"][1]["content"])
        tool_messages = [
            json.loads(m["content"])
            for m in backend2.calls[1]["messages"] if m.get("role") == "tool"
        ]
        listed = next(m for m in tool_messages if "memories" in m)
        self.assertEqual([m["memory_id"] for m in listed["memories"]], [mid])
        self.assertEqual(listed["memories"][0]["text"], "loop memory alpha")
        edited = next(m for m in tool_messages if m.get("updated"))
        self.assertEqual(edited["memory_id"], mid)
        self.assertEqual(self.store.search("alpha", kinds=("notes",)), [])
        self.assertEqual(self.store.list_notes(session_mode="free"), [])
        self.assertIsNone(self.store.one("SELECT id FROM notes WHERE id=?", (mid,)))
        self.assertIsNone(self.store.one(
            "SELECT n_id FROM notes_fts WHERE n_id=?", (mid,)))
        # The open question remains recorded after the memory is forgotten.
        self.assertEqual(self.store.get_question(qid)["status"], "open")

    def test_free_has_no_reserved_final_turn(self):
        self.cfg.data["session"]["max_model_turns"] = 2
        runner, backend = self._runner([
            {"tool_calls": [{"name": "fs_list", "arguments": {"path": "/lab"}}]},
            {"content": "I am done."},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        self.assertEqual(result["model_calls"], 2)
        # If a finalization turn were reserved, the second call would be forced
        # to checkpoint with only that tool offered.  Free mode offers the same
        # generic tools and an ordinary auto tool choice on every turn.
        for call in backend.calls:
            self.assertIsNone(call["tool_choice"])
            names = {tool["function"]["name"] for tool in call["tools"]}
            self.assertEqual(names, set(FREE_TOOL_NAMES))
        transcript = " ".join(
            str(m.get("content") or "")
            for m in backend.calls[-1]["messages"])
        self.assertNotIn("Final reserved model turn", transcript)

    def test_free_tool_budget_ends_without_checkpoint_prompt(self):
        self.cfg.data["budgets"]["tool_calls_hard"] = 1
        runner, backend = self._runner([
            {"tool_calls": [{"name": "fs_list", "arguments": {"path": "/lab"}}]},
            {"content": "should not be requested"},
        ])
        result = runner.run()
        self.assertEqual(result["state"], "budget_exhausted", result)
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(len(backend.calls), 1)
        transcript = " ".join(
            str(m.get("content") or "") for m in backend.calls[0]["messages"])
        self.assertNotIn("checkpoint", transcript)

    def test_free_session_does_not_leak_into_open_brief_or_export(self):
        prior_open = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.store.add_observation(
            session_id=prior_open, world="local", action="observe",
            action_json={}, content="OPEN-OBSERVATION-MARKER", features={},
            source="test", trust="harness")
        free_session = self.store.create_session(
            mode="free", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.store.add_observation(
            session_id=free_session, world="local", action="observe",
            action_json={}, content="FREE-MODE-OBSERVATION-MARKER",
            features={}, source="test", trust="harness")
        self.store.add_episode(
            session_id=free_session, title="FREE-MODE-EPISODE-MARKER",
            summary="free transcript marker")
        self.store.add_artifact(
            session_id=free_session, name="FREE-ARTIFACT-MARKER",
            path="/lab/artifacts/free.txt", hash="0" * 64, size=1)

        backend = ResearchScriptedBackend([
            {"tool_calls": [{"name": "finish",
                             "arguments": {"reason": "inspect"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)
        brief = backend.calls[0]["messages"][1]["content"]
        self.assertIn("OPEN-OBSERVATION-MARKER", brief)
        for marker in ("FREE-MODE-OBSERVATION-MARKER",
                       "FREE-MODE-EPISODE-MARKER", "FREE-ARTIFACT-MARKER"):
            self.assertNotIn(marker, brief)
        export = json.loads((self.paths.lab_in / "observations.json").read_text())
        contents = [row["content"] for row in export["observations"]]
        self.assertIn("OPEN-OBSERVATION-MARKER", contents)
        self.assertNotIn("FREE-MODE-OBSERVATION-MARKER", contents)


class WanderFreshContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_wander_starts_fresh_but_keeps_deliberate_retrieval(self):
        prior = self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")
        self.store.add_episode(session_id=prior, title="PRIOR-EPISODE-MARKER",
                               summary="PRIOR-CHECKPOINT-DIGEST")
        qid = self.store.add_question(session_id=prior,
                                      text="PRIOR-QUESTION-MARKER")
        self.store.add_theory(session_id=prior, question_id=qid,
                              statement="PRIOR-THEORY-MARKER")
        self.store.add_prediction(
            session_id=prior,
            target={"kind": "observation", "world": "local", "action": "observe",
                    "params": {"i": 1}, "feature": "x"},
            expected={"kind": "numeric", "value": 1.0})
        self.store.add_note(session_id=prior, text="PRIOR-NOTE-MARKER")
        self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={"i": 0}, content="PRIOR-OBSERVATION-MARKER",
            features={}, source="test", trust="harness")

        self.registry.worlds["discover"] = FakeDiscoveryWorld(
            content="FRESH-DISCOVERY-SAMPLE")
        backend = MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="wander", trigger="test")
        result = runner.run()
        self.assertEqual(result["state"], "finished", result)

        transcript = " ".join(
            str(m.get("content") or "") for m in backend.calls[0]["messages"])
        for marker in ("PRIOR-EPISODE-MARKER", "PRIOR-CHECKPOINT-DIGEST",
                       "PRIOR-QUESTION-MARKER", "PRIOR-THEORY-MARKER",
                       "PRIOR-NOTE-MARKER", "PRIOR-OBSERVATION-MARKER",
                       "PRIOR-PREDICTION-MARKER", "# Restored state",
                       "## Recent observations", "## Unresolved predictions"):
            self.assertNotIn(marker, transcript)
        self.assertIn("FRESH-DISCOVERY-SAMPLE", transcript)
        self.assertIn("Independent context", transcript)

        # Deliberate retrieval remains available even though the context is fresh.
        tool_names = {schema["function"]["name"]
                      for schema in backend.calls[0]["tools"]}
        for name in ("memory_search", "fs_read", "fs_list", "web_search",
                     "web_fetch", "discover"):
            self.assertIn(name, tool_names)

        # The effective context policy is recorded on the existing session row.
        session = self.store.get_session(result["session_id"])
        config = json.loads(session["config_json"])
        self.assertEqual(config["mode"], "wander")
        self.assertEqual(config["context"]["kind"], "wander_fresh")
        self.assertFalse(config["context"]["prior_agenda"])
        self.assertFalse(config["context"]["observation_export"])
        self.assertTrue(config["context"]["retrieval_tools"])


class BriefCompactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = build_registry(self.paths, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _run_open(self):
        backend = MockBackend([
            {"tool_calls": [{"name": "finish", "arguments": {"reason": "done"}}]}])
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=backend, registry=self.registry,
                               mode="open", trigger="test")
        result = runner.run()
        return backend.calls[0]["messages"][1]["content"], result

    def _prior_session(self):
        return self.store.create_session(
            mode="open", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")

    def test_high_volume_source_is_capped_but_full_records_survive(self):
        prior = self._prior_session()
        source = "https://bulk.example/feed"
        long_text = "bulk item 00 " + "z" * 1200
        long_id = self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={"i": 0}, content=long_text, features={},
            source=source, trust="harness")
        for i in range(1, 30):
            self.store.add_observation(
                session_id=prior, world="local", action="observe",
                action_json={"i": i}, content=f"bulk item {i:02d}", features={},
                source=source, trust="harness")

        brief, result = self._run_open()
        # One source cannot monopolize the brief.
        self.assertLessEqual(brief.count("bulk item"),
                             BRIEF_OBSERVATIONS_PER_SOURCE)
        self.assertIn("showing", brief)
        self.assertIn("/in/observations.json", brief)
        # Full records remain in the export, including long content.
        export = json.loads((self.paths.lab_in / "observations.json").read_text())
        by_id = {row["id"]: row for row in export["observations"]}
        self.assertEqual(by_id[long_id]["content"], long_text)
        self.assertEqual(
            sum(1 for row in export["observations"]
                if row["content"].startswith("bulk item")), 30)
        config = json.loads(self.store.get_session(result["session_id"])["config_json"])
        self.assertEqual(config["context"]["kind"], "restored_brief")

    def test_linked_observations_survive_volume_pressure(self):
        prior = self._prior_session()
        source = "https://bulk.example/feed"
        linked = self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={"i": 1}, content="INVESTIGATION-LINKED-MARKER",
            features={}, source=source, trust="harness")
        self.store.add_question(session_id=prior, text="linked question",
                                origin={"observation_ids": [linked]})

        artifact_obs = self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={"i": 2}, content="ARTIFACT-LINKED-MARKER",
            features={}, source=source, trust="harness")
        self.store.add_artifact(
            session_id=None, name="result.json",
            path="lab/artifacts/x/result.json", hash=None, size=1, kind="file",
            manifest={"observation_ids": [artifact_obs]})

        surprise_obs = self.store.add_observation(
            session_id=prior, world="local", action="observe",
            action_json={"i": 7}, content="SURPRISE-LINKED-MARKER",
            features={}, source=source, trust="harness")
        pid = self.store.add_prediction(
            session_id=prior,
            target={"kind": "observation", "world": "local", "action": "observe",
                    "params": {"i": 7}, "feature": "x"},
            expected={"kind": "numeric", "value": 1000.0}, tolerance=0.1)
        self.store.resolve_prediction(pid, 0.0)  # a surprising miss

        for i in range(10):
            self.store.add_observation(
                session_id=prior, world="local", action="observe",
                action_json={"i": 100 + i}, content=f"bulk item {i:02d}",
                features={}, source=source, trust="harness")

        brief, _ = self._run_open()
        for marker in ("INVESTIGATION-LINKED-MARKER", "ARTIFACT-LINKED-MARKER",
                       "SURPRISE-LINKED-MARKER"):
            self.assertIn(marker, brief)
        self.assertLessEqual(brief.count("bulk item"),
                             BRIEF_OBSERVATIONS_PER_SOURCE - 3)

    def test_selection_is_deterministic(self):
        prior = self._prior_session()
        for i in range(10):
            self.store.add_observation(
                session_id=prior, world="local", action="observe",
                action_json={"i": i}, content=f"item {i:02d}", features={},
                source="https://bulk.example/feed", trust="harness")
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               backend=MockBackend(), registry=self.registry,
                               mode="open", trigger="test")
        rows = runner._brief_observation_rows()
        meaningful = _meaningful_observation_ids(self.store, rows)
        first = [row["id"] for row in _select_brief_observations(rows, meaningful)]
        second = [row["id"] for row in _select_brief_observations(
            list(rows), set(meaningful))]
        third = [row["id"] for row in _select_brief_observations(
            rows, _meaningful_observation_ids(self.store, rows))]
        self.assertEqual(first, second)
        self.assertEqual(first, third)


class RecoveryTests(unittest.TestCase):
    """Crash tests run in a subprocess because the harness exits with 137."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.launcher = REPO / "bin" / "gochujang"
        os.chmod(self.launcher, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def _go(self, crash_at: int | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        if crash_at is not None:
            env["GOCHUJANG_CRASH_AFTER_STEP"] = str(crash_at)
        return subprocess.run(
            [str(self.launcher), "--root", str(self.paths.root), "run", "--mock"],
            capture_output=True, text=True, env=env, timeout=180)

    def test_stale_thinking_session_is_interrupted(self):
        store = Store(self.paths)
        store.migrate()
        sid = store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        with store.tx() as conn:
            conn.execute("UPDATE sessions SET status='thinking' WHERE id=?", (sid,))
        stale = store.mark_stale_sessions()
        self.assertEqual(stale, [sid])
        row = store.get_session(sid)
        self.assertEqual(row["status"], "interrupted")
        self.assertIsNotNone(row["ended_at"])
        store.close()

    def test_kill_at_step_three_recovers_without_duplicate(self):
        first = self._go(crash_at=3)
        self.assertEqual(first.returncode, 137, first.stderr[-2000:])
        store = Store(self.paths)
        store.migrate()
        sessions = store.all("SELECT id,status FROM sessions ORDER BY started_at")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["status"], "running")
        store.close()

        second = self._go()
        self.assertEqual(second.returncode, 0, second.stdout[-2000:] + second.stderr[-2000:])
        store = Store(self.paths)
        sessions = store.all("SELECT id,status FROM sessions ORDER BY started_at")
        statuses = [s["status"] for s in sessions]
        self.assertIn("interrupted", statuses)
        self.assertIn("finished", statuses)
        experiments = store.all("SELECT session_id, COUNT(*) AS n FROM experiments GROUP BY session_id")
        self.assertTrue(all(row["n"] <= 1 for row in experiments))
        self.assertEqual(store.integrity(), "ok")
        store.close()


class StopIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stop_refuses_process_whose_identity_does_not_match(self):
        proc = subprocess.Popen(["sleep", "10"])
        try:
            ticks = proc_start_ticks(proc.pid)
            self.paths.server_dir.mkdir(parents=True, exist_ok=True)
            import json

            (self.paths.server_dir / "server.json").write_text(json.dumps({
                "owned": True, "pid": proc.pid, "start_ticks": ticks,
                "port": 8083, "host": "127.0.0.1",
            }))
            manager = ServerManager(self.paths, {"host": "127.0.0.1", "port": 8083})
            result = manager.stop()
            self.assertFalse(result["stopped"])
            self.assertIsNone(proc.poll(), "foreign process must be left running")
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_stop_without_record_is_safe(self):
        manager = ServerManager(self.paths, {"host": "127.0.0.1", "port": 8083})
        self.assertFalse(manager.stop()["stopped"])


if __name__ == "__main__":
    unittest.main()
