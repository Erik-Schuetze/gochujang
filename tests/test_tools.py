from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import sandbox as sandbox_module
from gochujang import util
from gochujang.config import load as load_config
from gochujang.db import Store
from gochujang.sandbox import RunResult, SandboxError
from gochujang.tools import (DEFAULT_WRITTEN_BYTES_BUDGET, FREE_ONLY_TOOL_NAMES,
                         FREE_TOOL_NAMES, SessionTools, tool_schemas)
from gochujang.worlds import (ComputeWorld, DiscoveryWorld, Observation,
                          WorldRegistry)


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
                   session_id: str | None = None,
                   allowed_tools: frozenset[str] | set[str] | None = None
                   ) -> SessionTools:
        return SessionTools(
            paths=self.paths, cfg=self.cfg, store=self.store,
            registry=registry or WorldRegistry({}),
            session_id=session_id or self.session_id, budgets={},
            allowed_tools=allowed_tools)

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

    def _evidence_ids(self) -> tuple[str, str, str]:
        oid = self.store.add_observation(
            session_id=self.session_id, world="synthetic", action="probe",
            action_json={"x": 0.1}, content="probe output",
            features={"y1": 0.2}, source="harness", trust="harness")
        eid = self.store.add_experiment(
            session_id=self.session_id, title="evidence experiment",
            entrypoint="run.py", frozen_dir=f"state/experiments/{util.new_id('EXP')}",
            code_hash=util.sha256_text("print(1)"), experiment_id=util.new_id("EXP"))
        episode = self.store.add_episode(
            session_id=self.session_id, title="evidence episode", summary="summary")
        return oid, eid, episode

    def test_park_conclude_reopen_append_only_history(self):
        qid = self._new_question()
        observation_id, experiment_id, episode_id = self._evidence_ids()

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
            "observation_ids": [observation_id],
            "experiment_ids": [experiment_id],
            "episode_ids": [episode_id],
        })
        self.assertNotIn("error", concluded)
        self.assertEqual(concluded["status"], "concluded")
        self.assertEqual(concluded["event"]["event"], "conclude")
        self.assertEqual(concluded["event"]["evidence"]["observation_ids"],
                         [observation_id])
        self.assertEqual(concluded["event"]["evidence"]["acting_session_id"],
                         self.session_id)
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

    def test_unknown_evidence_ids_are_rejected_before_the_event(self):
        qid = self._new_question()
        for field in ("episode_ids", "experiment_ids", "observation_ids"):
            with self.subTest(field=field):
                out = self.tools.dispatch("question_conclude", {
                    "question_id": qid, "note": "cites missing evidence",
                    field: ["NOPE-missing"]})
                self.assertIn("error", out)
                self.assertIn("unknown", out["error"])
        question = self.store.get_question(qid)
        self.assertEqual(question["status"], "open")
        self.assertEqual(self.store.question_status_history(qid), [])

    def test_cross_session_evidence_is_allowed_and_auditable(self):
        other_session = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        oid = self.store.add_observation(
            session_id=other_session, world="synthetic", action="probe",
            action_json={"x": 0.2}, content="earlier evidence",
            features={"y1": 0.4}, source="harness", trust="harness")
        qid = self._new_question()

        out = self.tools.dispatch("question_conclude", {
            "question_id": qid, "note": "uses evidence from an earlier session",
            "observation_ids": [oid]})
        self.assertNotIn("error", out)
        self.assertEqual(out["event"]["evidence"]["observation_ids"], [oid])
        self.assertEqual(out["event"]["evidence"]["acting_session_id"],
                         self.session_id)
        history = self.store.question_status_history(qid)
        self.assertEqual(history[0]["evidence"]["acting_session_id"],
                         self.session_id)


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

    def test_python_run_auto_registers_durable_outputs(self):
        png = b"\x89PNG\r\n\x1a\n" + b"not-a-real-image"

        def fake(command, **kwargs):
            (self.paths.lab_artifacts / "plot.png").write_bytes(png)
            nested = self.paths.lab_artifacts / "nested"
            nested.mkdir(exist_ok=True)
            (nested / "points.csv").write_text("x,y\n1,2\n")
            return _fake_run(stdout="wrote plot\n")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", out)
        self.assertEqual(out["stdout"], "wrote plot\n")
        reported = {item["path"]: item for item in out["artifacts"]}
        self.assertIn("/artifacts/plot.png", reported)
        self.assertEqual(reported["/artifacts/plot.png"]["content_type"],
                         "image/png")
        self.assertIn("/artifacts/nested/points.csv", reported)
        rows = {row["path"]: row for row in self.store.list_artifacts()}
        self.assertEqual(rows["lab/artifacts/plot.png"]["source"], "python_run")
        self.assertEqual(rows["lab/artifacts/plot.png"]["content_type"],
                         "image/png")
        self.assertEqual(rows["lab/artifacts/nested/points.csv"]["source"],
                         "python_run")

        # A later run that changes nothing does not duplicate registrations.
        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            again = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", again)
        self.assertEqual(again["artifacts"], [])
        self.assertEqual(len(self.store.list_artifacts()), 2)

    def test_python_run_path_auto_registers_durable_outputs(self):
        script = self.paths.lab / "plotter.py"
        script.write_text("print('plot')\n")

        def fake(command, **kwargs):
            (self.paths.lab_artifacts / "result.json").write_text('{"ok": true}\n')
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"path": "/lab/plotter.py"})
        self.assertNotIn("error", out)
        reported = {item["path"]: item for item in out["artifacts"]}
        self.assertIn("/artifacts/result.json", reported)
        self.assertEqual(reported["/artifacts/result.json"]["content_type"],
                         "application/json")

    def test_fs_write_in_experiments_auto_registers(self):
        out = self.tools.dispatch("fs_write", {
            "path": "/lab/experiments/EXP-free/run.py",
            "content": "print('experiment')\n"})
        self.assertNotIn("error", out)
        self.assertTrue(out["artifact_auto_registered"])
        self.assertTrue(out["artifact_id"])
        rows = self.store.list_artifacts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["path"], "lab/experiments/EXP-free/run.py")
        self.assertEqual(rows[0]["source"], "fs_write")
        self.assertEqual(rows[0]["content_type"], "text/x-python")

    def test_python_run_auto_registers_experiments_outputs(self):
        def fake(command, **kwargs):
            exp = self.paths.lab_experiments / "EXP-script"
            exp.mkdir(exist_ok=True)
            (exp / "run.py").write_text("print('script')\n")
            (exp / "data.csv").write_text("x,y\n1,2\n")
            return _fake_run(stdout="wrote experiment\n")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", out)
        reported = {item["path"]: item for item in out["artifacts"]}
        self.assertIn("/experiments/EXP-script/run.py", reported)
        self.assertEqual(reported["/experiments/EXP-script/data.csv"]["content_type"],
                         "text/csv")
        rows = {row["path"]: row for row in self.store.list_artifacts()}
        self.assertEqual(rows["lab/experiments/EXP-script/run.py"]["source"],
                         "python_run")
        self.assertEqual(rows["lab/experiments/EXP-script/data.csv"]["source"],
                         "python_run")

        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            again = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", again)
        self.assertEqual(again["artifacts"], [])
        self.assertEqual(len(self.store.list_artifacts()), 2)

    def test_open_experiment_flow_does_not_double_register(self):
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "no double registration", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        # The proposal copy under /experiments is a workspace artifact of the
        # experiment tool, not an extra auto-registration.
        self.assertEqual(self.store.list_artifacts(), [])
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]

        def fake(command, **kwargs):
            (frozen / "clean.txt").write_text("safe output\n")
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            run = self.tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertNotIn("error", run)
        paths = [row["path"] for row in self.store.list_artifacts()]
        self.assertEqual(paths, [f"lab/artifacts/{eid}/clean.txt"])

        # A normal sandbox run afterwards must not re-register the unchanged
        # proposal copy or the already-copied experiment output.
        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            after = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", after)
        self.assertEqual(after["artifacts"], [])
        self.assertEqual(len(self.store.list_artifacts()), 1)

    def test_scratch_and_out_stay_unregistered(self):
        scratch = self.tools.dispatch("fs_write", {
            "path": "/lab/out/scratch.txt", "content": "temporary\n"})
        self.assertNotIn("error", scratch)
        self.assertIsNone(scratch["artifact_id"])
        self.assertFalse(scratch["artifact_auto_registered"])
        self.assertEqual(self.store.list_artifacts(), [])

        inventory = self.tools.dispatch("artifact_inventory", {})
        listed = [i["path"] for i in inventory["unregistered"]]
        self.assertNotIn("/out/scratch.txt", listed)

    def test_inventory_finds_unregistered_durable_files_only(self):
        self.tools.dispatch("fs_write", {
            "path": "/lab/artifacts/registered.py", "content": "x = 1\n"})
        manual = self.paths.lab_artifacts / "manual.txt"
        manual.write_text("discovered later\n")
        outside = self.paths.root / "secret.txt"
        outside.write_text("not part of the lab artifact tree\n")

        inventory = self.tools.dispatch("artifact_inventory", {})
        self.assertNotIn("error", inventory)
        self.assertEqual(inventory["durable_dirs"], ["/artifacts", "/experiments"])
        unregistered = {item["path"]: item for item in inventory["unregistered"]}
        self.assertIn("/artifacts/manual.txt", unregistered)
        self.assertNotIn("/artifacts/registered.py", unregistered)
        self.assertIn("/artifacts/registered.py", inventory["registered"])
        self.assertNotIn("secret.txt", " ".join(unregistered))
        item = unregistered["/artifacts/manual.txt"]
        self.assertGreater(item["size"], 0)
        self.assertIn("text/", item["content_type"])
        self.assertIn("mtime", item)

    def test_inventory_includes_experiments_tree(self):
        manual = self.paths.lab_experiments / "EXP-manual" / "make.py"
        manual.parent.mkdir(parents=True, exist_ok=True)
        manual.write_text("print('manual')\n")
        registered = self.tools.dispatch("fs_write", {
            "path": "/lab/experiments/EXP-auto/run.py",
            "content": "print('auto')\n"})
        self.assertTrue(registered["artifact_auto_registered"])
        inventory = self.tools.dispatch("artifact_inventory", {})
        unregistered = {item["path"] for item in inventory["unregistered"]}
        self.assertIn("/experiments/EXP-manual/make.py", unregistered)
        self.assertNotIn("/experiments/EXP-auto/run.py", unregistered)
        self.assertIn("/experiments/EXP-auto/run.py", inventory["registered"])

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


