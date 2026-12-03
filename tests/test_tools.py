from __future__ import annotations

import json
import tempfile
import unittest

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu import util
from gochu.config import load as load_config
from gochu.db import Store
from gochu.tools import (DEFAULT_WRITTEN_BYTES_BUDGET, SessionTools,
                         tool_schemas)
from gochu.worlds import WorldRegistry


class ToolTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.session_id = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.tools = self.make_tools()

    def make_tools(self, registry: WorldRegistry | None = None,
                   session_id: str | None = None) -> SessionTools:
        return SessionTools(
            paths=self.paths, cfg=self.cfg, store=self.store,
            registry=registry or WorldRegistry({}),
            session_id=session_id or self.session_id, budgets={})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class QuestionLifecycleToolTests(ToolTestBase):
    def _new_question(self) -> str:
        out = self.tools.dispatch("research_question", {
            "text": "Does the local probe behave consistently?",
            "kind": "exploratory",
        })
        self.assertNotIn("error", out)
        return out["question_id"]

    def test_park_conclude_reopen_append_only_history(self):
        qid = self._new_question()

        parked = self.tools.dispatch(
            "question_park", {"question_id": qid, "note": "waiting on a cleaner probe"})
        self.assertNotIn("error", parked)
        self.assertEqual(parked["status"], "parked")
        self.assertEqual(parked["event"]["event"], "park")
        self.assertEqual(parked["event"]["authored_by"], "model")
        self.assertEqual(parked["history_length"], 1)

        concluded = self.tools.dispatch("question_conclude", {
            "question_id": qid,
            "note": "the probe is stable under the tested range",
            "observation_ids": ["OBS-one"],
            "experiment_ids": ["EXP-one"],
            "episode_ids": ["EP-one"],
        })
        self.assertNotIn("error", concluded)
        self.assertEqual(concluded["status"], "concluded")
        self.assertEqual(concluded["event"]["event"], "conclude")
        self.assertEqual(concluded["event"]["evidence"]["observation_ids"], ["OBS-one"])
        self.assertEqual(concluded["history_length"], 2)
        self.assertEqual(concluded["latest_conclusion"]["note"],
                         "the probe is stable under the tested range")
        self.assertEqual(concluded["latest_conclusion"]["authored_by"], "model")

        reopened = self.tools.dispatch(
            "question_reopen", {"question_id": qid, "note": "a new range is worth testing"})
        self.assertNotIn("error", reopened)
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(reopened["history_length"], 3)
        # Reopening does not erase the earlier conclusion.
        self.assertEqual(reopened["latest_conclusion"]["note"],
                         "the probe is stable under the tested range")

        concluded_again = self.tools.dispatch("question_conclude", {
            "question_id": qid, "note": "second, independent conclusion"})
        self.assertNotIn("error", concluded_again)
        self.assertEqual(concluded_again["status"], "concluded")
        self.assertEqual(concluded_again["history_length"], 4)
        self.assertEqual(concluded_again["latest_conclusion"]["note"],
                         "second, independent conclusion")

        history = self.tools.dispatch("question_history", {"question_id": qid})
        self.assertNotIn("error", history)
        self.assertEqual([e["event"] for e in history["history"]],
                         ["park", "conclude", "reopen", "conclude"])
        self.assertTrue(all(e["authored_by"] == "model" for e in history["history"]))
        self.assertEqual(history["status"], "concluded")

    def test_conclude_requires_model_note_and_legal_transition(self):
        qid = self._new_question()
        missing = self.tools.dispatch("question_conclude", {"question_id": qid})
        self.assertIn("error", missing)

        self.tools.dispatch("question_park", {"question_id": qid, "note": "parked"})
        self.tools.dispatch("question_conclude", {"question_id": qid, "note": "done"})
        illegal = self.tools.dispatch(
            "question_park", {"question_id": qid, "note": "too late"})
        self.assertIn("error", illegal)
        self.assertIn("status is 'concluded'", illegal["error"])

    def test_history_for_unknown_question_is_a_tool_error(self):
        out = self.tools.dispatch("question_history", {"question_id": "Q-missing"})
        self.assertIn("error", out)


