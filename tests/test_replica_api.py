from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochujang import util
from gochujang.api.config import load_settings
from gochujang.artifact_curation import CurationStore
from gochujang.artifact_store import ArtifactStore
from gochujang.api.server import create_server
from gochujang.config import load as load_config
from gochujang.db import SCHEMA_VERSION, Store
from gochujang.paths import Paths
from gochujang.sync.config import load_publish_settings
from gochujang.sync.manifest import build_manifest
from gochujang.sync.publisher import Publisher
from gochujang.sync.snapshot import build_snapshot
from fake_ingest import TOKEN, FakeIngest

ARTIFACT_BYTES = b'{"mae": 0.01}\n'


def _fixture(tmp: str):
    paths = make_paths(tmp)
    store = Store(paths)
    store.migrate()
    session = store.create_session(
        mode="open", trigger="cli", config_json="{}",
        model_meta_json=util.dumps({"kind": "llama", "host": "127.0.0.1",
                                    "port": 8083, "model": "qwen",
                                    "stream": True}),
        budget_json="{}", pid=4242)
    store.update_session(session, ended_at=util.now_iso(), status="finished")
    obs = store.add_observation(
        session_id=session, world="synthetic", action="probe",
        action_json={"x": 0.0}, content="probe", features={"y1": 0.1},
        trust="harness", source="synthetic:seed=1",
        requested_url="https://synthetic.example/seed",
        final_url="https://synthetic.example/seed.pdf",
        retrieved_at=util.now_iso(), http_status=200,
        content_type="application/pdf", raw_sha256="d" * 64,
        provenance={"engine": "synthetic", "pdf": True})
    store.add_observation_sources(obs, [
        {"rank": 1, "url": "https://synthetic.example/seed",
         "title": "Synthetic seed", "engine": "synthetic"},
    ])
    live_obs = store.add_observation(
        session_id=session, world="local", action="fetch",
        action_json={}, content="fetched paper", features={},
        trust="local", source="local:web",
        requested_url="https://www.example.com/paper",
        final_url="https://example.com/paper.pdf",
        retrieved_at=util.now_iso(), http_status=200,
        content_type="application/pdf", raw_sha256="e" * 64,
        provenance={"engine": "searxng", "cache_hit": True, "pdf": True})
    store.add_observation_sources(live_obs, [
        {"rank": 1, "url": "https://example.com/paper.pdf",
         "title": "Paper", "engine": "searxng"},
    ])
    question = store.add_question(
        session_id=session, text="Is it linear?", kind="formal",
        scope="synthetic", measurable_outcome="residual",
        falsification="residual > 0.2", required_evidence="grid",
        origin={"observation_ids": [obs]})
    store.park_question(question, note="waiting for data")
    store.conclude_question(question, note="linear within tolerance",
                            observation_ids=[live_obs])
    artifact_path = paths.lab_artifacts / "EXP-test" / "result.json"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(ARTIFACT_BYTES)
    stored = ArtifactStore(paths.artifact_store).put(artifact_path)
    artifact = store.add_artifact(
        session_id=session, name="result.json",
        path=str(artifact_path.relative_to(paths.root)),
        hash=stored.sha256, size=stored.size, kind="experiment_output")
    CurationStore(
        paths.artifact_curation,
        paths.locks / "artifact-curation.lock").set_decision(
            artifact, stored.sha256, stored.size,
            recommendation="eligible", reason="replica fixture")
    status = {"generated_at": util.now_iso(), "state": "finished",
              "session": {"id": session, "status": "finished"},
              "counts": {"sessions": 1}}
    util.atomic_write(paths.status_json, json.dumps(status), mode=0o600)
    store.close()
    return paths, {"session": session, "question": question,
                   "observation": obs, "live_observation": live_obs,
                   "artifact": artifact, "artifact_sha": util.sha256_bytes(
                       ARTIFACT_BYTES)}