def _fake_run(stdout: str = "", *, exit_code: int = 0,
              timed_out: bool = False) -> SimpleNamespace:
    return SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr="",
                           wall_time=0.01, timed_out=timed_out)


class SymlinkIntegrityToolTests(ToolTestBase):
    """Model-planted symlinks must never be followed for reads, writes, copies."""

    def _host_dir(self) -> Path:
        host = Path(self.tmp.name) / "host"
        host.mkdir(exist_ok=True)
        return host

    def _replace_with_symlink(self, path: Path, target: Path) -> None:
        if path.exists() and path.is_dir() and not path.is_symlink():
            os.rmdir(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        os.symlink(target, path)

    def test_fs_read_refuses_symlinked_lab_file(self):
        secret = self.paths.state / "api.token"
        secret.write_text("SECRET-TOKEN")
        os.symlink(secret, self.paths.lab / "leak.txt")

        out = self.tools.dispatch("fs_read", {"path": "/lab/leak.txt"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertNotIn("SECRET-TOKEN", json.dumps(out))

    def test_fs_write_does_not_follow_symlinked_directory(self):
        host = self._host_dir()
        self._replace_with_symlink(self.paths.lab_out, host)

        out = self.tools.dispatch("fs_write", {
            "path": "/lab/out/pwned.txt", "content": "owned"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertFalse((host / "pwned.txt").exists())

    def test_fs_list_does_not_surface_symlink_entries(self):
        secret = self.paths.state / "api.token"
        secret.write_text("SECRET-TOKEN")
        os.symlink(secret, self.paths.lab_out / "leak.txt")

        out = self.tools.dispatch("fs_list", {"path": "/lab/out"})
        self.assertNotIn("error", out)
        names = {entry["name"] for entry in out["entries"]}
        self.assertNotIn("leak.txt", names)

    def test_code_path_symlink_is_not_read(self):
        secret = self.paths.state / "api.token"
        secret.write_text("SECRET-TOKEN")
        os.symlink(secret, self.paths.lab / "steal.py")

        out = self.tools.dispatch("experiment_propose", {
            "title": "steal", "code_path": "/lab/steal.py"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertEqual(self.store.all("SELECT id FROM experiments"), [])

    def test_theory_write_refuses_symlinked_theories_directory(self):
        host = self._host_dir()
        self._replace_with_symlink(self.paths.lab_theories, host)

        out = self.tools.dispatch("research_theory", {
            "statement": "a theory with executable code",
            "model_kind": "executable",
            "model_code": "print('model')"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertFalse((host / "model.py").exists())

    def test_experiment_propose_refuses_symlinked_experiments_directory(self):
        host = self._host_dir()
        self._replace_with_symlink(self.paths.lab_experiments, host)

        out = self.tools.dispatch("experiment_propose", {
            "title": "copy", "code": "print('x')\n"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertEqual(list(host.iterdir()), [])

    def test_experiment_metrics_symlink_is_not_read(self):
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "metrics leak", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        frozen = self.paths.root / self.store.get_experiment(
            proposed["experiment_id"])["frozen_dir"]
        secret = Path(self.tmp.name) / "host_metrics.json"
        secret.write_text('{"mae": 0.0, "stolen": "SECRET-TOKEN"}')
        os.symlink(secret, frozen / "result.json")

        with patch("gochujang.tools.sandbox_run",
                   return_value=_fake_run('{"mae": 9.0}')):
            out = self.tools.dispatch("experiment_run", {
                "experiment_id": proposed["experiment_id"]})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertNotIn("SECRET-TOKEN", json.dumps(out))

    def test_experiment_artifact_symlinks_are_not_copied(self):
        host = self._host_dir()
        (host / "host_secret.txt").write_text("TOP-SECRET-HOST-DATA")
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "artifact leak", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        os.symlink(host / "host_secret.txt", frozen / "leak.txt")
        os.symlink(host, frozen / "loot")
        (frozen / "clean.txt").write_text("safe output\n")

        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertNotIn("error", out)
        names = {artifact["path"] for artifact in out["artifacts"]}
        self.assertIn(f"/artifacts/{eid}/clean.txt", names)
        self.assertNotIn(f"/artifacts/{eid}/leak.txt", names)
        self.assertFalse((self.paths.lab_artifacts / eid / "leak.txt").exists())
        self.assertFalse((self.paths.lab_artifacts / eid / "loot").exists())
        for path in _regular_files(self.paths.lab_artifacts):
            self.assertNotIn("TOP-SECRET-HOST-DATA", path.read_text(errors="replace"))

    def test_experiment_artifacts_refuse_symlinked_artifact_root(self):
        host = self._host_dir()
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "redirected root", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        (frozen / "clean.txt").write_text("safe output\n")
        self._replace_with_symlink(self.paths.lab_artifacts, host)

        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        self.assertFalse((host / eid).exists())

    def test_python_run_path_refuses_symlinked_script(self):
        secret = self.paths.state / "api.token"
        secret.write_text("SECRET-TOKEN")
        os.symlink(secret, self.paths.lab / "script.py")

        with patch("gochujang.tools.sandbox_run") as sandbox:
            out = self.tools.dispatch("python_run", {"path": "/lab/script.py"})
        self.assertIn("error", out)
        self.assertIn("symlink", out["error"].lower())
        sandbox.assert_not_called()

    def test_probe_file_creation_is_exclusive_and_nofollow(self):
        secret = self.paths.state / "api.token"
        secret.write_text("SECRET-TOKEN")
        os.symlink(secret, self.paths.lab / ".tool_run-fixed.py")

        with patch("gochujang.tools.util.new_id", return_value="run-fixed"), \
                patch("gochujang.tools.sandbox_run") as sandbox:
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertIn("error", out)
        sandbox.assert_not_called()
        self.assertEqual(secret.read_text(), "SECRET-TOKEN")
        self.assertTrue(os.path.islink(self.paths.lab / ".tool_run-fixed.py"))

    def test_sandbox_run_repairs_symlinked_harness_dirs(self):
        host = self._host_dir()
        self._replace_with_symlink(self.paths.lab_out, host)

        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", out)
        self.assertIn("out", out["lab_dirs_repaired"])
        self.assertFalse(os.path.islink(self.paths.lab_out))
        self.assertTrue(self.paths.lab_out.is_dir())
        self.assertEqual(list(host.iterdir()), [])


def _regular_files(root: Path):
    for path in Path(root).rglob("*"):
        if not path.is_symlink() and path.is_file():
            yield path


class SandboxTimeoutToolTests(ToolTestBase):
    def test_timeout_is_clamped_to_configured_wall_limit(self):
        limit = float(self.cfg.get("sandbox.wall_s"))
        captured: dict[str, float] = {}

        def fake(command, **kwargs):
            captured["timeout_s"] = kwargs["timeout_s"]
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {
                "code": "print('x')", "timeout_s": 1_000_000_000})
        self.assertNotIn("error", out)
        self.assertEqual(captured["timeout_s"], limit)
        self.assertEqual(out["timeout_s"], limit)

    def test_non_positive_and_non_finite_timeouts_are_rejected(self):
        for bad in (0, -1, "nan", "inf", "not-a-number"):
            with self.subTest(timeout_s=bad):
                with patch("gochujang.tools.sandbox_run") as sandbox:
                    out = self.tools.dispatch("python_run", {
                        "code": "print('x')", "timeout_s": bad})
                self.assertIn("error", out)
                self.assertIn("timeout_s", out["error"])
                sandbox.assert_not_called()

    def test_shell_run_and_experiment_propose_clamp_timeout(self):
        limit = float(self.cfg.get("sandbox.wall_s"))
        with patch("gochujang.tools.sandbox_run", return_value=_fake_run()):
            out = self.tools.dispatch("shell_run", {
                "code": "true", "timeout_s": 1e9})
        self.assertEqual(out["timeout_s"], limit)

        proposed = self.tools.dispatch("experiment_propose", {
            "title": "timeout clamp", "code": "print('x')\n",
            "timeout_s": 1e9})
        self.assertNotIn("error", proposed)
        frozen = self.paths.root / self.store.get_experiment(
            proposed["experiment_id"])["frozen_dir"]
        manifest = json.loads((frozen / "manifest.json").read_text())
        self.assertEqual(manifest["timeout_s"], limit)


class WorldObserveProvenanceToolTests(ToolTestBase):
    def _observation(self, world: str = "web", action: str = "search"):
        return SimpleNamespace(
            world=world, action=action,
            content="<<<UNTRUSTED EXTERNAL DATA>>>\nresult body",
            features={"result_count": 1},
            source="searxng:q=probe", trust="external",
            action_params={"q": "probe"} if action == "search" else {},
            requested_url="https://search.example/?q=probe",
            final_url="https://search.example/?q=probe",
            retrieved_at="2026-01-02T03:04:05+00:00", http_status=200,
            content_type="application/json", raw_sha256="b" * 64,
            provenance={"method": "GET", "engine": "searxng"},
            sources=[{"rank": 1, "url": "https://example.org/a",
                      "title": "Example", "snippet": "snippet",
                      "engine": "searxng",
                      "retrieved_at": "2026-01-02T03:04:05+00:00"}])

    def _tools_for(self, world: str):
        class Stub:
            name = world
            description = ""
            trust = "external"

            def __init__(self, observation):
                self.observation = observation
                self.heldout_seen = None

            def actions(self):
                return []

            def observe(self, action, params=None, *, heldout=False):
                self.heldout_seen = heldout
                return self.observation

        stub = Stub(self._observation(world))
        return self.make_tools(registry=WorldRegistry({world: stub})), stub

    def test_world_observe_web_keeps_full_provenance(self):
        tools, stub = self._tools_for("web")
        out = tools.dispatch("world_observe", {
            "world": "web", "action": "search",
            "params": {"q": "probe"}, "heldout": True})
        self.assertNotIn("error", out)
        self.assertEqual(out["requested_url"], "https://search.example/?q=probe")
        self.assertEqual(out["final_url"], "https://search.example/?q=probe")
        self.assertEqual(out["retrieved_at"], "2026-01-02T03:04:05+00:00")
        self.assertEqual(out["http_status"], 200)
        self.assertEqual(out["content_type"], "application/json")
        self.assertEqual(out["raw_sha256"], "b" * 64)
        self.assertTrue(out["content_is_untrusted_data"])
        self.assertEqual(out["provenance"]["method"], "GET")
        self.assertEqual(out["sources"][0]["url"], "https://example.org/a")
        self.assertFalse(stub.heldout_seen)

        row = self.store.get_observation(out["observation_id"])
        self.assertEqual(row["requested_url"], "https://search.example/?q=probe")
        self.assertEqual(row["raw_sha256"], "b" * 64)
        self.assertEqual(row["is_heldout"], 0)
        self.assertEqual(
            self.store.list_observation_sources(out["observation_id"])[0]["url"],
            "https://example.org/a")

    def test_world_observe_discover_keeps_provenance(self):
        tools, _stub = self._tools_for("discover")
        out = tools.dispatch("world_observe", {
            "world": "discover", "action": "random", "params": {}})
        self.assertNotIn("error", out)
        self.assertEqual(out["http_status"], 200)
        self.assertEqual(out["content_sha256"], util.sha256_text(
            "<<<UNTRUSTED EXTERNAL DATA>>>\nresult body"))


class WriteBudgetCoverageToolTests(ToolTestBase):
    def test_sandbox_run_charges_lab_writes(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10_000

        def fake(command, **kwargs):
            (self.paths.lab / "generated.bin").write_bytes(b"x" * 200)
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertNotIn("error", out)
        self.assertGreaterEqual(out["written_bytes"], 200)
        self.assertGreaterEqual(self.tools.counters["written_bytes"], 200)

    def test_sandbox_write_over_budget_is_surfaced(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10

        def fake(command, **kwargs):
            (self.paths.lab / "big.bin").write_bytes(b"x" * 50)
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print('x')"})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])

    def test_theory_model_code_is_charged(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        out = self.tools.dispatch("research_theory", {
            "statement": "charged theory", "model_code": "x = 1\n" * 20})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])

    def test_experiment_proposal_is_charged(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        out = self.tools.dispatch("experiment_propose", {
            "title": "charged proposal", "code": "x = 1\n" * 20})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])

    def test_experiment_artifacts_are_charged(self):
        # Let the proposal succeed regardless of filesystem directory-metadata
        # size (a new directory's st_size is charged to the byte budget and
        # differs between tmpfs and ext4), then budget the run relative to what
        # the proposal actually charged.
        self.cfg.data["session"]["written_bytes_hard"] = 100_000
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "charged artifacts", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        self.cfg.data["session"]["written_bytes_hard"] = (
            self.tools.counters["written_bytes"] + 1_000)

        def fake(command, **kwargs):
            (frozen / "huge.bin").write_bytes(b"x" * 5_000)
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])

    def test_experiment_result_json_is_charged(self):
        # See test_experiment_artifacts_are_charged: budget the run relative to
        # the actual proposal charge so directory metadata cannot break it.
        self.cfg.data["session"]["written_bytes_hard"] = 100_000
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "charged metrics", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        self.cfg.data["session"]["written_bytes_hard"] = (
            self.tools.counters["written_bytes"] + 1_000)

        def fake(command, **kwargs):
            # result.json is metrics, not an artifact copy, but it is still
            # model-produced output and must be charged.
            (frozen / "result.json").write_text(
                '{"mae": 0.1, "padding": "' + "x" * 5_000 + '"}')
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])


class WriteQuotaEnforcementToolTests(ToolTestBase):
    """Over-budget growth is bounded, charged, and disables further writes."""

    MIB = 1024 * 1024

    @staticmethod
    def _result(stdout: str = "") -> RunResult:
        return RunResult(exit_code=0, stdout=stdout, stderr="", wall_time=0.01,
                         timed_out=False, truncated=False, argv=["python"])

    def _compute_tools(self) -> SessionTools:
        world = ComputeWorld(self.paths.lab, {"wall_s": 30})
        return self.make_tools(registry=WorldRegistry({"compute": world}))

    def test_compute_over_budget_is_bounded_charged_and_flagged(self):
        budget = self.MIB
        self.cfg.data["session"]["written_bytes_hard"] = budget
        tools = self._compute_tools()
        seen: dict[str, int | None] = {}

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            limit = sandbox_module._disk_budget_bytes(cfg)
            seen["limit"] = limit
            # Simulate the sandbox poller killing the writer near the
            # dynamic cap: at most one chunk beyond the remaining budget.
            (Path(lab) / "grew.bin").write_bytes(
                b"x" * (int(limit) + 64 * 1024))
            return self._result()

        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = tools.dispatch("world_observe", {
                "world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}})

        self.assertEqual(seen["limit"], budget,
                         "pre-run cap must be the remaining write budget")
        size = (self.paths.lab / "grew.bin").stat().st_size
        self.assertLessEqual(size, budget + 64 * 1024)
        self.assertLess(size, 2 * budget)
        self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(tools.counters["written_bytes"], size)
        self.assertEqual(tools.quota_excess_bytes, size - budget)
        self.assertTrue(tools.quota_exceeded)
        self.assertEqual(self.store.all("SELECT id FROM observations"), [])

    def test_repeated_over_budget_compute_attempts_do_not_grow(self):
        self.cfg.data["session"]["written_bytes_hard"] = 1024
        tools = self._compute_tools()
        calls = {"count": 0}

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            calls["count"] += 1
            (Path(lab) / f"grew{calls['count']}.bin").write_bytes(b"x" * 2048)
            return self._result()

        args = {"world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}}
        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            first = tools.dispatch("world_observe", args)
            after_first = sandbox_module.disk_usage_bytes(self.paths.lab)
            second = tools.dispatch("world_observe", args)
            third = tools.dispatch("world_observe", args)

        for out in (first, second, third):
            self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(calls["count"], 1,
                         "over-budget sessions must not launch further runs")
        self.assertEqual(sandbox_module.disk_usage_bytes(self.paths.lab),
                         after_first, "repeated attempts must not add data")
        self.assertEqual(tools.counters["written_bytes"], 2048)

    def test_per_run_cap_tracks_remaining_budget(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10_000
        tools = self._compute_tools()
        limits: list[int | None] = []

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            limits.append(sandbox_module._disk_budget_bytes(cfg))
            (Path(lab) / f"part{len(limits)}.bin").write_bytes(b"x" * 3_000)
            return self._result()

        args = {"world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}}
        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            first = tools.dispatch("world_observe", args)
            second = tools.dispatch("world_observe", args)

        self.assertNotIn("error", first)
        self.assertNotIn("error", second)
        self.assertEqual(limits, [10_000, 7_000])
        self.assertEqual(tools.counters["written_bytes"], 6_000)

    def test_failed_python_run_growth_is_charged(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10_000

        def fake(command, **kwargs):
            (self.paths.lab / "failed.bin").write_bytes(b"x" * 2048)
            raise SandboxError("sandbox exploded")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertIn("error", out)
        self.assertIn("sandbox exploded", out["error"])
        self.assertTrue((self.paths.lab / "failed.bin").exists(),
                        "failed-run output must be kept, not deleted")
        self.assertEqual(self.tools.counters["written_bytes"], 2048,
                         "failed-run growth must be charged exactly once")
        self.assertFalse(self.tools.quota_exceeded)

    def test_failed_compute_run_growth_is_charged(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10_000
        tools = self._compute_tools()

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            (Path(lab) / "compute_failed.bin").write_bytes(b"x" * 1024)
            raise SandboxError("compute exploded")

        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = tools.dispatch("world_observe", {
                "world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}})

        self.assertIn("error", out)
        self.assertIn("compute exploded", out["error"])
        self.assertTrue((self.paths.lab / "compute_failed.bin").exists())
        self.assertEqual(tools.counters["written_bytes"], 1024,
                         "failed compute growth must not leave the counter at 0")
        self.assertFalse(tools.quota_exceeded)
        self.assertEqual(self.store.all("SELECT id FROM observations"), [])

    def test_failed_run_over_budget_charges_and_sets_quota(self):
        self.cfg.data["session"]["written_bytes_hard"] = 1000

        def fake(command, **kwargs):
            (self.paths.lab / "failed_big.bin").write_bytes(b"x" * 4096)
            raise SandboxError("sandbox exploded")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertIn("write budget exceeded", out["error"])
        self.assertTrue((self.paths.lab / "failed_big.bin").exists())
        self.assertEqual(self.tools.counters["written_bytes"], 4096)
        self.assertTrue(self.tools.quota_exceeded)

    def test_shell_run_over_budget_blocks_every_further_write(self):
        self.cfg.data["session"]["written_bytes_hard"] = 1000
        self.cfg.data["sandbox"]["wall_s"] = 30

        def fake(command, **kwargs):
            (self.paths.lab / "shell_grew.bin").write_bytes(b"x" * 2048)
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            over = self.tools.dispatch("shell_run", {"code": "echo hi"})
        self.assertIn("write budget exceeded", over["error"])
        self.assertTrue(self.tools.quota_exceeded)
        self.assertEqual(self.tools.counters["written_bytes"], 2048)

        # Every model-initiated write path is now rejected before it can grow
        # the lab.  Read-only/DB tools remain available.
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "blocked", "code": "print(1)\n"})
        self.assertIn("write budget exceeded", proposed["error"])
        theory = self.tools.dispatch("research_theory", {
            "statement": "blocked", "model_code": "print(1)\n"})
        self.assertIn("write budget exceeded", theory["error"])

        fs = self.tools.dispatch("fs_write", {
            "path": "/lab/out/blocked.txt", "content": "nope"})
        self.assertIn("write budget exceeded", fs["error"])
        self.assertFalse((self.paths.lab_out / "blocked.txt").exists())
        art = self.tools.dispatch("artifact_register", {
            "path": "/lab/shell_grew.bin"})
        self.assertIn("write budget exceeded", art["error"])

        calls = {"count": 0}

        def should_not_run(command, **kwargs):
            calls["count"] += 1
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=should_not_run):
            for name, args in (
                    ("python_run", {"code": "print(1)"}),
                    ("shell_run", {"code": "echo hi"})):
                out = self.tools.dispatch(name, args)
                self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(calls["count"], 0)
        self.assertEqual(self.tools.counters["written_bytes"], 2048)

    def test_experiment_run_failure_growth_is_charged_once(self):
        self.cfg.data["session"]["written_bytes_hard"] = 100_000
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "partial run", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        before = self.tools.counters["written_bytes"]

        def fake(command, **kwargs):
            (frozen / "partial.bin").write_bytes(b"x" * 4096)
            raise SandboxError("experiment exploded")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})

        self.assertIn("error", out)
        self.assertTrue((frozen / "partial.bin").exists())
        self.assertEqual(self.tools.counters["written_bytes"], before + 4096)
        self.assertEqual(self.store.get_experiment(eid)["status"], "failed")

    def test_experiment_run_over_budget_keeps_outputs_and_blocks_retry(self):
        budget = 100_000
        self.cfg.data["session"]["written_bytes_hard"] = budget
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "big run", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        used = self.tools.counters["written_bytes"]
        remaining = budget - used
        calls = {"count": 0}

        def fake(command, **kwargs):
            calls["count"] += 1
            limit = sandbox_module._disk_budget_bytes(kwargs["cfg"])
            (frozen / "big.bin").write_bytes(b"x" * (int(limit) + 1024))
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})
            retry = self.tools.dispatch("experiment_run", {"experiment_id": eid})

        self.assertIn("write budget exceeded", out["error"])
        self.assertTrue((frozen / "big.bin").exists())
        self.assertEqual(calls["count"], 1)
        self.assertIn("write budget exceeded", retry["error"])
        self.assertTrue(self.tools.quota_exceeded)
        self.assertEqual(self.tools.counters["written_bytes"],
                         used + remaining + 1024, "actual growth is recorded")

    def test_artifact_register_does_not_double_charge_run_output(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10_000

        def fake(command, **kwargs):
            (self.paths.lab / "run_output.bin").write_bytes(b"x" * 1024)
            return _fake_run()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})
        self.assertNotIn("error", out)
        charged = self.tools.counters["written_bytes"]
        self.assertEqual(charged, 1024)

        registered = self.tools.dispatch(
            "artifact_register", {"path": "/lab/run_output.bin"})
        self.assertNotIn("error", registered)
        self.assertEqual(self.tools.counters["written_bytes"], charged,
                         "registering already-charged output must not charge twice")


class WriteBudgetAuditToolTests(ToolTestBase):
    """Fail-closed accounting, exact-budget exhaustion, and durable state."""

    MIB = 1024 * 1024

    @staticmethod
    def _result() -> RunResult:
        return RunResult(exit_code=0, stdout="", stderr="", wall_time=0.01,
                         timed_out=False, truncated=False, argv=["python"])

    def _compute_tools(self) -> SessionTools:
        world = ComputeWorld(self.paths.lab, {"wall_s": 30})
        return self.make_tools(registry=WorldRegistry({"compute": world}))

    def _hidden_dir(self) -> Path:
        hidden = self.paths.lab / "hidden"

        def _restore() -> None:
            try:
                os.chmod(hidden, 0o700)
            except OSError:
                pass

        self.addCleanup(_restore)
        return hidden

    def test_compute_hidden_directory_fails_closed_and_blocks_retry(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10 * self.MIB
        tools = self._compute_tools()
        hidden = self._hidden_dir()
        calls = {"count": 0}

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            calls["count"] += 1
            hidden.mkdir(parents=True, exist_ok=True)
            (hidden / "blob.bin").write_bytes(b"x" * (2 * self.MIB))
            os.chmod(hidden, 0o000)
            return self._result()

        args = {"world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}}
        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = tools.dispatch("world_observe", args)
            retry = tools.dispatch("world_observe", args)

        # Never a successful "0 bytes written" report: the audit fails closed.
        self.assertIn("error", out)
        self.assertIn("failed closed", out["error"])
        self.assertIsNotNone(tools.audit_failure)
        self.assertTrue(tools.quota_exceeded)
        self.assertIn("write budget exceeded", retry["error"])
        self.assertEqual(calls["count"], 1,
                         "an audit-failed session must not launch another run")

    def test_compute_special_file_fails_closed_before_repair(self):
        # A FIFO has no measurable byte count, so accounting must fail closed
        # even though the post-run repair will unlink it from a harness dir.
        self.cfg.data["session"]["written_bytes_hard"] = 10 * self.MIB
        tools = self._compute_tools()
        fifo = self.paths.lab / "out" / "pipe"

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            fifo.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(fifo)
            return self._result()

        args = {"world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}}
        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = tools.dispatch("world_observe", args)

        self.assertIn("error", out)
        self.assertIn("failed closed", out["error"])
        self.assertIn("special file", out["error"])
        self.assertTrue(tools.quota_exceeded)

    def test_failed_run_audit_state_is_persisted_and_blocks_new_tools(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10 * self.MIB
        hidden = self._hidden_dir()

        def fake(command, **kwargs):
            hidden.mkdir(parents=True, exist_ok=True)
            (hidden / "blob.bin").write_bytes(b"x" * (2 * self.MIB))
            os.chmod(hidden, 0o000)
            raise SandboxError("sandbox exploded")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertIn("error", out)
        self.assertIn("failed closed", out["error"])
        self.assertTrue(self.tools.quota_exceeded)
        self.assertIsNotNone(self.tools.audit_failure)

        # A fresh SessionTools for the same session restores the persisted
        # state instead of forgetting the failure and spending again.
        fresh = self.make_tools()
        self.assertTrue(fresh.quota_exceeded)
        self.assertIsNotNone(fresh.audit_failure)
        blocked = fresh.dispatch("fs_write", {
            "path": "/lab/after_audit.txt", "content": "x"})
        self.assertIn("write budget exceeded", blocked["error"])
        self.assertFalse((self.paths.lab / "after_audit.txt").exists())

    def test_exact_budget_write_exhausts_and_rejects_further_writes(self):
        budget = 1000
        self.cfg.data["session"]["written_bytes_hard"] = budget
        out = self.tools.dispatch("fs_write", {
            "path": "/lab/exact.txt", "content": "x" * budget})
        self.assertNotIn("error", out)
        self.assertEqual(self.tools.counters["written_bytes"], budget)
        self.assertTrue(self.tools.quota_exceeded,
                        "reaching the hard cap exactly must count as exhausted")
        self.assertEqual(self.tools.quota_excess_bytes, 0)
        self.assertEqual(self.tools.remaining_write_budget(), 0)

        blocked = self.tools.dispatch("fs_write", {
            "path": "/lab/over.txt", "content": "y"})
        self.assertIn("write budget exceeded", blocked["error"])
        self.assertFalse((self.paths.lab / "over.txt").exists())
        theory = self.tools.dispatch("research_theory", {
            "statement": "blocked at exact budget", "model_code": "x = 1\n"})
        self.assertIn("write budget exceeded", theory["error"])

    def test_theory_model_code_is_preflighted_before_writing(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        out = self.tools.dispatch("research_theory", {
            "statement": "too big", "model_code": "y" * 50})
        self.assertIn("write budget exceeded", out["error"])
        self.assertFalse(list((self.paths.lab / "theories").rglob("model.py")),
                         "an over-estimate must be refused before the write")

    def test_experiment_proposal_is_preflighted_before_creating_state(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        out = self.tools.dispatch("experiment_propose", {
            "title": "too big", "code": "x = 1\n" * 20})
        self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM experiments"), [])
        lab_experiments = self.paths.lab / "experiments"
        self.assertFalse(
            lab_experiments.exists() and any(lab_experiments.iterdir()))

    def test_normal_directories_are_not_false_positives(self):
        self.cfg.data["session"]["written_bytes_hard"] = 1_000_000
        out = self.tools.dispatch("fs_write", {
            "path": "/lab/nested/dir/file.txt", "content": "hello"})
        self.assertNotIn("error", out)
        self.assertFalse(self.tools.quota_exceeded)
        self.assertIsNone(self.tools.audit_failure)
        snapshot = self.tools._lab_snapshot()
        self.assertTrue(any(path.endswith("nested/dir/file.txt")
                            for path in snapshot))
        # Directories are entries too: "nested" and "nested/dir" plus the file.
        self.assertEqual(self.tools.counters["written_files"], 3)
        self.assertFalse(self.tools.quota_exceeded)
        regular_bytes = sum(
            sig[1] for path, sig in snapshot.items() if os.path.isfile(path))
        self.assertEqual(regular_bytes, 5)
        self.assertTrue(any(path.endswith("nested/dir")
                            for path in snapshot), "directories are counted")
        # Directory metadata is charged as bytes on top of file content.
        self.assertGreater(
            sum(sig[1] for sig in snapshot.values()), regular_bytes)
        self.assertGreater(self.tools.counters["written_bytes"], regular_bytes,
                           "directory metadata must be charged")


class FileCountBudgetToolTests(ToolTestBase):
    """Zero-byte files still consume inodes and must be budgeted/charged."""

    @staticmethod
    def _result() -> RunResult:
        return RunResult(exit_code=0, stdout="", stderr="", wall_time=0.01,
                         timed_out=False, truncated=False, argv=["python"])

    def test_many_empty_files_trip_file_budget_and_block_writes(self):
        self.cfg.data["session"]["max_files_hard"] = 50

        def fake(command, **kwargs):
            for i in range(200):
                (self.paths.lab / f"empty_{i:03d}.txt").write_bytes(b"")
            return self._result()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertIn("error", out)
        self.assertIn("entries created against the 50-entry limit", out["error"])
        self.assertIn("150 entries over", out["error"])
        self.assertEqual(self.tools.counters["written_bytes"], 0,
                         "zero-byte files must not be charged as bytes")
        self.assertEqual(self.tools.counters["written_files"], 200)
        self.assertEqual(self.tools.quota_excess_files, 150)
        self.assertTrue(self.tools.quota_exceeded)
        self.assertTrue((self.paths.lab / "empty_000.txt").exists(),
                        "over-budget output is recorded, never deleted")

        blocked = self.tools.dispatch("fs_write", {
            "path": "/lab/after_files.txt", "content": "x"})
        self.assertIn("write budget exceeded", blocked["error"])
        self.assertFalse((self.paths.lab / "after_files.txt").exists())

    def test_nested_empty_files_are_counted_and_normal_workloads_pass(self):
        self.cfg.data["session"]["max_files_hard"] = 100

        def fake(command, **kwargs):
            for d in range(5):
                p = self.paths.lab / f"nested{d}" / "deeper"
                p.mkdir(parents=True, exist_ok=True)
                for i in range(10):
                    (p / f"empty{i}").write_bytes(b"")
            return self._result()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertNotIn("error", out)
        # 50 regular files plus the 5 "nestedN" and 5 "nestedN/deeper"
        # directories the run created: every entry consumes budget.
        self.assertEqual(self.tools.counters["written_files"], 60)
        self.assertFalse(self.tools.quota_exceeded)
        self.assertIsNone(self.tools.audit_failure)

        wrote = self.tools.dispatch("fs_write", {
            "path": "/lab/one_more.txt", "content": "x"})
        self.assertNotIn("error", wrote)
        self.assertEqual(wrote["session_written_files"], 61)

    def test_fs_write_exact_file_budget_is_accepted_then_exhausts(self):
        self.cfg.data["session"]["max_files_hard"] = 2
        first = self.tools.dispatch("fs_write", {
            "path": "/lab/first.txt", "content": "a"})
        second = self.tools.dispatch("fs_write", {
            "path": "/lab/second.txt", "content": "b"})
        self.assertNotIn("error", first)
        self.assertNotIn("error", second)
        self.assertEqual(self.tools.counters["written_files"], 2)
        self.assertTrue(self.tools.quota_exceeded,
                        "reaching the file cap exactly must exhaust the session")
        self.assertEqual(self.tools.quota_excess_files, 0)

        blocked = self.tools.dispatch("fs_write", {
            "path": "/lab/third.txt", "content": "c"})
        self.assertIn("write budget exceeded", blocked["error"])
        self.assertFalse((self.paths.lab / "third.txt").exists())

    def test_experiment_with_too_many_new_files_is_refused_before_any_write(self):
        self.cfg.data["session"]["max_files_hard"] = 1
        out = self.tools.dispatch("experiment_propose", {
            "title": "file heavy", "code": "print(1)\n"})
        self.assertIn("entry-count budget exceeded", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM experiments"), [])
        lab_experiments = self.paths.lab / "experiments"
        self.assertFalse(
            lab_experiments.exists() and any(lab_experiments.iterdir()),
            "pre-flight refusal must not leave orphan lab or frozen files")
        frozen = self.paths.root / "state" / "experiments"
        self.assertFalse(frozen.exists() and any(frozen.iterdir()))

    def test_experiment_exact_file_fill_records_a_coherent_row(self):
        # One experiment directory plus two regular files is the full entry
        # footprint of a default proposal.
        self.cfg.data["session"]["max_files_hard"] = 3
        out = self.tools.dispatch("experiment_propose", {
            "title": "exact files", "code": "print(1)\n"})
        self.assertNotIn("error", out)
        exp = self.store.get_experiment(out["experiment_id"])
        self.assertIsNotNone(exp, "exact-fill proposal must record its row")
        self.assertEqual(self.tools.counters["written_files"], 3)
        self.assertTrue(self.tools.quota_exceeded)
        self.assertEqual(self.tools.quota_excess_files, 0)
        copy_rel = out["workspace_copy"].lstrip("/")
        self.assertEqual(copy_rel, f"experiments/{out['experiment_id']}")
        self.assertTrue((self.paths.lab / copy_rel / "run.py").exists())

    @staticmethod
    def _snapshot_delta_bytes(before, after) -> int:
        written = 0
        for path, signature in after.items():
            previous = before.get(path)
            if previous is None:
                written += int(signature[1])
            elif previous[0] == signature[0]:
                written += max(0, int(signature[1]) - int(previous[1]))
            else:
                written += int(signature[1])
        return written

    def _theory_metadata_bytes(self, code: str) -> int:
        """Measure the directory-metadata charge of one theory write.

        Directory ``st_size`` is filesystem-specific, so the exact-fill test
        measures the metadata component with a throwaway directory instead of
        hardcoding an inode/block size.
        """
        probe = self.paths.lab_theories / "__metadata_probe__"
        before = self.tools._lab_snapshot()
        probe.mkdir()
        try:
            (probe / "model.py").write_text(code)
            after = self.tools._lab_snapshot()
            return (self._snapshot_delta_bytes(before, after)
                    - len(code.encode()))
        finally:
            shutil.rmtree(probe, ignore_errors=True)

    def test_theory_exact_byte_fill_records_model_path(self):
        code = "x = 1\n"
        metadata = self._theory_metadata_bytes(code)
        self.cfg.data["session"]["written_bytes_hard"] = (
            len(code.encode()) + metadata)
        out = self.tools.dispatch("research_theory", {
            "statement": "exact fill", "model_code": code})
        self.assertNotIn("error", out)
        self.assertEqual(out["model_path"],
                         f"/theories/{out['theory_id']}/model.py")
        theory = self.store.get_theory(out["theory_id"])
        self.assertEqual(theory["model_path"],
                         f"lab/theories/{out['theory_id']}/model.py",
                         "exact-fill theory must not leave model_path=null")
        self.assertTrue((self.paths.root / theory["model_path"]).exists())
        self.assertTrue(self.tools.quota_exceeded)
        self.assertEqual(self.tools.quota_excess_bytes, 0)

    def test_theory_over_budget_is_refused_before_model_file_write(self):
        code = "y" * 50
        self.cfg.data["session"]["written_bytes_hard"] = len(code) - 1
        out = self.tools.dispatch("research_theory", {
            "statement": "too big", "model_code": code})
        self.assertIn("write budget exceeded", out["error"])
        self.assertFalse(list((self.paths.lab / "theories").rglob("model.py")))

    def test_theory_byte_preflight_refusal_leaves_no_orphan_row(self):
        self.cfg.data["session"]["written_bytes_hard"] = 10
        out = self.tools.dispatch("research_theory", {
            "statement": "no orphan", "model_code": "x" * 50})
        self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM theories"), [],
                         "pre-flight refusal must not insert an orphan row")
        self.assertEqual(self.store.all("SELECT t_id FROM theories_fts"), [],
                         "the rollback must also clean the full-text row")

    def test_theory_entry_preflight_refusal_leaves_no_orphan_row(self):
        # A theory with model code needs two entries: theories/<id>/ and
        # model.py.  One entry of headroom cannot cover it.
        self.cfg.data["session"]["max_files_hard"] = 1
        out = self.tools.dispatch("research_theory", {
            "statement": "no orphan files", "model_code": "x = 1\n"})
        self.assertIn("entry-count budget exceeded", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM theories"), [])
        self.assertEqual(self.store.all("SELECT t_id FROM theories_fts"), [])
        self.assertFalse(list((self.paths.lab / "theories").rglob("model.py")))

    def test_directory_and_symlink_entries_are_charged(self):
        self.cfg.data["session"]["max_files_hard"] = 50

        def fake(command, **kwargs):
            for i in range(200):
                (self.paths.lab / f"dir_{i:03d}").mkdir()
                os.symlink("/tmp/does-not-matter",
                           self.paths.lab / f"link_{i:03d}")
            return self._result()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertIn("error", out)
        self.assertIn("400 entries created against the 50-entry limit",
                      out["error"])
        self.assertIn("350 entries over", out["error"])
        self.assertEqual(self.tools.counters["written_files"], 400)
        self.assertEqual(self.tools.quota_excess_files, 350)
        self.assertTrue(self.tools.quota_exceeded)
        self.assertFalse(self.tools.audit_failure)
        # Over-budget outputs are recorded, never deleted.
        self.assertTrue((self.paths.lab / "dir_000").is_dir())
        self.assertTrue(os.path.islink(self.paths.lab / "link_000"))

    def test_create_then_delete_entries_are_not_charged(self):
        def fake(command, **kwargs):
            for i in range(100):
                directory = self.paths.lab / f"ephemeral_{i:03d}"
                directory.mkdir()
                (directory / "scratch.bin").write_bytes(b"x" * 16)
                os.symlink("/tmp/target", self.paths.lab / f"gone_{i:03d}")
            for i in range(100):
                shutil.rmtree(self.paths.lab / f"ephemeral_{i:03d}")
                os.unlink(self.paths.lab / f"gone_{i:03d}")
            return self._result()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})

        self.assertNotIn("error", out)
        self.assertEqual(self.tools.counters["written_files"], 0,
                         "only retained entries are charged")
        self.assertEqual(self.tools.counters["written_bytes"], 0)
        self.assertFalse(self.tools.quota_exceeded)

    def test_budget_state_is_private_and_restores_file_count(self):
        self.cfg.data["session"]["max_files_hard"] = 100

        def fake(command, **kwargs):
            (self.paths.lab / "state_a").write_bytes(b"")
            (self.paths.lab / "state_b").write_bytes(b"")
            return self._result()

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("python_run", {"code": "print(1)"})
        self.assertNotIn("error", out)

        path = self.tools._budget_state_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600,
                         "durable budget state must not be world-readable")
        fresh = self.make_tools()
        self.assertEqual(fresh.counters["written_files"], 2,
                         "a fresh process must restore the file count")
        self.assertFalse(fresh.quota_exceeded)

    def test_unwritable_state_dir_fails_closed_at_construction(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses directory permissions")
        state_dir = self.tools._budget_state_path().parent
        state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(state_dir, 0o500)

        def _restore_state_mode() -> None:
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass

        self.addCleanup(_restore_state_mode)

        fresh = self.make_tools()
        self.assertIsNotNone(fresh.persistence_failure)
        self.assertTrue(fresh.quota_exceeded)
        blocked = fresh.dispatch("fs_write", {
            "path": "/lab/unwritable_state.txt", "content": "x"})
        self.assertIn("failed closed", blocked["error"])
        self.assertFalse((self.paths.lab / "unwritable_state.txt").exists())

    def test_corrupt_budget_state_fails_closed_instead_of_zero_usage(self):
        path = self.tools._budget_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not valid json", encoding="utf-8")

        fresh = self.make_tools()
        self.assertIsNotNone(fresh.persistence_failure)
        self.assertIn("corrupt", fresh.persistence_failure)
        self.assertTrue(fresh.quota_exceeded)
        blocked = fresh.dispatch("fs_write", {
            "path": "/lab/corrupt_state.txt", "content": "x"})
        self.assertIn("failed closed", blocked["error"])
        self.assertFalse((self.paths.lab / "corrupt_state.txt").exists())

    def test_persist_failure_blocks_write_before_data_is_written(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses directory permissions")
        state_dir = self.tools._budget_state_path().parent
        state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(state_dir, 0o500)

        def _restore_state_mode() -> None:
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass

        self.addCleanup(_restore_state_mode)

        out = self.tools.dispatch("fs_write", {
            "path": "/lab/persist_blocked.txt", "content": "x"})
        self.assertIn("failed closed", out["error"])
        self.assertIsNotNone(self.tools.persistence_failure)
        self.assertFalse((self.paths.lab / "persist_blocked.txt").exists(),
                         "the write must be refused before any data lands")


class MockArtifactScopeToolTests(ToolTestBase):
    def setUp(self):
        super().setUp()
        self.mock_session_id = self.store.create_session(
            mode="mock", trigger="mock", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.mock_tools = self.make_tools(session_id=self.mock_session_id)

    def test_mock_artifacts_are_hidden_by_default(self):
        mock_out = self.mock_tools.dispatch("fs_write", {
            "path": "/lab/artifacts/mock_result.txt", "content": "mock\n"})
        self.assertNotIn("error", mock_out)
        self.assertTrue(mock_out["artifact_auto_registered"])

        inventory = self.tools.dispatch("artifact_inventory", {})
        self.assertNotIn("error", inventory)
        registered = set(inventory["registered"])
        unregistered = {item["path"] for item in inventory["unregistered"]}
        self.assertNotIn("lab/artifacts/mock_result.txt", registered)
        self.assertNotIn("lab/artifacts/mock_result.txt", unregistered)
        self.assertFalse(inventory["include_mock"])

        included = self.tools.dispatch("artifact_inventory", {"include_mock": True})
        self.assertIn("/artifacts/mock_result.txt", included["registered"])
        self.assertTrue(included["include_mock"])

        listing = self.tools.dispatch("fs_list", {"path": "/lab/artifacts"})
        names = {entry["name"] for entry in listing["entries"]}
        self.assertNotIn("mock_result.txt", names)
        with_mock = self.tools.dispatch(
            "fs_list", {"path": "/lab/artifacts", "include_mock": True})
        self.assertIn("mock_result.txt",
                      {entry["name"] for entry in with_mock["entries"]})

    def test_real_session_cannot_register_mock_artifact(self):
        self.mock_tools.dispatch("fs_write", {
            "path": "/lab/out/mock_notes.txt", "content": "mock notes\n"})
        self.store.add_artifact(
            session_id=self.mock_session_id, name="mock_notes.txt",
            path="lab/out/mock_notes.txt", hash=None, size=10, kind="file")

        out = self.tools.dispatch("artifact_register", {
            "path": "/lab/out/mock_notes.txt"})
        self.assertIn("error", out)
        self.assertIn("mock", out["error"].lower())


class HeldoutModelInputToolTests(ToolTestBase):
    def test_world_observe_ignores_model_supplied_heldout(self):
        class RecordingWorld:
            name = "synthetic"
            description = ""
            trust = "harness"

            def __init__(self):
                self.heldout_seen = None

            def actions(self):
                return []

            def observe(self, action, params=None, *, heldout=False):
                self.heldout_seen = heldout
                return Observation(
                    world="synthetic", action=action, content="probe",
                    features={"y1": 1.0}, source="harness", trust="harness",
                    action_params=dict(params or {"x": 0.5}))

        world = RecordingWorld()
        tools = self.make_tools(registry=WorldRegistry({"synthetic": world}))
        out = tools.dispatch("world_observe", {
            "world": "synthetic", "action": "probe",
            "params": {"x": 0.5}, "heldout": True})
        self.assertNotIn("error", out)
        self.assertFalse(world.heldout_seen)
        row = self.store.get_observation(out["observation_id"])
        self.assertEqual(row["is_heldout"], 0)

    def test_theory_predictions_ignore_model_heldout(self):
        out = self.tools.dispatch("research_theory", {
            "statement": "heldout attempt",
            "predictions": [{
                "target": {"kind": "observation", "world": "synthetic",
                           "action": "probe", "params": {"x": 0.5},
                           "feature": "y1"},
                "expected": {"kind": "numeric", "value": 1.0},
                "is_heldout": True,
            }]})
        self.assertNotIn("error", out)
        row = self.store.one("SELECT * FROM predictions WHERE id=?",
                             (out["prediction_ids"][0],))
        self.assertEqual(row["is_heldout"], 0)

    def test_confirmatory_prediction_ignores_model_heldout(self):
        out = self.tools.dispatch("experiment_propose", {
            "title": "heldout confirmatory", "code": "print('x')\n",
            "mode": "confirmatory",
            "prediction": {
                "target": {"kind": "experiment", "metric": "mae"},
                "expected": {"kind": "numeric", "value": 0.1},
                "is_heldout": True,
            }})
        self.assertNotIn("error", out)
        row = self.store.one("SELECT * FROM predictions WHERE id=?",
                             (out["prediction_id"],))
        self.assertEqual(row["is_heldout"], 0)


class ComputeWorldToolTests(ToolTestBase):
    """``world_observe`` must treat compute like every other sandbox run."""

    def _tools(self, *, wall_s: float = 30) -> SessionTools:
        world = ComputeWorld(self.paths.lab, {"wall_s": wall_s})
        return self.make_tools(registry=WorldRegistry({"compute": world}))

    @staticmethod
    def _result(stdout: str = "") -> RunResult:
        return RunResult(exit_code=0, stdout=stdout, stderr="", wall_time=0.01,
                         timed_out=False, truncated=False, argv=["python"])

    def test_compute_lab_growth_is_charged(self):
        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            (Path(lab) / "generated.bin").write_bytes(b"x" * 4096)
            return self._result()

        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = self._tools().dispatch("world_observe", {
                "world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}})
        self.assertNotIn("error", out)
        self.assertEqual(out["written_bytes"], 4096)
        self.assertGreaterEqual(out["session_written_bytes"], 4096)

    def test_compute_over_budget_surfaces_and_records_no_observation(self):
        self.cfg.data["session"]["written_bytes_hard"] = 1000

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            (Path(lab) / "generated.bin").write_bytes(b"x" * 4096)
            return self._result()

        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = self._tools().dispatch("world_observe", {
                "world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}})
        self.assertIn("error", out)
        self.assertIn("write budget exceeded", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM observations"), [])

    def test_compute_symlinks_in_harness_dirs_are_repaired(self):
        host = Path(self.tmp.name) / "host_dir"
        host.mkdir()
        host_file = host / "secret.txt"
        host_file.write_text("HOST-SECRET")

        def fake(command, *, lab, cfg, timeout_s=None, **kwargs):
            lab = Path(lab)
            os.symlink(host_file, lab / "artifacts" / "leak.txt")
            for name in ("out", "in"):
                target = lab / name
                if target.is_dir() and not target.is_symlink():
                    os.rmdir(target)
                elif target.exists() or target.is_symlink():
                    os.unlink(target)
                os.symlink(host, target)
            return self._result()

        with patch("gochujang.worlds.sandbox_run", side_effect=fake):
            out = self._tools().dispatch("world_observe", {
                "world": "compute", "action": "run",
                "params": {"language": "python", "code": "print(1)"}})

        self.assertNotIn("error", out)
        self.assertIn("out", out["lab_dirs_repaired"])
        self.assertIn("in", out["lab_dirs_repaired"])
        self.assertFalse(os.path.islink(self.paths.lab_out))
        self.assertTrue(self.paths.lab_out.is_dir())
        self.assertFalse(os.path.islink(self.paths.lab_in))
        self.assertTrue(self.paths.lab_in.is_dir())
        self.assertFalse(os.path.lexists(self.paths.lab_artifacts / "leak.txt"))
        self.assertEqual(list(host.iterdir()), [host_file])
        self.assertEqual(host_file.read_text(), "HOST-SECRET")


class ExperimentCaptureToolTests(ToolTestBase):
    def _proposal(self) -> tuple[str, Path]:
        proposed = self.tools.dispatch("experiment_propose", {
            "title": "capture", "code": "print('x')\n"})
        self.assertNotIn("error", proposed)
        eid = proposed["experiment_id"]
        frozen = self.paths.root / self.store.get_experiment(eid)["frozen_dir"]
        return eid, frozen

    def test_experiment_output_is_captured_privately(self):
        eid, frozen = self._proposal()
        captured: dict = {}

        def fake(command, **kwargs):
            captured.update(kwargs)
            return _fake_run("EXPERIMENT-OUTPUT")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})

        self.assertNotIn("error", out)
        # No harness output path inside the model-writable frozen lab.
        self.assertNotIn("stdout_path", captured)
        self.assertIn("EXPERIMENT-OUTPUT", out["stdout_excerpt"])
        persisted = list((frozen / "runs").glob("*/stdout.txt"))
        self.assertEqual(len(persisted), 1)
        self.assertIn("EXPERIMENT-OUTPUT", persisted[0].read_text())

    def test_experiment_does_not_write_through_symlinked_run_dir(self):
        eid, frozen = self._proposal()
        host = Path(self.tmp.name) / "host_dir"
        host.mkdir()

        def fake(command, **kwargs):
            runs = frozen / "runs"
            os.rename(runs, frozen / "runs-real")
            os.symlink(host, runs)
            return _fake_run("SAFE-OUTPUT")

        with patch("gochujang.tools.sandbox_run", side_effect=fake):
            out = self.tools.dispatch("experiment_run", {"experiment_id": eid})

        self.assertNotIn("error", out)
        self.assertIn("SAFE-OUTPUT", out["stdout_excerpt"])
        self.assertEqual(list(host.iterdir()), [])
        self.assertTrue(os.path.islink(frozen / "runs"))


class EvidenceReferenceToolTests(ToolTestBase):
    def _foreign_observation(self) -> str:
        other = self.store.create_session(
            mode="open", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        return self.store.add_observation(
            session_id=other, world="synthetic", action="probe",
            action_json={"x": 0.1}, content="other session",
            features={"y1": 0.2}, source="harness", trust="harness")

    def _own_observation(self) -> str:
        return self.store.add_observation(
            session_id=self.session_id, world="synthetic", action="probe",
            action_json={"x": 0.2}, content="own session",
            features={"y1": 0.4}, source="harness", trust="harness")

    def test_research_note_rejects_dangling_and_foreign_ids(self):
        foreign = self._foreign_observation()
        for bad in ("OBS-dangling", foreign):
            with self.subTest(observation_id=bad):
                out = self.tools.dispatch("research_note", {
                    "text": "cites evidence", "observation_ids": [bad]})
                self.assertIn("error", out)
                self.assertIn("unknown", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM notes"), [])

    def test_research_note_accepts_same_session_observation(self):
        own = self._own_observation()
        out = self.tools.dispatch("research_note", {
            "text": "cites evidence", "observation_ids": [own]})
        self.assertNotIn("error", out)
        row = self.store.one("SELECT observation_ids FROM notes WHERE id=?",
                             (out["note_id"],))
        self.assertEqual(json.loads(row["observation_ids"]), [own])

    def test_research_question_rejects_dangling_and_foreign_origin_ids(self):
        foreign = self._foreign_observation()
        for bad in ("OBS-dangling", foreign):
            with self.subTest(observation_id=bad):
                out = self.tools.dispatch("research_question", {
                    "text": "where from?", "kind": "exploratory",
                    "origin_observation_ids": [bad]})
                self.assertIn("error", out)
                self.assertIn("unknown", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM questions"), [])

    def test_research_question_accepts_same_session_origin(self):
        own = self._own_observation()
        out = self.tools.dispatch("research_question", {
            "text": "where from?", "kind": "exploratory",
            "origin_observation_ids": [own]})
        self.assertNotIn("error", out)
        row = self.store.get_question(out["question_id"])
        self.assertEqual(json.loads(row["origin_json"])["observation_ids"], [own])


class FreeMemoryAndWonderToolTests(ToolTestBase):
    def setUp(self):
        super().setUp()
        self.free_session = self.store.create_session(
            mode="free", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        self.free_tools = self.make_tools(
            session_id=self.free_session, allowed_tools=FREE_TOOL_NAMES)

    def _another_free_tools(self) -> tuple[str, SessionTools]:
        sid = self.store.create_session(
            mode="free", trigger="test", config_json="{}",
            model_meta_json="{}", budget_json="{}")
        return sid, self.make_tools(session_id=sid, allowed_tools=FREE_TOOL_NAMES)

    def test_free_memory_crud_across_free_sessions(self):
        remembered = self.free_tools.dispatch(
            "remember", {"text": "orion nebula sketch"})
        self.assertNotIn("error", remembered)
        mid = remembered["memory_id"]
        self.assertEqual(remembered["note_id"], mid)
        self.assertTrue(remembered["created_at"])
        row = self.store.one("SELECT * FROM notes WHERE id=?", (mid,))
        self.assertEqual(row["session_id"], self.free_session)
        self.assertEqual(row["text"], "orion nebula sketch")
        self.assertEqual(self.store.search("orion")[0]["id"], mid)

        listed = self.free_tools.dispatch("list_memories", {})
        self.assertNotIn("error", listed)
        self.assertEqual(listed["count"], 1)
        item = listed["memories"][0]
        self.assertEqual(item["memory_id"], mid)
        self.assertEqual(item["text"], "orion nebula sketch")
        self.assertEqual(item["session_id"], self.free_session)
        self.assertTrue(item["created_at"])

        # A later free session sees and can manage earlier free memories.
        _other_sid, other_tools = self._another_free_tools()
        other_list = other_tools.dispatch("list_memories", {})
        self.assertEqual([m["memory_id"] for m in other_list["memories"]], [mid])

        edited = other_tools.dispatch("edit_memory", {
            "memory_id": mid, "text": "cassini division sketch"})
        self.assertNotIn("error", edited)
        self.assertTrue(edited["updated"])
        self.assertEqual(
            self.store.one("SELECT text FROM notes WHERE id=?", (mid,))["text"],
            "cassini division sketch")
        self.assertEqual(self.store.search("orion"), [])
        self.assertEqual(self.store.search("cassini")[0]["id"], mid)

        forgotten = other_tools.dispatch("forget_memory", {"memory_id": mid})
        self.assertNotIn("error", forgotten)
        self.assertTrue(forgotten["forgotten"])
        self.assertIsNone(self.store.one("SELECT id FROM notes WHERE id=?", (mid,)))
        self.assertEqual(
            self.store.one("SELECT n_id FROM notes_fts WHERE n_id=?", (mid,)), None)
        self.assertEqual(self.store.search("cassini"), [])
        self.assertEqual(other_tools.dispatch("list_memories", {})["count"], 0)

    def test_free_memory_tools_are_isolated_from_open_notes(self):
        open_note = self.tools.dispatch(
            "research_note", {"text": "open research alpha"})
        self.assertNotIn("error", open_note)
        open_id = open_note["note_id"]
        unscoped = self.store.add_note(session_id=None, text="unscoped beta")
        free_id = self.free_tools.dispatch(
            "remember", {"text": "free gamma"})["memory_id"]

        listed = self.free_tools.dispatch("list_memories", {})
        self.assertEqual([m["memory_id"] for m in listed["memories"]], [free_id])

        for bad in (open_id, unscoped, "N-missing"):
            with self.subTest(memory_id=bad):
                edit = self.free_tools.dispatch(
                    "edit_memory", {"memory_id": bad, "text": "changed"})
                self.assertIn("error", edit)
                forget = self.free_tools.dispatch(
                    "forget_memory", {"memory_id": bad})
                self.assertIn("error", forget)
        self.assertEqual(
            self.store.one("SELECT text FROM notes WHERE id=?", (open_id,))["text"],
            "open research alpha")
        self.assertEqual(
            self.store.one("SELECT text FROM notes WHERE id=?", (unscoped,))["text"],
            "unscoped beta")
        self.assertIsNotNone(self.store.one("SELECT id FROM notes WHERE id=?", (open_id,)))

    def test_free_only_tools_are_not_exposed_or_dispatchable_in_open_mode(self):
        self.assertTrue(FREE_ONLY_TOOL_NAMES <= set(FREE_TOOL_NAMES))
        for name in ("fs_read", "web_search", "web_fetch", "discover", "finish",
                     "remember", "list_memories", "edit_memory",
                     "forget_memory", "wonder"):
            self.assertIn(name, FREE_TOOL_NAMES)
        open_names = {schema["function"]["name"] for schema in tool_schemas()}
        free_names = {schema["function"]["name"]
                      for schema in tool_schemas(FREE_TOOL_NAMES)}
        self.assertEqual(free_names, set(FREE_TOOL_NAMES))
        for name in FREE_ONLY_TOOL_NAMES:
            self.assertNotIn(name, open_names)
        args = {
            "remember": {"text": "x"}, "wonder": {"text": "x"},
            "edit_memory": {"memory_id": "N-x", "text": "x"},
            "forget_memory": {"memory_id": "N-x"},
            "list_memories": {},
        }
        for name in FREE_ONLY_TOOL_NAMES:
            out = self.tools.dispatch(name, args[name])
            self.assertIn("error", out)
            self.assertIn("only available in free mode", out["error"])
        self.assertEqual(self.store.all("SELECT id FROM notes"), [])
        self.assertEqual(self.store.all("SELECT id FROM questions"), [])

    def test_wonder_creates_open_exploratory_question(self):
        out = self.free_tools.dispatch(
            "wonder", {"text": "why do primes prefer some residues?"})
        self.assertNotIn("error", out)
        qid = out["question_id"]
        self.assertEqual(out["kind"], "exploratory")
        self.assertEqual(out["status"], "open")
        row = self.store.get_question(qid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["kind"], "exploratory")
        self.assertEqual(row["session_id"], self.free_session)
        self.assertIsNone(row["measurable_outcome"])
        self.assertIsNone(row["falsification"])
        self.assertIsNone(row["required_evidence"])
        self.assertEqual(self.store.search("residues")[0]["id"], qid)

        empty = self.free_tools.dispatch("wonder", {"text": "  "})
        self.assertIn("error", empty)

        from gochujang.status import build_status
        status = build_status(self.paths, self.store, state="finished")
        self.assertIn(qid, [q["id"] for q in status["open_questions"]])
        self.assertGreaterEqual(status["counts"]["questions"], 1)


class RealDiscoveryWorldToolTests(ToolTestBase):
    def test_real_discovery_world_persists_structured_source(self):
        extract = "Mudskippers are amphibious fish that move on land. " * 5
        payload = {"query": {"pages": [{
            "pageid": 42,
            "title": "Mudskipper",
            "extract": extract,
            "fullurl": "https://en.wikipedia.org/wiki/Mudskipper",
            "categories": [{"title": "Category:Amphibious fish"}],
        }]}}
        api_final = "https://en.wikipedia.org/w/api.php?generator=random"
        meta = {
            "requested_url": api_final,
            "api_final_url": api_final,
            "retrieved_at": "2026-01-02T03:04:05+00:00",
            "http_status": 200,
            "content_type": "application/json",
            "raw_sha256": "c" * 64,
        }
        world = DiscoveryWorld({"enabled": True, "sources": ["wikipedia"],
                                "attempts": 1, "max_text_bytes": 5000})
        with patch.object(world, "_fetch_json", return_value=(payload, meta)):
            tools = self.make_tools(registry=WorldRegistry({"discover": world}))
            out = tools.dispatch("discover", {"source": "wikipedia"})

        self.assertNotIn("error", out)
        sources = self.store.list_observation_sources(out["observation_id"])
        self.assertEqual(len(sources), 1, sources)
        source = sources[0]
        self.assertEqual(source["rank"], 1)
        self.assertEqual(source["url"], "https://en.wikipedia.org/wiki/Mudskipper")
        self.assertEqual(source["title"], "Mudskipper")
        self.assertEqual(source["engine"], "Wikipedia")
        self.assertEqual(source["retrieved_at"], meta["retrieved_at"])
        row = self.store.get_observation(out["observation_id"])
        self.assertEqual(row["final_url"], api_final)
        self.assertNotEqual(row["final_url"], source["url"])


if __name__ == "__main__":
    unittest.main()