class PredictionResolutionToolTests(ToolTestBase):
    def _observation(self, session_id: str, *, params: dict | None = None,
                     features: dict | None = None) -> str:
        return self.store.add_observation(
            session_id=session_id, world="synthetic", action="probe",
            action_json=params or {"x": 0.5}, content="probe output",
            features=features or {"y1": 1.0}, source="harness", trust="harness")

    def _prediction(self, session_id: str) -> str:
        return self.store.add_prediction(
            session_id=session_id,
            target={"kind": "observation", "world": "synthetic", "action": "probe",
                    "params": {"x": 0.5}, "feature": "y1"},
            expected={"kind": "numeric", "value": 1.0}, tolerance=0.1)

    def test_cross_session_resolution_records_provenance(self):
        other_session = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        pid = self._prediction(self.session_id)
        oid = self._observation(other_session)
        tools = self.make_tools(session_id=other_session)

        out = tools.dispatch("prediction_resolve", {
            "prediction_id": pid, "observation_id": oid,
            "note": "resolved by the later session"})
        self.assertNotIn("error", out)
        self.assertEqual(out["prediction_id"], pid)
        self.assertTrue(out["resolution"]["success"])
        self.assertEqual(out["resolved_in_session"], other_session)
        self.assertEqual(out["evidence"]["kind"], "observation")
        self.assertEqual(out["evidence"]["observation_id"], oid)
        self.assertIn("content_hash", out["evidence"])
        self.assertNotIn("error", out)

        row = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        self.assertEqual(row["resolved"], 1)
        self.assertEqual(row["resolved_by_kind"], "observation")
        self.assertEqual(row["resolved_by_id"], oid)
        self.assertEqual(row["resolved_session_id"], other_session)

        again = tools.dispatch("prediction_resolve", {
            "prediction_id": pid, "observation_id": oid})
        self.assertIn("error", again)
        self.assertIn("already resolved", again["error"])
        self.assertIn("immutable", again["error"])

    def test_earlier_evidence_is_refused_with_clear_error(self):
        pid = self._prediction(self.session_id)
        oid = self._observation(self.session_id)
        with self.store.tx() as c:
            c.execute("UPDATE observations SET created_at=? WHERE id=?",
                      ("2000-01-01T00:00:00+00:00", oid))
        out = self.tools.dispatch("prediction_resolve", {
            "prediction_id": pid, "observation_id": oid})
        self.assertIn("error", out)
        self.assertIn("predates", out["error"])
        row = self.store.one("SELECT resolved FROM predictions WHERE id=?", (pid,))
        self.assertEqual(row["resolved"], 0)

    def test_exactly_one_evidence_kind_is_required(self):
        pid = self._prediction(self.session_id)
        out = self.tools.dispatch("prediction_resolve", {"prediction_id": pid})
        self.assertIn("error", out)
        self.assertIn("exactly one", out["error"])


class ConfirmatoryExperimentToolTests(ToolTestBase):
    def _propose(self, **overrides):
        args = {
            "title": "pre-registered metric check",
            "code": "print('ok')\n",
            "mode": "confirmatory",
            "prediction": {
                "target": {"kind": "experiment", "metric": "mae"},
                "expected": {"kind": "numeric", "value": 0.5},
                "tolerance": 0.1,
            },
        }
        args.update(overrides)
        return self.tools.dispatch("experiment_propose", args)

    def test_confirmatory_experiment_and_prediction_are_atomic(self):
        out = self._propose()
        self.assertNotIn("error", out)
        self.assertEqual(out["mode"], "confirmatory")
        self.assertTrue(out["prediction_created_atomically"])
        eid = out["experiment_id"]
        pid = out["prediction_id"]
        exp = self.store.get_experiment(eid)
        self.assertEqual(exp["prediction_id"], pid)
        pred = self.store.one("SELECT * FROM predictions WHERE id=?", (pid,))
        target = util.loads(pred["target_json"], {})
        self.assertEqual(target["experiment_id"], eid)
        self.assertEqual(target["metric"], "mae")
        self.assertEqual(util.loads(pred["context_json"], {}),
                         {"experiment_id": eid})
        # The prediction is immediately resolvable against the experiment.
        self.assertTrue(self.store.resolve_prediction(pid, 0.55)["success"])

    def test_circular_experiment_id_is_rejected(self):
        out = self._propose(prediction={
            "target": {"kind": "experiment", "metric": "mae",
                       "experiment_id": "EXP-manual"},
            "expected": {"kind": "numeric", "value": 0.5},
        })
        self.assertIn("error", out)
        self.assertIn("atomically", out["error"])

    def test_confirmatory_requires_prediction_spec(self):
        out = self._propose(prediction=None)
        self.assertIn("error", out)
        self.assertIn("prediction", out["error"])

    def test_exploratory_proposal_stays_frictionless(self):
        out = self.tools.dispatch("experiment_propose", {
            "title": "quick look", "code": "print('x')\n",
            "mode": "exploratory"})
        self.assertNotIn("error", out)
        self.assertEqual(out["mode"], "exploratory")
        self.assertIsNone(out["prediction_id"])
        self.assertFalse(out["prediction_created_atomically"])