def _publish(paths, fake):
    cfg = load_config(paths)
    settings = load_publish_settings(
        paths, cfg, url=fake.base_url(), token=TOKEN, attempts=2, timeout_s=5,
        env_file=str(Path(paths.root) / "no-publish.env"))
    outcome = Publisher(paths, settings).publish()
    assert outcome.ok, outcome.as_dict()
    return outcome


@contextmanager
def _serve(settings):
    server = create_server(settings)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _json(base: str, path: str):
    request = urllib.request.Request(
        base + path, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        finally:
            exc.close()


def _bytes(base: str, path: str):
    request = urllib.request.Request(
        base + path, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()


class ReplicaApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths, cls.ids = _fixture(cls.tmp.name)
        cls.fake = FakeIngest(Path(cls.tmp.name) / "receiver").start()
        cls.outcome = _publish(cls.paths, cls.fake)
        cls.root = cls.fake.root

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fake.stop()
        cls.tmp.cleanup()

    def _settings(self, *, sync_stale_seconds: int = 1800):
        return load_settings(
            self.paths, host="127.0.0.1", port=0, token=TOKEN,
            mode="replica", replica_root=str(self.root),
            sync_stale_seconds=sync_stale_seconds, log_requests=False)

    def test_health_status_current_and_sync(self) -> None:
        with _serve(self._settings()) as base:
            status, health = _json(base, "/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["mode"], "replica")
            self.assertEqual(health["gochujang"]["reachability"], "unknown")
            self.assertFalse(health["gochujang"]["session"]["current"])
            sync = health["sync"]
            self.assertEqual(sync["mode"], "replica")
            self.assertTrue(sync["available"])
            self.assertFalse(sync["stale"])
            self.assertEqual(sync["generation_id"], self.outcome.generation_id)
            self.assertEqual(sync["sequence"], 1)
            self.assertEqual(sync["schema_version"], SCHEMA_VERSION)
            self.assertEqual(sync["artifact_count"], 1)

            status, body = _json(base, "/status")
            self.assertEqual(status, 200)
            self.assertEqual(body["mode"], "replica")
            self.assertEqual(body["sync"]["generation_id"],
                             self.outcome.generation_id)
            self.assertTrue(body["available"])
            self.assertEqual(
                body["source"],
                f"generations/{self.outcome.generation_id}/status/status.json")
            self.assertEqual(body["status"]["state"], "finished")
            self.assertEqual(body["freshness"]["kind"], "replica_snapshot")
            self.assertFalse(body["agent_activity"]["determinable"])
            self.assertFalse(body["agent_activity"]["session_current"])
            self.assertNotIn(str(self.root), json.dumps(body))

            status, body = _json(base, "/current")
            self.assertEqual(status, 200)
            self.assertEqual(body["mode"], "replica")
            self.assertFalse(body["session"]["current"])
            self.assertEqual(body["session"]["id"], self.ids["session"])
            self.assertEqual(body["sync"]["generation_id"],
                             self.outcome.generation_id)
            self.assertEqual(body["counts"]["sessions"], 1)
            self.assertEqual(body["counts"]["observations"], 1)
            self.assertEqual(body["raw_counts"]["observations"], 2)
            self.assertEqual(body["freshness"]["kind"], "replica_snapshot")
            self.assertFalse(body["agent_activity"]["determinable"])

            status, body = _json(base, "/sync")
            self.assertEqual(status, 200)
            self.assertEqual(body["object"], "sync")
            self.assertEqual(body["mode"], "replica")
            self.assertEqual(body["generation_id"], self.outcome.generation_id)

            status, body = _json(base, "/sessions")
            self.assertEqual(status, 200)
            self.assertEqual(body["pagination"]["total"], 1)
            self.assertEqual(body["items"][0]["id"], self.ids["session"])

    def test_schema_v2_provenance_and_research_scope(self) -> None:
        with _serve(self._settings()) as base:
            status, body = _json(base, "/observations")
            self.assertEqual(status, 200)
            self.assertEqual(body["pagination"]["total"], 1)
            self.assertEqual(body["items"][0]["id"], self.ids["live_observation"])
            self.assertEqual(
                body["items"][0]["final_url"], "https://example.com/paper.pdf")
            self.assertEqual(body["items"][0]["sources"][0]["engine"], "searxng")

            status, body = _json(base, "/observations?include_synthetic=true")
            self.assertEqual(body["pagination"]["total"], 2)

            status, body = _json(
                base, f"/observations/{self.ids['observation']}")
            self.assertEqual(status, 200)
            self.assertEqual(body["http_status"], 200)
            self.assertEqual(body["content_type"], "application/pdf")
            self.assertEqual(body["raw_sha256"], "d" * 64)
            self.assertEqual(body["provenance"]["engine"], "synthetic")
            self.assertEqual(body["sources"][0]["title"], "Synthetic seed")

            status, body = _json(base, "/sources")
            self.assertEqual(status, 200)
            self.assertEqual(body["observation_count"], 1)
            self.assertEqual(body["domains"][0]["domain"], "example.com")
            self.assertEqual(body["pdf_documents"], 1)
            self.assertEqual(body["filters"]["include_synthetic"], False)

            status, body = _json(base, "/sources?include_synthetic=true")
            self.assertEqual(body["observation_count"], 2)
            self.assertEqual(body["filters"]["include_synthetic"], True)

            status, body = _json(
                base, f"/questions/{self.ids['question']}")
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "concluded")
            self.assertEqual(body["latest_conclusion"]["note"],
                             "linear within tolerance")
            self.assertEqual(body["latest_conclusion"]["evidence"]
                             ["observation_ids"],
                             [self.ids["live_observation"]])

            status, body = _json(
                base, f"/questions/{self.ids['question']}/thread")
            self.assertEqual(status, 200)
            self.assertEqual(body["counts"]["events"], 2)
            self.assertEqual(body["counts"]["conclusions"], 1)

    def test_artifact_resolved_by_hash_not_recorded_path(self) -> None:
        snapshot = (self.root / "generations" / self.outcome.generation_id
                    / "snapshot" / "gochujang.db")
        # Test-only mutation of an activated generation: the recorded path must
        # be metadata and must never drive filesystem access.
        conn = sqlite3.connect(snapshot)
        try:
            conn.execute("UPDATE artifacts SET path=? WHERE id=?",
                         ("../../etc/passwd", self.ids["artifact"]))
            conn.commit()
        finally:
            conn.close()
        with _serve(self._settings()) as base:
            status, body = _json(base, "/artifacts")
            self.assertEqual(status, 200)
            item = next(i for i in body["items"] if i["id"] == self.ids["artifact"])
            self.assertTrue(item["retrievable"])
            status, content = _bytes(
                base, f"/artifacts/{self.ids['artifact']}/content")
            self.assertEqual(status, 200)
            self.assertEqual(content, ARTIFACT_BYTES)

    def test_invalid_hash_is_forbidden(self) -> None:
        snapshot = (self.root / "generations" / self.outcome.generation_id
                    / "snapshot" / "gochujang.db")
        conn = sqlite3.connect(snapshot)
        try:
            conn.execute("UPDATE artifacts SET hash=? WHERE id=?",
                         ("../../etc/passwd", self.ids["artifact"]))
            conn.commit()
        finally:
            conn.close()
        try:
            with _serve(self._settings()) as base:
                status, body = _json(base, "/artifacts")
                item = next(i for i in body["items"]
                            if i["id"] == self.ids["artifact"])
                self.assertFalse(item["retrievable"])
                status, _body = _bytes(
                    base, f"/artifacts/{self.ids['artifact']}/content")
                self.assertEqual(status, 403)
        finally:
            conn = sqlite3.connect(snapshot)
            try:
                conn.execute("UPDATE artifacts SET hash=? WHERE id=?",
                             (self.ids["artifact_sha"], self.ids["artifact"]))
                conn.commit()
            finally:
                conn.close()

    def test_stale_export_and_sync_are_reported_honestly(self) -> None:
        current_path = self.root / "current.json"
        status_path = (self.root / "generations" / self.outcome.generation_id
                       / "status" / "status.json")
        current_backup = current_path.read_bytes()
        status_backup = status_path.read_bytes()
        old = (datetime.now(UTC) - timedelta(hours=2)).replace(
            microsecond=0).isoformat().replace("+00:00", "Z")
        try:
            current = json.loads(current_backup)
            current["received_at"] = old
            current_path.write_text(json.dumps(current))
            status_doc = json.loads(status_backup)
            status_doc["generated_at"] = old
            status_path.write_text(json.dumps(status_doc))
            with _serve(self._settings()) as base:
                status, health = _json(base, "/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["gochujang"]["state"], "unknown")
                self.assertEqual(health["gochujang"]["last_reported_state"],
                                 "finished")
                self.assertEqual(health["gochujang"]["last_reported_at"], old)
                self.assertTrue(health["sync"]["stale"])
                self.assertFalse(health["gochujang"]["session"]["current"])
        finally:
            current_path.write_bytes(current_backup)
            status_path.write_bytes(status_backup)

    def test_missing_current_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = load_settings(
                self.paths, host="127.0.0.1", port=0, token=TOKEN,
                mode="replica", replica_root=tmp, log_requests=False)
            with _serve(settings) as base:
                status, health = _json(base, "/health")
                self.assertEqual(status, 503)
                self.assertEqual(health["gochujang"]["state"], "unknown")
                self.assertEqual(health["gochujang"]["reachability"], "unknown")
                self.assertFalse(health["sync"]["available"])
                status, body = _json(base, "/sessions")
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["code"], "replica_unavailable")
                status, body = _json(base, "/sync")
                self.assertEqual(status, 503)

    def test_replica_does_not_write_the_volume(self) -> None:
        generation = self.root / "generations" / self.outcome.generation_id
        before = {path: path.stat().st_mtime_ns
                  for path in generation.rglob("*") if path.is_file()}
        with _serve(self._settings()) as base:
            for path in ("/health", "/status", "/current", "/sessions",
                         "/observations", "/graph"):
                status, _body = _json(base, path)
                self.assertEqual(status, 200, msg=path)
        after = {path: path.stat().st_mtime_ns
                 for path in generation.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(Path(str(generation / "snapshot" / "gochujang.db")
                              + "-wal").exists())
        self.assertFalse(Path(str(generation / "snapshot" / "gochujang.db")
                              + "-shm").exists())

    def test_check_cli_in_both_modes(self) -> None:
        launcher = REPO / "bin" / "gochujang-api"
        live = subprocess.run(
            [str(launcher), "--root", str(self.paths.root), "--check"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(live.returncode, 0, msg=live.stderr)
        self.assertEqual(json.loads(live.stdout)["mode"], "live")
        replica = subprocess.run(
            [str(launcher), "--root", str(self.paths.root), "--mode", "replica",
             "--replica-root", str(self.root), "--check"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(replica.returncode, 0, msg=replica.stderr)
        payload = json.loads(replica.stdout)
        self.assertEqual(payload["mode"], "replica")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["generation"]["generation_id"],
                         self.outcome.generation_id)

    def test_live_mode_sync_endpoint(self) -> None:
        settings = load_settings(
            self.paths, host="127.0.0.1", port=0, token=TOKEN,
            log_requests=False)
        with _serve(settings) as base:
            status, body = _json(base, "/sync")
            self.assertEqual(status, 200)
            self.assertEqual(body["mode"], "live")
            self.assertFalse(body["available"])
            status, health = _json(base, "/health")
            self.assertEqual(health["mode"], "live")
            self.assertNotIn("sync", health)


class ReplicaKeepAliveTests(unittest.TestCase):
    def test_keepalive_connection_repins_current_json_each_request(self) -> None:
        """A reused HTTP/1.1 connection must not pin an old generation."""
        with tempfile.TemporaryDirectory() as tmp:
            paths, ids = _fixture(tmp)
            fake = FakeIngest(Path(tmp) / "receiver").start()
            server = None
            thread = None
            try:
                first = _publish(paths, fake)
                settings = load_settings(
                    paths, host="127.0.0.1", port=0, token=TOKEN,
                    mode="replica", replica_root=str(fake.root),
                    log_requests=False)
                server = create_server(settings)
                thread = threading.Thread(target=server.serve_forever,
                                          daemon=True)
                thread.start()
                connection = http.client.HTTPConnection(
                    "127.0.0.1", server.server_address[1], timeout=5)

                def get(path: str):
                    connection.request(
                        "GET", "/v1" + path,
                        headers={"Authorization": f"Bearer {TOKEN}"})
                    response = connection.getresponse()
                    body = response.read()
                    return response.status, json.loads(body)

                try:
                    status, sync = get("/sync")
                    self.assertEqual(status, 200)
                    self.assertEqual(sync["generation_id"], first.generation_id)
                    socket_object = connection.sock
                    self.assertIsNotNone(socket_object)

                    # Activate a second generation while the connection stays open.
                    store = Store(paths)
                    store.migrate()
                    store.add_note(session_id=ids["session"],
                                   text="second generation note")
                    second_path = (paths.lab_artifacts / "EXP-test"
                                   / "result2.json")
                    second_path.write_bytes(b'{"mae": 0.02}\n')
                    second_stored = ArtifactStore(paths.artifact_store).put(
                        second_path)
                    second_artifact = store.add_artifact(
                        session_id=ids["session"], name="result2.json",
                        path=str(second_path.relative_to(paths.root)),
                        hash=second_stored.sha256,
                        size=second_stored.size, kind="experiment_output")
                    CurationStore(
                        paths.artifact_curation,
                        paths.locks / "artifact-curation.lock").set_decision(
                            second_artifact, second_stored.sha256,
                            second_stored.size, recommendation="eligible",
                            reason="second replica fixture")
                    store.close()
                    second = _publish(paths, fake)
                    self.assertNotEqual(second.generation_id,
                                        first.generation_id)

                    status, sync = get("/sync")
                    self.assertEqual(status, 200)
                    self.assertEqual(sync["generation_id"], second.generation_id)
                    # Same persistent connection, not a reconnect.
                    self.assertIs(connection.sock, socket_object)

                    # One request pins one generation across DB-derived counts
                    # and sync metadata.
                    status, current = get("/current")
                    self.assertEqual(status, 200)
                    self.assertEqual(current["sync"]["generation_id"],
                                     second.generation_id)
                    self.assertEqual(current["counts"]["artifacts"], 2)
                    self.assertEqual(current["counts"]["notes"], 1)

                    status, artifacts = get("/artifacts")
                    self.assertEqual(status, 200)
                    self.assertEqual(artifacts["pagination"]["total"], 2)
                    self.assertIn(second_artifact,
                                  {item["id"] for item in artifacts["items"]})
                finally:
                    connection.close()
            finally:
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if thread is not None:
                    thread.join(5)
                fake.stop()


class ReplicaOfflineArtifactTests(unittest.TestCase):
    def test_curated_artifact_survives_loss_of_the_workstation_source(self) -> None:
        """The public replica serves a curated artifact without the workstation.

        Deleting both the working file and the local protected store after
        publication proves that presentation depends only on the replicated
        content-addressed blob, not on a live workstation path.
        """
        with tempfile.TemporaryDirectory() as tmp:
            paths, ids = _fixture(tmp)
            fake = FakeIngest(Path(tmp) / "receiver").start()
            try:
                outcome = _publish(paths, fake)
                shutil.rmtree(paths.artifact_store)
                (paths.lab_artifacts / "EXP-test" / "result.json").unlink()
                settings = load_settings(
                    paths, host="127.0.0.1", port=0, token=TOKEN,
                    mode="replica", replica_root=str(fake.root),
                    log_requests=False)
                with _serve(settings) as base:
                    status, body = _json(base, "/artifacts")
                    self.assertEqual(status, 200)
                    item = next(i for i in body["items"]
                                if i["id"] == ids["artifact"])
                    self.assertTrue(item["retrievable"], item)
                    self.assertEqual(item["file"]["content_type"],
                                     "application/json; charset=utf-8")
                    status, content = _bytes(
                        base, f"/artifacts/{ids['artifact']}/content")
                    self.assertEqual(status, 200)
                    self.assertEqual(content, ARTIFACT_BYTES)
                self.assertTrue(
                    (fake.root / "artifacts" / ids["artifact_sha"]).is_file())
                self.assertEqual(outcome.state, "active")
            finally:
                fake.stop()


@unittest.skipUnless((REPO / "state" / "gochujang.db").exists(),
                     "canonical real database is not present")
class RealDataReplicaTests(unittest.TestCase):
    def test_real_generation_serves_the_contract(self) -> None:
        real = Paths(REPO)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replica"
            build = Path(tmp) / "build"
            result = build_snapshot(
                real,
                artifact_roots=(real.lab_artifacts, real.lab_experiments,
                                real.lab_theories, real.lab_notes),
                status_stale_seconds=900, build_dir=build)
            manifest = build_manifest(
                result, source_id="src-" + "c" * 32, sequence=1,
                source_version="0.1.0")
            generation = root / "generations" / manifest["generation_id"]
            generation.mkdir(parents=True)
            os.replace(build / "snapshot", generation / "snapshot")
            os.replace(build / "status", generation / "status")
            (generation / "manifest.json").write_text(json.dumps(manifest))
            (root / "artifacts").mkdir()
            now = util.now_iso()
            (root / "current.json").write_text(json.dumps({
                "generation_id": manifest["generation_id"],
                "sequence": 1, "source_id": manifest["source_id"],
                "schema_version": SCHEMA_VERSION,
                "snapshot_created_at": manifest["created_at"],
                "activated_at": now, "received_at": now,
                "artifact_count": manifest["counts"]["artifacts"],
            }))
            settings = load_settings(
                real, host="127.0.0.1", port=0, token=TOKEN, mode="replica",
                replica_root=str(root), log_requests=False)
            with _serve(settings) as base:
                status, health = _json(base, "/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["mode"], "replica")
                status, current = _json(base, "/current")
                self.assertEqual(status, 200)
                # ``counts`` in a manifest is the raw row total (used for
                # receiver integrity); the Observatory-facing research view is
                # ``counts_scope.research``.  The canonical record contains a
                # scripted mock session, so the two must not be conflated.
                live_count = manifest["counts_scope"]["research"]["sessions"]
                self.assertEqual(current["counts"]["sessions"], live_count)
                # ``/sessions`` is the provenance ledger: it includes the
                # scripted session that the research counts exclude.  The
                # research view is selected explicitly.
                status, sessions = _json(base, "/sessions?limit=500")
                self.assertEqual(sessions["pagination"]["total"],
                                 manifest["counts"]["sessions"])
                self.assertTrue(all(not item.get("pid")
                                    for item in sessions["items"]))
                status, research_sessions = _json(
                    base, "/sessions?limit=500&provenance=real")
                self.assertEqual(research_sessions["pagination"]["total"],
                                 live_count)
                serialized = json.dumps(health) + json.dumps(current)
                self.assertNotIn("/home/", serialized)
                status, sync = _json(base, "/sync")
                self.assertEqual(sync["generation_id"],
                                 manifest["generation_id"])


if __name__ == "__main__":
    unittest.main()
