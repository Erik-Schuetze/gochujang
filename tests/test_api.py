from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochujang import util
from gochujang.api.config import ConfigError, init_token, load_settings
from gochujang.artifact_store import ArtifactStore
from gochujang.api.server import create_server
from gochujang.api.store import ReadStore
from gochujang.db import Store

TOKEN = "test-token-0123456789abcdef0123456789"


def _request(base: str, path: str, *, token: str | None = TOKEN,
             method: str = "GET", headers: dict[str, str] | None = None
             ) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(base + path, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, dict(exc.headers), exc.read()
        finally:
            exc.close()


def _json(base: str, path: str, **kwargs) -> tuple[int, dict[str, str], object]:
    status, headers, body = _request(base, path, **kwargs)
    return status, headers, json.loads(body) if body else None


class ApiFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths = make_paths(cls.tmp.name)
        cls.store = Store(cls.paths)
        cls.store.migrate()

        store = cls.store
        cls.mock_session = store.create_session(
            mode="open", trigger="mock", config_json=util.dumps({"mode": "open"}),
            model_meta_json=util.dumps({"kind": "mock", "model": "scripted"}),
            budget_json="{}")
        store.update_session(cls.mock_session, started_at="2026-12-03T10:00:00+00:00",
                             ended_at="2026-12-03T10:01:00+00:00", status="finished")
        cls.cal_session = store.create_session(
            mode="synthetic", trigger="cli", config_json=util.dumps({"mode": "synthetic"}),
            model_meta_json=util.dumps({"kind": "llama", "model": "test"}),
            budget_json="{}")
        store.update_session(cls.cal_session, started_at="2026-12-03T11:00:00+00:00",
                             ended_at="2026-12-03T11:01:00+00:00", status="finished")
        cls.real_session = store.create_session(
            mode="open", trigger="cli", config_json=util.dumps({"mode": "open"}),
            model_meta_json=util.dumps({"kind": "llama", "model": "test"}),
            budget_json=util.dumps({"model_calls_hard": 10}),
            prompt_sha256="p" * 64, config_sha256="c" * 64,
            git_commit="abc1234def",
            server_json={"host": "127.0.0.1", "port": 8083,
                         "api_token": "server-secret",
                         "binary": str(cls.paths.root / "private" / "server")},
            overrides_json={"temperature": 0.2,
                            "access_token": "override-secret",
                            "model_path": str(cls.paths.root / "private" / "m.gguf")})
        store.update_session(cls.real_session, started_at="2026-12-03T12:00:00+00:00",
                             ended_at="2026-12-03T12:05:00+00:00", status="finished")

        cls.obs_syn = store.add_observation(
            session_id=cls.real_session, world="synthetic", action="probe",
            action_json={"x": 0.0, "y": 0.0},
            content="probe(0,0) -> y1=0.1", features={"y1": 0.1, "y2": -0.2},
            noise_estimate=0.08, trust="harness", source="synthetic:seed=1")
        cls.obs_local = store.add_observation(
            session_id=cls.real_session, world="local", action="cpu_freq",
            action_json={}, content="cpu frequencies", features={"cores": 4},
            trust="local", source="local:cpu_freq",
            requested_url="https://www.example.com/paper",
            final_url="https://example.com/paper.pdf",
            retrieved_at="2026-12-03T12:02:00+00:00", http_status=200,
            content_type="application/pdf", raw_sha256="a" * 64,
            provenance={"engine": "searxng", "cache_hit": True, "pdf": True})
        cls.sources = store.add_observation_sources(cls.obs_local, [
            {"rank": 1, "url": "https://example.com/paper.pdf",
             "title": "A paper", "snippet": "abstract", "engine": "searxng",
             "retrieved_at": "2026-12-03T12:02:00+00:00"},
            {"rank": 2, "url": "https://docs.example.org/notes",
             "title": "Notes", "snippet": "notes", "engine": "searxng"},
        ])
        store.add_observation_source(
            observation_id=cls.obs_syn, rank=1,
            url="https://synthetic.example/seed", title="Synthetic seed",
            engine="synthetic")

        cls.question = store.add_question(
            session_id=cls.real_session,
            text="Is the synthetic output linear in x and y?",
            kind="formal", scope="synthetic", measurable_outcome="residual std",
            falsification="residual std above 0.2", required_evidence="dense grid",
            origin={"observation_ids": [cls.obs_syn]})
        cls.child_q = store.add_question(
            session_id=cls.real_session,
            text="Does the effect persist at the corners?",
            kind="exploratory", parent_id=cls.question)
        store.park_question(cls.child_q, note="waiting for corner data")
        cls.conclusion = store.conclude_question(
            cls.child_q, note="corners follow the linear model",
            observation_ids=[cls.obs_local])

        cls.theory = store.add_theory(
            session_id=cls.real_session, statement="Output is approximately linear.",
            question_id=cls.question, mechanism="hidden affine map", confidence=0.6,
            parameters={"a": 1.0})
        cls.theory2 = store.add_theory(
            session_id=cls.real_session, statement="Output is linear with noise.",
            question_id=cls.question, version=2, supersedes=cls.theory, confidence=0.7)

        cls.prediction = store.add_prediction(
            session_id=cls.real_session, theory_id=cls.theory,
            question_id=cls.question,
            target={"kind": "observation", "world": "local", "action": "cpu_freq",
                    "params": {}, "feature": "cores"},
            expected={"kind": "numeric", "value": 0.0}, probability=0.5,
            tolerance=0.1)
        # Evidence must postdate the prediction, so record it afterwards.
        cls.obs_resolve = store.add_observation(
            session_id=cls.real_session, world="local", action="cpu_freq",
            action_json={}, content="cpu frequencies again",
            features={"cores": 4}, trust="local")
        cls.resolve_result = store.match_prediction(
            cls.prediction, observation_id=cls.obs_resolve,
            note="matched recorded measurement")
        cls.revision = store.add_revision(
            session_id=cls.real_session, theory_id=cls.theory, from_version=1,
            to_version=2, reason="the prediction failed",
            prediction_error_ids=[cls.prediction])
        cls.action = store.add_action(
            session_id=cls.real_session, question_id=cls.question,
            action={"tool": "research_note"}, cost=1.0, chosen=True,
            rationale="record the result")

        cls.experiment = store.add_experiment(
            session_id=cls.real_session, title="Linearity check",
            entrypoint="run.py", frozen_dir="state/experiments/EXP-test",
            code_hash="codehash", mode="confirmatory", question_id=cls.question,
            theory_id=cls.theory, prediction_id=cls.prediction,
            experiment_id="EXP-test", protocol="fit linear vs quadratic",
            criteria=[{"name": "has_metric", "metric": "mae", "op": "<=", "value": 0.2}])
        run = store.begin_run(
            experiment_id=cls.experiment, intent_key="intent", seed=7, env_hash="env",
            stdout_path="state/experiments/EXP-test/runs/R1/stdout.txt",
            stderr_path="state/experiments/EXP-test/runs/R1/stderr.txt")
        store.finish_run(run, exit_code=0, metrics={"mae": 0.01},
                         artifacts=[{"artifact_id": "ART-test", "path": "lab/artifacts/x"}],
                         wall_time=1.25, stdout_sha="stdoutsha")
        store.update_experiment(
            cls.experiment, status="completed",
            result_json=util.dumps({"metrics": {"mae": 0.01},
                                    "criteria": [{"name": "has_metric", "ok": True}],
                                    "exit_code": 0, "timed_out": False}),
            conclusion="linear model holds")

        artifact_store = ArtifactStore(cls.paths.artifact_store)
        artifact_path = cls.paths.lab_artifacts / "EXP-test" / "result.json"
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text('{"mae": 0.01}\n')
        stored = artifact_store.put(artifact_path)
        cls.artifact = store.add_artifact(
            session_id=cls.real_session, name="result.json",
            path=str(artifact_path.relative_to(cls.paths.root)),
            hash=stored.sha256, size=stored.size,
            kind="experiment_output", manifest={"experiment_id": cls.experiment},
            content_type="application/json", step_id=1,
            source="experiment:EXP-test")
        html_path = cls.paths.lab_artifacts / "EXP-test" / "page.html"
        html_path.write_text("<script>alert(1)</script>")
        html_stored = artifact_store.put(html_path)
        cls.html_artifact = store.add_artifact(
            session_id=cls.real_session, name="page.html",
            path=str(html_path.relative_to(cls.paths.root)),
            hash=html_stored.sha256, size=html_stored.size, kind="plot")
        # A valid hash whose protected blob is absent: 404, never a fallback
        # to a mutable working file.
        cls.missing_artifact = store.add_artifact(
            session_id=cls.real_session, name="missing.json",
            path="lab/artifacts/EXP-test/missing.json", hash="0" * 64, size=1)
        # Paths that must never be served.
        outside = cls.paths.lab_out / "secret.txt"
        outside.write_text("not an artifact")
        cls.outside_artifact = store.add_artifact(
            session_id=cls.real_session, name="secret.txt",
            path=str(outside.relative_to(cls.paths.root)), hash=None, size=None)
        cls.traversal_artifact = store.add_artifact(
            session_id=cls.real_session, name="passwd",
            path="../../etc/passwd", hash=None, size=None)
        link = cls.paths.lab_artifacts / "evil-link"
        try:
            link.symlink_to("/etc/passwd")
        except OSError:
            link = None
        cls.symlink_artifact = store.add_artifact(
            session_id=cls.real_session, name="evil-link",
            path="lab/artifacts/evil-link", hash=None, size=None) if link else None

        cls.episode = store.add_episode(
            session_id=cls.real_session, title="Experiment episode",
            summary="Ran a frozen linearity check.",
            outcome="confirmed-linear", tags=["test", "linearity"],
            artifacts=[cls.artifact], causal_summary="next: dense grid")
        store.add_note(session_id=cls.real_session, text="linearity note from the run",
                       observation_ids=[cls.obs_syn])
        store.log_retrieval(cls.real_session, "linearity", [cls.obs_syn])
        store.next_step(cls.real_session, "model", "chat", "completed",
                        {"usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                   "total_tokens": 120}, "latency": 2.0,
                         "content": "model text", "reasoning_excerpt": "thinking"})
        store.next_step(cls.real_session, "action", "world_observe", "completed",
                        {"args": "{}", "result": "{}"})

        status = {
            "generated_at": util.now_iso(),
            "state": "finished",
            "session": {"id": cls.real_session, "status": "finished"},
            "model": {
                "owned": True,
                "pid": 1234,
                "port": 8083,
                "provenance": {
                    "binary": str(cls.paths.root / "private" / "llama-server"),
                    "model": {"path": str(cls.paths.root / "private" / "model.gguf")},
                },
            },
            "counts": {"sessions": 3},
            "token": "should-not-leak",
        }
        util.atomic_write(cls.paths.status_json,
                          json.dumps(status, indent=2), mode=0o600)
        (cls.paths.lab_skills / "example.md").write_text("# a skill\n")
        openapi = REPO / "docs" / "openapi.json"
        if openapi.exists():
            shutil.copy(openapi, cls.paths.docs / "openapi.json")
        store.close()

        cls.settings = load_settings(cls.paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
        cls.server = create_server(cls.settings)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}/v1"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)
        cls.tmp.cleanup()

    # ------------------------------------------------------------------ health
    def test_health_and_capabilities(self) -> None:
        status, _headers, body = _json(self.base, "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "health")
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["database"]["available"])
        self.assertTrue(body["api"]["auth_required"])
        self.assertNotIn(str(self.paths.root), json.dumps(body))
        self.assertNotIn("should-not-leak", json.dumps(body))
        self.assertEqual(body["gochujang"]["state"], "finished")

        status, _headers, caps = _json(self.base, "/capabilities")
        self.assertEqual(status, 200)
        self.assertTrue(caps["read_only"])
        self.assertTrue(caps["capabilities"]["research_graph"]["derived"])
        self.assertFalse(caps["capabilities"]["self_model"]["available"])
        self.assertFalse(caps["capabilities"]["controls"]["available"])

    def test_status_sanitized(self) -> None:
        status, _headers, body = _json(self.base, "/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        serialized = json.dumps(body)
        self.assertNotIn(str(self.paths.root), serialized)
        self.assertNotIn("should-not-leak", serialized)
        self.assertEqual(body["status"]["model"]["provenance"]["binary"], "llama-server")
        self.assertEqual(body["status"]["model"]["provenance"]["model"]["path"],
                         "model.gguf")

    def test_status_derived_fallback(self) -> None:
        backup = self.paths.status_json.read_bytes()
        try:
            self.paths.status_json.unlink()
            (self.paths.lab_out / "status.json").unlink(missing_ok=True)
            status, _headers, body = _json(self.base, "/status")
            self.assertEqual(status, 200)
            self.assertFalse(body["available"])
            self.assertIn("derived", body)
            self.assertEqual(body["derived"]["session"]["id"], self.real_session)
        finally:
            self.paths.status_json.write_bytes(backup)

    def test_status_ignores_legacy_lab_out_export(self) -> None:
        legacy = self.paths.lab_out / "status.json"
        legacy.write_text(json.dumps({"generated_at": util.now_iso(),
                                      "state": "model-forged"}))
        try:
            status, _headers, body = _json(self.base, "/status")
            self.assertEqual(status, 200)
            self.assertTrue(body["available"])
            self.assertEqual(body["source"], "state/status.json")
            self.assertEqual(body["status"]["state"], "finished")
        finally:
            legacy.unlink(missing_ok=True)

    # -------------------------------------------------------------------- auth
    def test_authentication(self) -> None:
        status, headers, _body = _request(self.base, "/sessions", token=None)
        self.assertEqual(status, 401)
        self.assertIn("WWW-Authenticate", headers)
        status, _headers, _body = _request(self.base, "/sessions", token="wrong")
        self.assertEqual(status, 401)
        status, _headers, _body = _request(self.base, "/sessions",
                                           headers={"X-API-Key": TOKEN}, token=None)
        self.assertEqual(status, 200)
        status, _headers, _body = _request(self.base, "/sessions", token=TOKEN)
        self.assertEqual(status, 200)

    # ---------------------------------------------------------------- sessions
    def test_sessions_pagination_and_provenance(self) -> None:
        status, _headers, body = _json(self.base, "/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 3)
        values = {item["id"]: item["provenance"] for item in body["items"]}
        self.assertEqual(values[self.real_session], "real")
        self.assertEqual(values[self.mock_session], "mock")
        self.assertEqual(values[self.cal_session], "calibration")
        self.assertEqual(body["items"][0]["id"], self.real_session)

        status, _headers, body = _json(self.base, "/sessions?limit=1&offset=1")
        self.assertEqual(body["pagination"]["returned"], 1)
        self.assertTrue(body["pagination"]["has_more"])

        for provenance, expected in (("mock", self.mock_session),
                                     ("calibration", self.cal_session),
                                     ("real", self.real_session)):
            status, _headers, body = _json(self.base,
                                           f"/sessions?provenance={provenance}")
            self.assertEqual(status, 200)
            self.assertEqual(body["pagination"]["total"], 1)
            self.assertEqual(body["items"][0]["id"], expected)

    def test_session_detail(self) -> None:
        status, _headers, body = _json(self.base, f"/sessions/{self.real_session}")
        self.assertEqual(status, 200)
        self.assertEqual(body["provenance"], "real")
        self.assertEqual(body["duration_seconds"], 300.0)
        status, _headers, _body = _request(self.base, "/sessions/missing")
        self.assertEqual(status, 404)

    # -------------------------------------------------------------- resources
    def test_filters_and_errors(self) -> None:
        status, _headers, body = _json(self.base, "/observations?world=synthetic")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 0)

        status, _headers, body = _json(
            self.base, "/observations?world=synthetic&include_synthetic=true")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 1)
        item = body["items"][0]
        self.assertEqual(item["trust"], "harness")
        self.assertIs(item["is_heldout"], False)
        self.assertEqual(item["action"], "probe")
        self.assertEqual(item["params"], {"x": 0.0, "y": 0.0})
        self.assertEqual(item["features"]["y1"], 0.1)
        self.assertEqual(item["sources"][0]["engine"], "synthetic")

        status, _headers, body = _json(self.base, "/observations?is_heldout=false")
        self.assertEqual(body["pagination"]["total"], 2)
        status, _headers, body = _json(
            self.base, "/observations?is_heldout=false&include_synthetic=true")
        self.assertEqual(body["pagination"]["total"], 3)

        status, _headers, body = _json(
            self.base, "/observations?domain=example.com")
        self.assertEqual(body["pagination"]["total"], 1)
        self.assertEqual(body["items"][0]["id"], self.obs_local)
        status, _headers, body = _json(
            self.base, "/observations?final_url=https://example.com/paper.pdf")
        self.assertEqual(body["pagination"]["total"], 1)
        status, _headers, body = _json(
            self.base,
            "/observations?requested_url=https://www.example.com/paper")
        self.assertEqual(body["pagination"]["total"], 1)
        status, _headers, body = _json(self.base, "/observations?source=local:cpu_freq")
        self.assertEqual(body["pagination"]["total"], 1)

        status, _headers, body = _json(self.base, "/observations?include_mock=true")
        self.assertEqual(status, 200)
        status, _headers, body = _json(self.base, "/predictions?resolved=true")
        self.assertEqual(body["pagination"]["total"], 1)
        status, _headers, body = _json(self.base, "/questions?q=linear")
        self.assertEqual(body["pagination"]["total"], 1)
        status, _headers, body = _json(self.base, "/episodes?tag=linearity")
        self.assertEqual(body["pagination"]["total"], 1)

        self.assertEqual(_request(self.base, "/sessions?bogus=1")[0], 400)
        self.assertEqual(_request(self.base, "/sessions?since=not-a-date")[0], 400)
        self.assertEqual(_request(self.base, "/sessions?limit=0")[0], 400)
        self.assertEqual(_request(self.base,
                                  "/sessions?limit=1&limit=2")[0], 400)
        self.assertEqual(_request(self.base, "/nope")[0], 404)
        status, _headers, _body = _request(self.base, "/sessions", method="POST")
        self.assertEqual(status, 405)
        status, headers, body = _request(self.base, "/sessions", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(headers["Content-Length"]), 0)

    def test_observation_provenance_and_sources(self) -> None:
        status, _headers, body = _json(
            self.base, f"/observations/{self.obs_local}")
        self.assertEqual(status, 200)
        self.assertEqual(body["requested_url"], "https://www.example.com/paper")
        self.assertEqual(body["final_url"], "https://example.com/paper.pdf")
        self.assertEqual(body["http_status"], 200)
        self.assertEqual(body["content_type"], "application/pdf")
        self.assertEqual(body["raw_sha256"], "a" * 64)
        self.assertEqual(body["provenance"]["engine"], "searxng")
        self.assertTrue(body["provenance"]["cache_hit"])
        self.assertEqual(body["source"], "local:cpu_freq")
        self.assertEqual(body["trust"], "local")
        self.assertTrue(body["content_hash"])
        self.assertEqual([source["rank"] for source in body["sources"]], [1, 2])
        self.assertEqual(body["sources"][0]["url"],
                         "https://example.com/paper.pdf")
        self.assertEqual(body["sources"][0]["engine"], "searxng")

        status, _headers, body = _json(
            self.base, "/observations?include_synthetic=true&limit=50")
        self.assertEqual(status, 200)
        by_id = {item["id"]: item for item in body["items"]}
        self.assertEqual(by_id[self.obs_local]["sources"][0]["title"],
                         "A paper")
        self.assertEqual(by_id[self.obs_syn]["sources"][0]["engine"],
                         "synthetic")

    def test_sources_aggregation(self) -> None:
        status, _headers, body = _json(self.base, "/sources")
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "sources")
        self.assertTrue(body["read_only"])
        self.assertEqual(body["observation_count"], 2)
        self.assertEqual(body["domains"][0]["domain"], "example.com")
        self.assertNotIn("synthetic.example",
                         {item["domain"] for item in body["domains"]})
        self.assertIn("local:cpu_freq",
                      {item["source"] for item in body["sources"]})
        self.assertEqual(body["engines"][0]["engine"], "searxng")
        self.assertEqual(body["cache_hits"], 1)
        self.assertEqual(body["pdf_documents"], 1)
        self.assertEqual(body["filters"], {"include_mock": False,
                                           "include_synthetic": False})

        status, _headers, body = _json(
            self.base, "/sources?include_synthetic=true&limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(body["observation_count"], 3)
        self.assertIn("synthetic:seed=1",
                      {item["source"] for item in body["sources"]})
        self.assertEqual(body["filters"]["include_synthetic"], True)

        status, _headers, body = _json(self.base, "/sources?raw=true")
        self.assertEqual(status, 200)
        self.assertEqual(body["filters"], {"include_mock": True,
                                           "include_synthetic": True})
        self.assertEqual(_request(self.base, "/sources?bogus=1")[0], 400)

    def test_question_lifecycle_and_thread(self) -> None:
        status, _headers, body = _json(
            self.base, f"/questions/{self.child_q}")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "concluded")
        self.assertEqual(len(body["status_history"]), 2)
        self.assertEqual(body["status_history"][0]["event"], "park")
        self.assertEqual(body["status_history"][1]["event"], "conclude")
        self.assertEqual(body["lifecycle_events"], body["status_history"])
        self.assertEqual(len(body["conclusions"]), 1)
        conclusion = body["latest_conclusion"]
        self.assertEqual(conclusion["to_status"], "concluded")
        self.assertEqual(conclusion["note"], "corners follow the linear model")
        self.assertEqual(conclusion["evidence"]["observation_ids"],
                         [self.obs_local])

        status, _headers, body = _json(
            self.base, f"/questions/{self.child_q}/thread")
        self.assertEqual(status, 200)
        self.assertEqual(body["counts"]["events"], 2)
        self.assertEqual(body["counts"]["conclusions"], 1)
        self.assertEqual(body["latest_conclusion"]["id"], conclusion["id"])

        status, _headers, body = _json(self.base, "/threads")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 1)

    def test_prediction_resolution_and_artifact_metadata(self) -> None:
        status, _headers, body = _json(
            self.base, f"/predictions/{self.prediction}")
        self.assertEqual(status, 200)
        self.assertTrue(body["resolved"])
        self.assertEqual(body["target_key"],
                         util.dumps({"world": "local", "action": "cpu_freq",
                                     "params": {}}))
        self.assertEqual(body["context"]["world"], "local")
        self.assertEqual(body["resolved_by_kind"], "observation")
        self.assertEqual(body["resolved_by_id"], self.obs_resolve)
        self.assertEqual(body["resolved_session_id"], self.real_session)
        self.assertEqual(body["resolution_note"],
                         "matched recorded measurement")
        self.assertEqual(body["experiment_ids"], [self.experiment])
        self.assertTrue(body["preregistered"])
        self.assertEqual(body["experiments"][0]["id"], self.experiment)

        status, _headers, body = _json(self.base, "/artifacts")
        item = next(i for i in body["items"] if i["id"] == self.artifact)
        self.assertEqual(item["content_type"], "application/json")
        self.assertEqual(item["step_id"], 1)
        self.assertEqual(item["source"], "experiment:EXP-test")

    def test_session_provenance_sanitized(self) -> None:
        status, _headers, body = _json(
            self.base, f"/sessions/{self.real_session}")
        self.assertEqual(status, 200)
        self.assertEqual(body["prompt_sha256"], "p" * 64)
        self.assertEqual(body["config_sha256"], "c" * 64)
        self.assertEqual(body["git_commit"], "abc1234def")
        self.assertEqual(body["server"]["port"], 8083)
        self.assertEqual(body["server"]["binary"], "server")
        self.assertEqual(body["overrides"]["temperature"], 0.2)
        self.assertEqual(body["overrides"]["model_path"], "m.gguf")
        serialized = json.dumps(body)
        self.assertNotIn("server-secret", serialized)
        self.assertNotIn("override-secret", serialized)
        self.assertNotIn(str(self.paths.root), serialized)

    def test_current_and_metrics_research_scope(self) -> None:
        status, _headers, body = _json(self.base, "/current")
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "current")
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertEqual(body["counts"]["observations"], 2)
        self.assertEqual(body["counts"]["observation_sources"], 2)
        self.assertEqual(body["raw_counts"]["observations"], 3)
        self.assertEqual(body["raw_counts"]["sessions"], 3)
        self.assertEqual(body["raw_counts"]["question_events"], 2)
        self.assertEqual(body["freshness"]["kind"], "live_export")
        self.assertTrue(body["agent_activity"]["determinable"])
        self.assertTrue(body["agent_activity"]["session_current"])

        status, _headers, body = _json(
            self.base, "/current?include_synthetic=true")
        self.assertEqual(body["counts"]["observations"], 3)
        self.assertEqual(body["scope"]["include_synthetic"], True)

        status, _headers, body = _json(self.base, "/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(body["database"]["counts_scope"],
                         {"include_mock": False, "include_synthetic": False,
                          "raw": False})
        self.assertEqual(body["database"]["counts"]["observations"], 2)
        self.assertEqual(body["database"]["raw_counts"]["observations"], 3)
        self.assertEqual(body["database"]["counts"]["observation_sources"], 2)
        self.assertIn("question_events", body["database"]["raw_counts"])
        self.assertNotIn(str(self.paths.root), json.dumps(body))

    def test_threads_and_details(self) -> None:
        status, _headers, body = _json(
            self.base, f"/questions/{self.question}/thread")
        self.assertEqual(status, 200)
        self.assertEqual(body["question"]["id"], self.question)
        self.assertEqual(body["counts"]["children"], 1)
        self.assertEqual(body["counts"]["theories"], 2)
        self.assertEqual(body["counts"]["predictions"], 1)
        self.assertEqual(body["counts"]["experiments"], 1)
        self.assertEqual(body["counts"]["revisions"], 1)
        self.assertEqual(body["counts"]["origin_observations"], 1)

        status, _headers, body = _json(self.base, "/threads")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 1)
        self.assertEqual(body["items"][0]["question"]["id"], self.question)
        self.assertEqual(body["items"][0]["counts"]["children"], 1)

        status, _headers, body = _json(self.base, f"/steps/1")
        self.assertEqual(status, 200)
        self.assertTrue(body["detail_is_model_text"])
        self.assertEqual(body["detail"]["usage"]["completion_tokens"], 20)

    def test_predictions_surprises_revisions(self) -> None:
        status, _headers, body = _json(self.base,
                                       f"/predictions/{self.prediction}")
        self.assertEqual(status, 200)
        self.assertTrue(body["resolved"])
        self.assertEqual(body["expected"], {"kind": "numeric", "value": 0.0})
        self.assertEqual(body["error_kind"], "mae")

        status, _headers, body = _json(self.base, "/surprises")
        self.assertEqual(body["pagination"]["total"], 1)
        self.assertEqual(body["items"][0]["prediction_id"], self.prediction)

        status, _headers, body = _json(self.base, "/revisions")
        self.assertEqual(body["pagination"]["total"], 1)
        self.assertEqual(body["items"][0]["prediction_error_ids"], [self.prediction])

    def test_experiments_and_runs(self) -> None:
        status, _headers, body = _json(self.base,
                                       f"/experiments/{self.experiment}")
        self.assertEqual(status, 200)
        self.assertEqual(body["mode"], "confirmatory")
        self.assertTrue(body["result"]["criteria"][0]["ok"])

        status, _headers, body = _json(self.base,
                                       f"/experiment-runs?experiment_id={self.experiment}")
        self.assertEqual(body["pagination"]["total"], 1)
        run = body["items"][0]
        self.assertEqual(run["metrics"]["mae"], 0.01)
        self.assertEqual(run["artifacts"][0]["artifact_id"], "ART-test")
        self.assertGreaterEqual(run["duration_seconds"], 0.0)

    def test_graph(self) -> None:
        status, _headers, body = _json(self.base, "/graph")
        self.assertEqual(status, 200)
        types = {node["type"] for node in body["nodes"]}
        for expected in ("session", "question", "theory", "prediction", "revision",
                         "experiment", "experiment_run", "surprise", "episode",
                         "artifact", "note", "action"):
            self.assertIn(expected, types)
        # Local-world observations are research data; synthetic-world
        # observations are excluded by default, so the question's citation
        # edge to the synthetic row is omitted while the local row remains.
        self.assertIn("observation", types)
        node_ids = {n["id"] for n in body["nodes"]}
        self.assertIn(self.obs_local, node_ids)
        self.assertNotIn(self.obs_syn, node_ids)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        session_nodes = [n for n in body["nodes"] if n["type"] == "session"]
        self.assertTrue(session_nodes)
        self.assertEqual(session_nodes[0]["provenance"], "real")
        question_node = next(n for n in body["nodes"] if n["id"] == self.question)
        self.assertEqual(question_node["provenance"], "real")
        edge_types = {edge["type"] for edge in body["edges"]}
        self.assertIn("session_contains", edge_types)
        self.assertNotIn("question_cites_observation", edge_types)
        self.assertNotIn("note_cites_observation", edge_types)
        self.assertIn("experiment_has_run", edge_types)
        self.assertIn("experiment_has_artifact", edge_types)
        self.assertIn("episode_references_artifact", edge_types)
        run_nodes = [n for n in body["nodes"] if n["type"] == "experiment_run"]
        self.assertTrue(run_nodes)
        self.assertIn("/v1/experiment-runs/", run_nodes[0]["href"])

        status, _headers, scoped = _json(
            self.base, "/graph?include_synthetic=true")
        self.assertEqual(status, 200)
        self.assertIn(self.obs_syn, {n["id"] for n in scoped["nodes"]})
        scoped_edges = {e["type"] for e in scoped["edges"]}
        self.assertIn("question_cites_observation", scoped_edges)
        self.assertIn("note_cites_observation", scoped_edges)

        status, _headers, filtered = _json(
            self.base, f"/graph?session_id={self.mock_session}")
        self.assertEqual(status, 200)
        self.assertEqual({n["id"] for n in filtered["nodes"]}, {self.mock_session})
        self.assertEqual(filtered["nodes"][0]["provenance"], "mock")

    # --------------------------------------------------------------- artifacts
    def test_artifact_metadata_and_content(self) -> None:
        status, _headers, body = _json(self.base, "/artifacts")
        self.assertEqual(status, 200)
        item = next(i for i in body["items"] if i["id"] == self.artifact)
        self.assertTrue(item["retrievable"])
        self.assertTrue(item["file"]["retrievable"])
        self.assertEqual(item["file"]["content_type"], "application/json; charset=utf-8")

        status, headers, content = _request(
            self.base, f"/artifacts/{self.artifact}/content")
        self.assertEqual(status, 200)
        self.assertEqual(content, b'{"mae": 0.01}\n')
        self.assertIn("ETag", headers)
        self.assertIn("inline", headers["Content-Disposition"])

        status, headers, body = _request(
            self.base, f"/artifacts/{self.artifact}/content",
            headers={"If-None-Match": headers["ETag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

        status, headers, body = _request(
            self.base, f"/artifacts/{self.artifact}/content", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), len(b'{"mae": 0.01}\n'))

        status, headers, content = _request(
            self.base, f"/artifacts/{self.html_artifact}/content")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertTrue(headers["Content-Disposition"].startswith("attachment"))

    def test_artifact_confinement(self) -> None:
        for artifact, expected in (
                (self.outside_artifact, 403),
                (self.traversal_artifact, 403),
                (self.missing_artifact, 404)):
            status, _headers, _body = _request(
                self.base, f"/artifacts/{artifact}/content")
            self.assertEqual(status, expected,
                             msg=f"artifact {artifact} returned {status}")
        if self.symlink_artifact:
            status, _headers, _body = _request(
                self.base, f"/artifacts/{self.symlink_artifact}/content")
            self.assertEqual(status, 403)

        status, _headers, body = _json(self.base, "/artifacts")
        by_id = {item["id"]: item for item in body["items"]}
        self.assertFalse(by_id[self.outside_artifact]["retrievable"])
        self.assertFalse(by_id[self.traversal_artifact]["retrievable"])
        self.assertFalse(by_id[self.missing_artifact]["retrievable"])

    # ----------------------------------------------------------------- memory
    def test_memory_and_skills(self) -> None:
        status, _headers, body = _json(self.base, "/memory")
        self.assertEqual(status, 200)
        self.assertEqual(body["counts"]["notes"], 1)
        self.assertTrue(body["skills"]["available"])
        self.assertFalse(body["self_model"]["available"])

        status, _headers, body = _json(self.base, "/memory/search?q=linearity")
        self.assertEqual(status, 200)
        kinds = {item["memory_kind"] for item in body["items"]}
        self.assertIn("notes", kinds)
        self.assertIn("episodes", kinds)
        status, _headers, body = _json(
            self.base, "/memory/search?q=linearity&kinds=notes")
        self.assertTrue(body["items"])
        self.assertTrue(all(item["memory_kind"] == "notes" for item in body["items"]))
        self.assertEqual(_request(self.base, "/memory/search")[0], 400)

        status, _headers, body = _json(self.base, "/skills")
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        self.assertEqual([item["name"] for item in body["items"]], ["example.md"])

        status, _headers, body = _json(self.base, "/self-model")
        self.assertEqual(status, 200)
        self.assertFalse(body["available"])
        self.assertFalse(body["implemented"])

    def test_metrics(self) -> None:
        status, _headers, body = _json(self.base, "/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(body["gochujang"]["latest_session"]["id"], self.real_session)
        self.assertEqual(body["gochujang"]["latest_session_usage"]["prompt_tokens"], 100)
        self.assertEqual(body["gochujang"]["latest_session_usage"]["completion_tokens"], 20)
        self.assertEqual(body["gochujang"]["sessions_by_provenance"],
                         {"real": 1, "mock": 1, "calibration": 1})
        self.assertEqual(body["gochujang"]["tool_calls"], {"world_observe": 1})
        self.assertNotIn(str(self.paths.root), json.dumps(body))

    def test_openapi(self) -> None:
        if not (self.paths.docs / "openapi.json").exists():
            self.skipTest("docs/openapi.json not present")
        status, headers, body = _request(self.base, "/openapi.json")
        self.assertEqual(status, 200)
        spec = json.loads(body)
        self.assertEqual(spec["openapi"].split(".")[0], "3")
        for path in ("/v1/health", "/v1/current", "/v1/sessions",
                     "/v1/artifacts/{id}/content", "/v1/graph",
                     "/v1/memory/search", "/v1/self-model", "/v1/metrics",
                     "/v1/sources"):
            self.assertIn(path, spec["paths"])
        observation_params = {
            item.get("$ref") for item in
            spec["paths"]["/v1/observations"]["get"]["parameters"]}
        for ref in ("#/components/parameters/Domain",
                    "#/components/parameters/FinalUrl",
                    "#/components/parameters/IncludeSynthetic"):
            self.assertIn(ref, observation_params)

    # ------------------------------------------------------------------ safety
    def test_read_only_guard(self) -> None:
        with ReadStore(self.paths.db) as store:
            with self.assertRaises(RuntimeError):
                store._execute("DELETE FROM sessions")
            self.assertEqual(store.scalar("SELECT COUNT(*) FROM sessions"), 3)


class ResearchScopeApiTests(unittest.TestCase):
    """Mock and synthetic/calibration rows must not look like current research.

    The fixture deliberately makes the mock and synthetic sessions newer than
    the real one, so an unfiltered "latest" query would select the wrong row.
    """

    REAL_EPISODE_ARTIFACTS = ["/etc/passwd", "/usr/bin/hostbin",
                              "/proc/self/environ", "/run/runsecret"]

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths = make_paths(cls.tmp.name)
        store = Store(cls.paths)
        store.migrate()
        cls.ids: dict[str, dict[str, str]] = {}

        def make_session(key: str, trigger: str, mode: str, started: str) -> str:
            sid = store.create_session(
                mode=mode, trigger=trigger, config_json="{}",
                model_meta_json=util.dumps(
                    {"kind": "mock" if trigger == "mock" else "llama"}),
                budget_json="{}")
            store.update_session(sid, started_at=started, ended_at=started,
                                 status="finished")
            cls.ids.setdefault(key, {})["session"] = sid
            return sid

        real = make_session("real", "cli", "open", "2026-12-03T12:00:00+00:00")
        mock = make_session("mock", "mock", "open", "2026-12-03T13:00:00+00:00")
        cal = make_session("cal", "cli", "synthetic",
                           "2026-12-03T14:00:00+00:00")

        def fill(key: str, sid: str, trust: str, tool: str) -> None:
            obs = store.add_observation(
                session_id=sid, world="local", action="probe", action_json={},
                content=f"scopecheck observation {key}", features={"value": 1.0},
                trust=trust, source=f"scopecheck:{key}")
            cls.ids[key]["observation"] = obs
            if key == "real":
                syn = store.add_observation(
                    session_id=sid, world="synthetic", action="probe",
                    action_json={}, content="scopecheck synthetic observation",
                    features={"value": 0.0}, trust="harness",
                    source="synthetic:seed=scopecheck")
                cls.ids[key]["synthetic_observation"] = syn
            question = store.add_question(
                session_id=sid, text=f"scopecheck question {key}",
                kind="exploratory")
            cls.ids[key]["question"] = question
            theory = store.add_theory(
                session_id=sid, statement=f"scopecheck theory {key}",
                question_id=question)
            cls.ids[key]["theory"] = theory
            prediction = store.add_prediction(
                session_id=sid, theory_id=theory, question_id=question,
                target={"kind": "observation", "world": "local",
                        "action": "probe", "params": {}, "feature": "value"},
                expected={"kind": "numeric", "value": 0.0}, probability=0.5,
                tolerance=0.1)
            cls.ids[key]["prediction"] = prediction
            # Resolve without identifying evidence: the fixture forces all
            # created_at values later, so an evidence link could look
            # time-travelling relative to the prediction it resolves.
            store.resolve_prediction(prediction, 1.0)
            surprise = store.one(
                "SELECT id FROM surprises WHERE prediction_id=?",
                (prediction,))["id"]
            cls.ids[key]["surprise"] = surprise
            experiment = store.add_experiment(
                session_id=sid, title=f"scopecheck experiment {key}",
                entrypoint="run.py", frozen_dir=f"state/experiments/{key}",
                code_hash="codehash", mode="exploratory",
                question_id=question, theory_id=theory,
                prediction_id=prediction)
            run = store.begin_run(experiment_id=experiment,
                                  intent_key=f"intent-{key}", seed=1,
                                  env_hash="env", stdout_path="stdout.log",
                                  stderr_path="stderr.log")
            store.finish_run(run, exit_code=0, metrics={"mae": 0.1},
                             artifacts=[], wall_time=1.0)
            cls.ids[key]["experiment"] = experiment
            artifacts = (list(cls.REAL_EPISODE_ARTIFACTS) if key == "real"
                         else [f"artifact-{key}"])
            episode = store.add_episode(
                session_id=sid, title=f"scopecheck episode {key}",
                summary=f"scopecheck summary {key}", artifacts=artifacts)
            cls.ids[key]["episode"] = episode
            note = store.add_note(session_id=sid,
                                  text=f"scopecheck note {key}")
            cls.ids[key]["note"] = note
            store.log_retrieval(sid, f"scopecheck {key}", [obs])
            store.next_step(sid, "action", tool, "completed",
                            {"args": "{}", "result": "{}"})
            store.next_step(sid, "model", "chat", "completed",
                            {"usage": {"prompt_tokens": 10,
                                       "completion_tokens": 2,
                                       "total_tokens": 12},
                             "latency": 0.5, "content": f"scopecheck {key}"})

        fill("real", real, "local", "tool_real")
        fill("mock", mock, "harness", "tool_mock")
        fill("cal", cal, "harness", "tool_cal")

        # Children under the real question, recorded by non-research sessions.
        cls.ids["mock"]["child"] = store.add_question(
            session_id=mock, text="scopecheck mock child",
            kind="exploratory", parent_id=cls.ids["real"]["question"])
        cls.ids["cal"]["child"] = store.add_question(
            session_id=cal, text="scopecheck cal child",
            kind="exploratory", parent_id=cls.ids["real"]["question"])

        cls.ids["real"]["artifact"] = store.add_artifact(
            session_id=real, name="scopecheck.bin", path="/etc/shadow",
            hash=None, size=None)
        store.close()

        # Deterministic ordering: mock newer than real, synthetic newest.
        timestamps = {"real": "2026-12-03T12:00:00+00:00",
                      "mock": "2026-12-03T13:00:00+00:00",
                      "cal": "2026-12-03T14:00:00+00:00"}
        conn = sqlite3.connect(cls.paths.db)
        try:
            for key, sid in (("real", real), ("mock", mock), ("cal", cal)):
                ts = timestamps[key]
                conn.execute("UPDATE sessions SET started_at=? WHERE id=?",
                             (ts, sid))
                for table in ("steps", "observations", "questions", "theories",
                              "predictions", "revisions", "actions", "surprises",
                              "experiments", "episodes", "artifacts", "notes",
                              "retrieval_log"):
                    conn.execute(f"UPDATE {table} SET created_at=? "
                                 f"WHERE session_id=?", (ts, sid))
                conn.execute(
                    "UPDATE experiment_runs SET created_at=? WHERE experiment_id "
                    "IN (SELECT id FROM experiments WHERE session_id=?)", (ts, sid))
            conn.commit()
        finally:
            conn.close()

        cls.settings = load_settings(cls.paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
        cls.server = create_server(cls.settings)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)
        cls.tmp.cleanup()

    def _id(self, key: str, field: str) -> str:
        return self.ids[key][field]

    def test_current_default_scope_and_restore(self) -> None:
        status, _headers, body = _json(self.base, "/current")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertEqual(body["session"]["id"], self._id("real", "session"))
        self.assertEqual(body["session"]["provenance"], "real")
        for field, key in (("latest_episode", "episode"),
                           ("latest_theory", "theory"),
                           ("latest_experiment", "experiment"),
                           ("last_surprise", "surprise"),
                           ("last_artifact", "artifact")):
            self.assertEqual(body[field]["id"], self._id("real", key),
                             msg=field)
        self.assertEqual(body["counts"]["sessions"], 1)
        self.assertEqual(body["counts"]["observations"], 1)
        self.assertEqual(body["counts"]["excluded"]["synthetic_sessions"], 1)
        self.assertEqual(body["raw_counts"]["sessions"], 3)
        self.assertEqual(body["raw_counts"]["observations"], 4)

        status, _headers, body = _json(self.base, "/current?include_mock=true")
        self.assertEqual(body["session"]["id"], self._id("mock", "session"))
        self.assertEqual(body["session"]["provenance"], "mock")
        self.assertEqual(body["latest_episode"]["id"],
                         self._id("mock", "episode"))
        self.assertEqual(body["counts"]["sessions"], 2)
        self.assertEqual(body["counts"]["observations"], 2)

        status, _headers, body = _json(
            self.base, "/current?include_synthetic=true")
        self.assertEqual(body["session"]["id"], self._id("cal", "session"))
        self.assertEqual(body["session"]["provenance"], "calibration")
        self.assertEqual(body["latest_episode"]["id"],
                         self._id("cal", "episode"))
        self.assertEqual(body["counts"]["sessions"], 2)
        self.assertEqual(body["counts"]["observations"], 3)

        status, _headers, body = _json(self.base, "/current?raw=true")
        self.assertEqual(body["session"]["id"], self._id("cal", "session"))
        self.assertEqual(body["counts"]["sessions"], 3)
        self.assertEqual(body["counts"]["observations"], 4)

        self.assertEqual(_request(self.base, "/current?bogus=1")[0], 400)

    def test_metrics_research_scope(self) -> None:
        status, _headers, body = _json(self.base, "/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertEqual(body["gochujang"]["latest_session"]["id"],
                         self._id("real", "session"))
        self.assertEqual(body["gochujang"]["latest_session_usage"]["prompt_tokens"],
                         10)
        self.assertEqual(body["gochujang"]["tool_calls"], {"tool_real": 1})
        self.assertEqual(body["gochujang"]["experiments"]["runs"], 1)

        status, _headers, body = _json(self.base, "/metrics?include_mock=true")
        self.assertEqual(body["gochujang"]["latest_session"]["id"],
                         self._id("mock", "session"))
        self.assertEqual(body["gochujang"]["tool_calls"],
                         {"tool_real": 1, "tool_mock": 1})
        self.assertEqual(body["gochujang"]["experiments"]["runs"], 2)

        status, _headers, body = _json(self.base, "/metrics?raw=true")
        self.assertEqual(body["gochujang"]["latest_session"]["id"],
                         self._id("cal", "session"))
        self.assertEqual(body["gochujang"]["tool_calls"],
                         {"tool_real": 1, "tool_mock": 1, "tool_cal": 1})
        self.assertEqual(body["gochujang"]["experiments"]["runs"], 3)

    def test_graph_scope_and_provenance(self) -> None:
        status, _headers, body = _json(self.base, "/graph")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        ids = {node["id"] for node in body["nodes"]}
        self.assertIn(self._id("real", "question"), ids)
        self.assertIn(self._id("real", "observation"), ids)
        for key in ("mock", "cal"):
            self.assertNotIn(self._id(key, "session"), ids)
            self.assertNotIn(self._id(key, "question"), ids)
            self.assertNotIn(self._id(key, "observation"), ids)
        self.assertNotIn(self._id("real", "synthetic_observation"), ids)
        provenance = {node["id"]: node.get("provenance")
                      for node in body["nodes"]}
        self.assertEqual(provenance[self._id("real", "session")], "real")
        self.assertEqual(provenance[self._id("real", "question")], "real")

        status, _headers, body = _json(
            self.base, "/graph?include_synthetic=true")
        ids = {node["id"] for node in body["nodes"]}
        self.assertIn(self._id("cal", "session"), ids)
        self.assertIn(self._id("real", "synthetic_observation"), ids)
        self.assertNotIn(self._id("mock", "session"), ids)
        provenance = {node["id"]: node.get("provenance")
                      for node in body["nodes"]}
        self.assertEqual(provenance[self._id("cal", "session")], "calibration")

        status, _headers, body = _json(self.base, "/graph?include_mock=true")
        ids = {node["id"] for node in body["nodes"]}
        self.assertIn(self._id("mock", "session"), ids)
        self.assertNotIn(self._id("cal", "session"), ids)

        status, _headers, body = _json(self.base, "/graph?raw=true")
        ids = {node["id"] for node in body["nodes"]}
        for key in ("real", "mock", "cal"):
            self.assertIn(self._id(key, "session"), ids)
        self.assertIn(self._id("real", "synthetic_observation"), ids)

        # An explicit session id remains an archival selection: the whole
        # neighborhood of that session is returned, including its provenance.
        status, _headers, body = _json(
            self.base, f"/graph?session_id={self._id('mock', 'session')}")
        self.assertEqual(status, 200)
        ids = {node["id"] for node in body["nodes"]}
        self.assertIn(self._id("mock", "session"), ids)
        self.assertIn(self._id("mock", "question"), ids)
        for key in ("real", "cal"):
            self.assertNotIn(self._id(key, "session"), ids)
        provenance = {node["id"]: node.get("provenance")
                      for node in body["nodes"]}
        self.assertEqual(provenance[self._id("mock", "session")], "mock")

    def test_memory_overview_and_search_scope(self) -> None:
        status, _headers, body = _json(self.base, "/memory")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertEqual(body["counts"], {"notes": 1, "retrieval_log": 1})
        self.assertEqual([note["id"] for note in body["recent_notes"]],
                         [self._id("real", "note")])
        self.assertEqual(body["evidence_balance"], {"local": 1})

        status, _headers, body = _json(self.base, "/memory?include_mock=true")
        self.assertEqual(body["counts"]["notes"], 2)
        status, _headers, body = _json(
            self.base, "/memory?include_synthetic=true")
        self.assertEqual(body["counts"]["notes"], 2)
        status, _headers, body = _json(self.base, "/memory?raw=true")
        self.assertEqual(body["counts"]["notes"], 3)

        status, _headers, body = _json(
            self.base, "/memory/search?q=scopecheck")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertTrue(body["items"])
        self.assertTrue(all(item["session_id"] == self._id("real", "session")
                            for item in body["items"]))
        observation_ids = {item["id"] for item in body["items"]
                           if item["memory_kind"] == "observations"}
        self.assertEqual(observation_ids, {self._id("real", "observation")})

        status, _headers, body = _json(
            self.base, "/memory/search?q=scopecheck&kinds=observations"
                       "&include_synthetic=true")
        observation_ids = {item["id"] for item in body["items"]}
        self.assertEqual(observation_ids, {
            self._id("real", "observation"),
            self._id("real", "synthetic_observation"),
            self._id("cal", "observation"),
        })

        status, _headers, body = _json(
            self.base, "/memory/search?q=scopecheck&include_mock=true")
        self.assertIn(self._id("mock", "session"),
                      {item["session_id"] for item in body["items"]})

        status, _headers, body = _json(
            self.base, "/memory/search?q=scopecheck&raw=true")
        self.assertEqual({item["session_id"] for item in body["items"]},
                         {self._id(key, "session")
                          for key in ("real", "mock", "cal")})

    def test_threads_and_thread_detail_scope(self) -> None:
        status, _headers, body = _json(self.base, "/threads")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        self.assertEqual(body["pagination"]["total"], 1)
        item = body["items"][0]
        self.assertEqual(item["question"]["id"], self._id("real", "question"))
        self.assertEqual(item["counts"]["children"], 0)
        self.assertEqual(item["counts"]["theories"], 1)
        self.assertEqual(item["counts"]["predictions"], 1)
        self.assertEqual(item["counts"]["experiments"], 1)

        status, _headers, body = _json(self.base, "/threads?include_mock=true")
        self.assertEqual(body["pagination"]["total"], 2)
        real_item = next(item for item in body["items"]
                         if item["question"]["id"] ==
                         self._id("real", "question"))
        self.assertEqual(real_item["counts"]["children"], 1)

        status, _headers, body = _json(
            self.base, "/threads?include_synthetic=true")
        self.assertEqual(body["pagination"]["total"], 2)
        real_item = next(item for item in body["items"]
                         if item["question"]["id"] ==
                         self._id("real", "question"))
        self.assertEqual(real_item["counts"]["children"], 1)

        status, _headers, body = _json(self.base, "/threads?raw=true")
        self.assertEqual(body["pagination"]["total"], 3)
        real_item = next(item for item in body["items"]
                         if item["question"]["id"] ==
                         self._id("real", "question"))
        self.assertEqual(real_item["counts"]["children"], 2)

        status, _headers, thread = _json(
            self.base, f"/questions/{self._id('real', 'question')}/thread")
        self.assertEqual(status, 200)
        self.assertEqual(thread["question"]["id"], self._id("real", "question"))
        self.assertEqual(thread["children"], [])

        status, _headers, thread = _json(
            self.base, f"/questions/{self._id('real', 'question')}/thread"
                       "?include_mock=true")
        self.assertEqual([child["id"] for child in thread["children"]],
                         [self._id("mock", "child")])

        # A mock question is still reachable by id (archival detail).
        status, _headers, thread = _json(
            self.base, f"/questions/{self._id('mock', 'question')}/thread")
        self.assertEqual(status, 200)
        self.assertEqual(thread["question"]["id"], self._id("mock", "question"))

    def test_observations_and_sources_scope(self) -> None:
        status, _headers, body = _json(self.base, "/observations")
        self.assertEqual(status, 200)
        self.assertEqual(body["pagination"]["total"], 1)
        self.assertEqual(body["items"][0]["id"], self._id("real", "observation"))

        status, _headers, body = _json(self.base, "/observations?include_mock=true")
        self.assertEqual(body["pagination"]["total"], 2)
        self.assertIn(self._id("mock", "observation"),
                      {item["id"] for item in body["items"]})

        status, _headers, body = _json(
            self.base, "/observations?include_synthetic=true")
        self.assertEqual(body["pagination"]["total"], 3)
        self.assertIn(self._id("real", "synthetic_observation"),
                      {item["id"] for item in body["items"]})

        status, _headers, body = _json(
            self.base, "/observations?include_mock=true&include_synthetic=true")
        self.assertEqual(body["pagination"]["total"], 4)
        self.assertEqual(_request(self.base, "/observations?raw=true")[0], 400)

        status, _headers, body = _json(self.base, "/sources")
        self.assertEqual(body["observation_count"], 1)
        self.assertEqual(body["filters"], {"include_mock": False,
                                           "include_synthetic": False})
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        status, _headers, body = _json(self.base, "/sources?include_mock=true")
        self.assertEqual(body["observation_count"], 2)
        status, _headers, body = _json(
            self.base, "/sources?include_synthetic=true")
        self.assertEqual(body["observation_count"], 3)
        status, _headers, body = _json(self.base, "/sources?raw=true")
        self.assertEqual(body["observation_count"], 4)
        self.assertEqual(body["filters"], {"include_mock": True,
                                           "include_synthetic": True})

    def test_derived_status_is_sanitized(self) -> None:
        status, _headers, body = _json(self.base, "/status")
        self.assertEqual(status, 200)
        self.assertFalse(body["available"])
        self.assertEqual(body["scope"], {"include_mock": False,
                                         "include_synthetic": False,
                                         "raw": False})
        derived = body["derived"]
        self.assertEqual(derived["session"]["id"], self._id("real", "session"))
        self.assertEqual(derived["last_episode"]["id"],
                         self._id("real", "episode"))
        self.assertEqual(derived["last_episode"]["artifacts"],
                         ["passwd", "hostbin", "environ", "runsecret"])
        self.assertEqual(derived["last_artifact"]["path"], "shadow")
        serialized = json.dumps(body)
        for leaked in ("/etc/passwd", "/usr/bin/hostbin", "/proc/self/environ",
                       "/run/runsecret", "/etc/shadow"):
            self.assertNotIn(leaked, serialized)

        status, _headers, body = _json(self.base, "/status?raw=true")
        self.assertEqual(body["scope"]["raw"], True)

    def test_detail_by_id_remains_archival(self) -> None:
        for resource, key, field in (
                ("sessions", "mock", "session"),
                ("episodes", "mock", "episode"),
                ("theories", "mock", "theory"),
                ("observations", "mock", "observation"),
                ("observations", "real", "synthetic_observation"),
                ("notes", "mock", "note"),
                ("surprises", "mock", "surprise")):
            status, _headers, body = _json(
                self.base, f"/{resource}/{self._id(key, field)}")
            self.assertEqual(status, 200,
                             msg=f"{resource}/{field} detail was not archival")
            self.assertEqual(body["id"], self._id(key, field))


class ApiUnavailableFixture(unittest.TestCase):
    def test_missing_database_is_reported_not_fabricated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
            server = create_server(settings)
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, _headers, body = _json(base, "/health")
                self.assertEqual(status, 503)
                self.assertEqual(body["status"], "unavailable")
                self.assertFalse(body["database"]["available"])
                status, _headers, body = _json(base, "/sessions")
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["code"], "database_unavailable")
                status, _headers, caps = _json(base, "/capabilities")
                self.assertEqual(status, 200)
                self.assertFalse(caps["capabilities"]["sessions"]["available"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)


class ApiNetworkTests(unittest.TestCase):
    def _start(self, settings):
        server = create_server(settings)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, f"http://127.0.0.1:{server.server_address[1]}/v1"

    def test_allowlist_blocks_before_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN,
                                     allowed_networks=["192.0.2.0/24"],
                                     log_requests=False)
            server, thread, base = self._start(settings)
            try:
                status, _headers, body = _json(base, "/health")
                self.assertEqual(status, 403)
                self.assertEqual(body["error"]["code"], "client_forbidden")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)

    def test_cors_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN,
                                     allowed_networks=["127.0.0.0/8"],
                                     cors_origins=["http://observatory.local"],
                                     log_requests=False)
            server, thread, base = self._start(settings)
            try:
                status, headers, _body = _request(
                    base, "/health", token=None, method="OPTIONS",
                    headers={"Origin": "http://observatory.local"})
                self.assertEqual(status, 204)
                self.assertEqual(headers["Access-Control-Allow-Origin"],
                                 "http://observatory.local")
                status, headers, _body = _request(
                    base, "/health", headers={"Origin": "http://observatory.local"})
                self.assertEqual(headers["Access-Control-Allow-Origin"],
                                 "http://observatory.local")
                status, headers, _body = _request(
                    base, "/health", headers={"Origin": "http://evil.local"})
                self.assertNotIn("Access-Control-Allow-Origin", headers)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)


