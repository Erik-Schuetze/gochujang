from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochu.backend import BackendError, ChatResult, MockBackend, ToolCall
from gochu.config import load as load_config
from gochu.db import Store
from gochu.loop import SessionRunner, record_missing_checkpoint
from gochu.mock_session import demo_responses
from gochu.server import ServerManager, proc_start_ticks
from gochu.tools import SessionTools
from gochu.worlds import build_registry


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
        backend = MockBackend(demo_responses())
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
        # status exports exist and come from harness state
        self.assertTrue((self.paths.lab_out / "status.json").exists())

    def test_journal_export_records_model_turns_and_tools(self):
        self._run()
        from gochu.status import render_journal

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


class RecoveryTests(unittest.TestCase):
    """Crash tests run in a subprocess because the harness exits with 137."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.launcher = REPO / "bin" / "gochu"
        os.chmod(self.launcher, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def _go(self, crash_at: int | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        if crash_at is not None:
            env["GOCHU_CRASH_AFTER_STEP"] = str(crash_at)
        return subprocess.run(
            [str(self.launcher), "--root", str(self.paths.root), "run", "--mock"],
            capture_output=True, text=True, env=env, timeout=180)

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