class ArtifactWorkflowToolTests(ToolTestBase):
    def test_fs_write_in_artifacts_auto_registers(self):
        out = self.tools.dispatch("fs_write", {
            "path": "/lab/artifacts/analysis.py", "content": "print(1)\n"})
        self.assertNotIn("error", out)
        self.assertTrue(out["artifact_auto_registered"])
        self.assertTrue(out["artifact_id"])
        artifacts = self.store.list_artifacts()
        self.assertEqual(len(artifacts), 1)
        row = artifacts[0]
        self.assertEqual(row["path"], "lab/artifacts/analysis.py")
        self.assertEqual(row["source"], "fs_write")
        self.assertEqual(row["content_type"], "text/x-python")
        self.assertIsNotNone(row["step_id"])

    def test_scratch_and_out_stay_unregistered(self):
        scratch = self.tools.dispatch("fs_write", {
            "path": "/lab/out/scratch.txt", "content": "temporary\n"})
        self.assertNotIn("error", scratch)
        self.assertIsNone(scratch["artifact_id"])
        self.assertFalse(scratch["artifact_auto_registered"])
        self.assertEqual(self.store.list_artifacts(), [])

        inventory = self.tools.dispatch("artifact_inventory", {})
        listed = [i["path"] for i in inventory["unregistered"]]
        self.assertNotIn("lab/out/scratch.txt", listed)

    def test_inventory_finds_unregistered_durable_files_only(self):
        self.tools.dispatch("fs_write", {
            "path": "/lab/artifacts/registered.py", "content": "x = 1\n"})
        manual = self.paths.lab_artifacts / "manual.txt"
        manual.write_text("discovered later\n")
        outside = self.paths.root / "secret.txt"
        outside.write_text("not part of the lab artifact tree\n")

        inventory = self.tools.dispatch("artifact_inventory", {})
        self.assertNotIn("error", inventory)
        unregistered = {item["path"]: item for item in inventory["unregistered"]}
        self.assertIn("lab/artifacts/manual.txt", unregistered)
        self.assertNotIn("lab/artifacts/registered.py", unregistered)
        self.assertIn("lab/artifacts/registered.py", inventory["registered"])
        self.assertNotIn("secret.txt", " ".join(unregistered))
        item = unregistered["lab/artifacts/manual.txt"]
        self.assertGreater(item["size"], 0)
        self.assertIn("text/", item["content_type"])
        self.assertIn("mtime", item)

    def test_artifact_register_stores_explanation_metadata(self):
        self.tools.dispatch("fs_write", {
            "path": "/lab/out/notes.txt", "content": "raw notes\n"})
        out = self.tools.dispatch("artifact_register", {
            "path": "/lab/out/notes.txt",
            "title": "Probe notes",
            "description": "Notes from the local probe",
            "purpose": "Let a later session reuse the method",
        })
        self.assertNotIn("error", out)
        self.assertEqual(out["manifest"]["title"], "Probe notes")
        self.assertEqual(out["manifest"]["purpose"],
                         "Let a later session reuse the method")
        row = self.store.one("SELECT * FROM artifacts WHERE id=?", (out["artifact_id"],))
        manifest = json.loads(row["manifest_json"])
        self.assertEqual(manifest["description"], "Notes from the local probe")
        self.assertEqual(row["source"], "artifact_register")
        self.assertTrue(row["content_type"])

    def test_written_byte_budget_is_enforced(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        too_big = self.tools.dispatch("fs_write", {
            "path": "/lab/out/big.txt", "content": "x" * 20})
        self.assertIn("error", too_big)
        self.assertIn("write budget exceeded", too_big["error"])
        self.assertFalse((self.paths.lab_out / "big.txt").exists())

        ok = self.tools.dispatch("fs_write", {
            "path": "/lab/artifacts/small.txt", "content": "12345"})
        self.assertNotIn("error", ok)
        self.assertEqual(ok["session_written_bytes"], 5)

        over = self.tools.dispatch("fs_write", {
            "path": "/lab/out/more.txt", "content": "123456"})
        self.assertIn("error", over)
        self.assertIn("already written", over["error"])

    def test_default_budget_is_backward_compatible(self):
        self.assertEqual(self.tools.written_bytes_budget(),
                         DEFAULT_WRITTEN_BYTES_BUDGET)
        self.cfg.data["session"].pop("written_bytes_hard", None)
        self.assertEqual(self.tools.written_bytes_budget(),
                         DEFAULT_WRITTEN_BYTES_BUDGET)

    def test_tool_schemas_advertise_new_workflows(self):
        names = {schema["function"]["name"] for schema in tool_schemas()}
        for name in ("question_park", "question_conclude", "question_reopen",
                     "question_history", "prediction_resolve",
                     "artifact_inventory"):
            self.assertIn(name, names)


if __name__ == "__main__":
    unittest.main()
