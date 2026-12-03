from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu import util
from gochu.config import load as load_config
from gochu.db import Store
from gochu.tools import SessionTools, _lab_rel
from gochu.worlds import WorldRegistry, SyntheticWorld


class PathPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_safe_child_rejects_escapes(self):
        for bad in ("../secret", "/etc/passwd", "a/../../b"):
            with self.assertRaises(ValueError):
                util.safe_child(self.paths.lab, bad)
        ok = util.safe_child(self.paths.lab, "notes/x.txt")
        self.assertTrue(util.is_within(ok, self.paths.lab))

    def test_logical_lab_paths_are_accepted(self):
        self.assertEqual(_lab_rel("/lab/out/status.json"), "out/status.json")
        self.assertEqual(_lab_rel("lab/notes/x.txt"), "notes/x.txt")
        self.assertEqual(_lab_rel("/lab"), ".")
        with self.assertRaises(ValueError):
            _lab_rel("/etc/passwd")

    def test_tool_fs_read_escape_returns_error(self):
        cfg = load_config(self.paths)
        store = Store(self.paths)
        store.migrate()
        tools = SessionTools(paths=self.paths, cfg=cfg, store=store,
                             registry=WorldRegistry({}), session_id="S-test", budgets={})
        result = tools.dispatch("fs_read", {"path": "../../etc/passwd"})
        self.assertIn("error", result)
        result = tools.dispatch("fs_write", {"path": "../escape.txt", "content": "x"})
        self.assertIn("error", result)

    def test_malformed_tool_arguments_are_rejected_not_executed(self):
        cfg = load_config(self.paths)
        store = Store(self.paths)
        store.migrate()
        tools = SessionTools(paths=self.paths, cfg=cfg, store=store,
                             registry=WorldRegistry({}), session_id="S-test", budgets={})
        result = tools.dispatch("python_run", {"_raw": '{"code": "unterminated'})
        self.assertIn("error", result)
        self.assertIn("not valid JSON", result["error"])

    @unittest.skipUnless(__import__("gochu.sandbox", fromlist=["available"]).available(),
                         "bubblewrap is not installed")
    def test_write_chunks_then_run_by_path(self):
        cfg = load_config(self.paths)
        store = Store(self.paths)
        store.migrate()
        tools = SessionTools(paths=self.paths, cfg=cfg, store=store,
                             registry=WorldRegistry({}), session_id="S-test", budgets={})
        first = tools.dispatch("fs_write", {"path": "/lab/chunked.py",
                                            "content": "x = 0\n", "append": False})
        self.assertNotIn("error", first)
        second = tools.dispatch("fs_write", {"path": "/lab/chunked.py",
                                             "content": "print(x + 2)\n", "append": True})
        self.assertNotIn("error", second)
        run = tools.dispatch("python_run", {"path": "/lab/chunked.py"})
        self.assertNotIn("error", run)
        self.assertEqual(run["exit_code"], 0)
        self.assertIn("2", run["stdout"])


class PredictionScoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.registry = WorldRegistry({"synthetic": SyntheticWorld(seed=99)})
        self.session_id = self.store.create_session(
            mode="mock", trigger="test", config_json="{}", model_meta_json="{}",
            budget_json="{}")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_observation_resolves_matching_prediction(self):
        self.store.add_prediction(
            session_id=self.session_id,
            target={"kind": "observation", "world": "synthetic", "action": "probe",
                    "params": {"x": 0.25, "y": -0.25}, "feature": "y1"},
            expected={"kind": "numeric", "value": 0.0}, tolerance=100.0)
        tools = SessionTools(paths=self.paths, cfg=self.cfg, store=self.store,
                             registry=self.registry, session_id=self.session_id,
                             budgets={})
        out = tools.dispatch("world_observe", {
            "world": "synthetic", "action": "probe", "params": {"x": 0.25, "y": -0.25}})
        self.assertIn("observation_id", out)
        self.assertEqual(len(out["predictions_resolved"]), 1)
        row = self.store.all("SELECT * FROM predictions")[0]
        self.assertEqual(row["resolved"], 1)

    def test_unmatched_prediction_stays_unresolved(self):
        self.store.add_prediction(
            session_id=self.session_id,
            target={"kind": "observation", "world": "synthetic", "action": "probe",
                    "params": {"x": 0.9, "y": 0.9}, "feature": "y1"},
            expected={"kind": "numeric", "value": 0.0}, tolerance=1.0)
        tools = SessionTools(paths=self.paths, cfg=self.cfg, store=self.store,
                             registry=self.registry, session_id=self.session_id,
                             budgets={})
        tools.dispatch("world_observe", {"world": "synthetic", "action": "probe",
                                         "params": {"x": -0.9, "y": 0.0}})
        self.assertEqual(self.store.unresolved_predictions(self.session_id)[0]["resolved"], 0)

    def test_formal_question_via_tool_rejected_without_origin(self):
        tools = SessionTools(paths=self.paths, cfg=self.cfg, store=self.store,
                             registry=self.registry, session_id=self.session_id,
                             budgets={})
        out = tools.dispatch("research_question", {"text": "x?", "kind": "formal"})
        self.assertIn("error", out)


if __name__ == "__main__":
    unittest.main()