class ApiSchemaTests(unittest.TestCase):
    def test_newer_schema_is_degraded_not_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            store = Store(paths)
            store.migrate()
            store.close()
            conn = sqlite3.connect(paths.db)
            try:
                conn.execute("PRAGMA user_version=99")
                conn.commit()
            finally:
                conn.close()
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
            server = create_server(settings)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            try:
                status, _headers, body = _json(base, "/health")
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], "degraded")
                self.assertTrue(body["database"]["schema_newer_than_api"])
                status, _headers, body = _json(base, "/sessions")
                self.assertEqual(status, 200)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)


class ApiConcurrencyTests(unittest.TestCase):
    def test_reads_continue_during_writer_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            store = Store(paths)
            store.migrate()
            sid = store.create_session(
                mode="open", trigger="cli", config_json="{}",
                model_meta_json=util.dumps({"kind": "llama"}),
                budget_json="{}")
            store.close()
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
            server = create_server(settings)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            writer = sqlite3.connect(paths.db, isolation_level=None)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute(
                    "INSERT INTO sessions(id,started_at,status,trigger,mode,"
                    "config_json,model_meta_json,budget_json,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    ("S-concurrent", util.now_iso(), "running", "cli", "open",
                     "{}", util.dumps({"kind": "llama"}), "{}", util.now_iso()))
                status, _headers, body = _json(base, "/sessions")
                self.assertEqual(status, 200)
                self.assertEqual(body["pagination"]["total"], 1)
                self.assertEqual(body["items"][0]["id"], sid)
                writer.execute("COMMIT")
                status, _headers, body = _json(base, "/sessions")
                self.assertEqual(status, 200)
                self.assertEqual(body["pagination"]["total"], 2)
            finally:
                try:
                    writer.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                writer.close()
                server.shutdown()
                server.server_close()
                thread.join(5)


class ApiConfigTests(unittest.TestCase):
    def test_init_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            path, token = init_token(paths)
            self.assertEqual(path, paths.state / "api.token")
            self.assertGreaterEqual(len(token), 16)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_text().strip(), token)
            with self.assertRaises(ConfigError):
                init_token(paths)
            _path, replacement = init_token(paths, force=True)
            self.assertNotEqual(replacement, token)

    def test_lan_requires_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            with mock.patch.dict(os.environ, {}, clear=False):
                for key in ("GOCHUJANG_API_TOKEN", "GOCHUJANG_API_HOST", "GOCHUJANG_API_PORT",
                            "GOCHUJANG_API_TOKEN_FILE", "GOCHUJANG_API_ALLOWED_NETWORKS"):
                    os.environ.pop(key, None)
                with self.assertRaises(ConfigError):
                    load_settings(paths, host="0.0.0.0", port=8091)
                settings = load_settings(paths, host="0.0.0.0", port=8091,
                                         token=TOKEN)
                self.assertFalse(settings.loopback)
                self.assertTrue(settings.auth_required)

    def test_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN, allowed_networks=["192.0.2.0/24"],
                                     log_requests=False)
            self.assertFalse(settings.client_allowed("127.0.0.1"))
            self.assertTrue(settings.client_allowed("192.0.2.5"))
            self.assertTrue(settings.client_allowed("::ffff:192.0.2.5"))
            self.assertFalse(settings.client_allowed("not-an-ip"))

    def test_token_file_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            token_file = paths.state / "api.token"
            token_file.write_text(TOKEN)
            os.chmod(token_file, 0o644)
            with mock.patch.dict(os.environ, {}, clear=False):
                for key in ("GOCHUJANG_API_TOKEN", "GOCHUJANG_API_TOKEN_FILE"):
                    os.environ.pop(key, None)
                local = load_settings(paths, host="127.0.0.1", port=0,
                                      log_requests=False)
                self.assertTrue(any("chmod 600" in w for w in local.warnings))
                with self.assertRaises(ConfigError):
                    load_settings(paths, host="0.0.0.0", port=8091,
                                  log_requests=False)

    def test_token_never_in_printable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            settings = load_settings(paths, host="127.0.0.1", port=0,
                                     token=TOKEN, log_requests=False)
            self.assertNotIn(TOKEN, json.dumps(settings.printable()))


if __name__ == "__main__":
    unittest.main()
