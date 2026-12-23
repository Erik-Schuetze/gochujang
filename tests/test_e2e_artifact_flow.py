from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import util
from gochujang.api.config import load_settings
from gochujang.api.server import create_server
from gochujang.artifact_curation import curate_pending_artifacts
from gochujang.artifact_store import ArtifactStore
from gochujang.config import load as load_config
from gochujang.db import Store
from gochujang.sync.config import load_publish_settings
from gochujang.sync.publisher import Publisher
from gochujang.tools import SessionTools
from gochujang.worlds import WorldRegistry
from fake_ingest import TOKEN, FakeIngest


class FakeCurator:
    def __init__(self, artifact_id: str, sha256: str):
        self.artifact_id = artifact_id
        self.sha256 = sha256
        self.calls = 0

    def describe(self):
        return {"kind": "test", "model": "e2e-curator"}

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        body = json.dumps({
            "artifact_id": self.artifact_id,
            "sha256": self.sha256,
            "recommendation": "eligible",
            "reason": "ordinary source code, safe for public exhibition",
            "exhibition": "feature",
        })
        return type("Result", (), {"content": body})()


@unittest.skipUnless((Path(__file__).resolve().parents[1] / "bin" / "gochujang").exists(),
                     "gochujang launcher is not present")
class EndToEndArtifactFlowTests(unittest.TestCase):
    def test_model_file_to_offline_browser_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            cfg = load_config(paths)
            store = Store(paths)
            store.migrate()
            session = store.create_session(
                mode="open", trigger="cli", config_json="{}",
                model_meta_json=util.dumps({"kind": "llama"}),
                budget_json="{}")
            store.close()

            tools = SessionTools(
                paths=paths, cfg=cfg, store=Store(paths),
                registry=WorldRegistry({}), session_id=session, budgets={})
            try:
                payload = b"print('hello from the lab')\n"
                written = tools.dispatch("fs_write", {
                    "path": "artifacts/flow/hello.py",
                    "content": payload.decode()})
            finally:
                tools.store.close()
            self.assertNotIn("error", written, written)
            self.assertTrue(written["artifact_auto_registered"])
            artifact_id = written["artifact_id"]
            digest = util.sha256_bytes(payload)
            store = Store(paths)
            try:
                row = store.one(
                    "SELECT hash, size FROM artifacts WHERE id=?",
                    (artifact_id,))
            finally:
                store.close()
            self.assertEqual(row["hash"], digest)
            self.assertEqual(row["size"], len(payload))
            self.assertTrue(ArtifactStore(
                paths.artifact_store).verify_blob(digest, len(payload)))

            # Between-session curatorial judgment uses only the isolated
            # artifact context.
            curator = FakeCurator(artifact_id, digest)
            report = curate_pending_artifacts(paths, cfg, backend=curator)
            self.assertEqual(report["eligible"], 1, report)
            self.assertEqual(curator.calls, 1)

            fake = FakeIngest(Path(tmp) / "receiver").start()
            try:
                settings = load_publish_settings(
                    paths, cfg, url=fake.base_url(), token=TOKEN,
                    attempts=1, timeout_s=5,
                    env_file=str(paths.root / "no-publish.env"))
                outcome = Publisher(paths, settings).publish()
                self.assertTrue(outcome.ok, outcome.as_dict())
                manifest = json.loads((fake.generation_dir(
                    outcome.generation_id) / "manifest.json").read_text())
                entry = next(item for item in manifest["artifacts"]
                             if item["id"] == artifact_id)
                self.assertEqual(entry["sha256"], digest)
                self.assertEqual(entry["size"], len(payload))

                # Take the workstation out of the picture: remove the mutable
                # working file and the local protected store.  The replica has
                # only the published generation and its content-addressed blob.
                shutil.rmtree(paths.artifact_store)
                (paths.lab / "artifacts" / "flow" / "hello.py").unlink()

                replica_settings = load_settings(
                    paths, host="127.0.0.1", port=0, token=TOKEN,
                    mode="replica", replica_root=str(fake.root),
                    log_requests=False)
                base, thread, server = self._serve(replica_settings)
                try:
                    status, body = self._json(base, "/artifacts")
                    self.assertEqual(status, 200)
                    item = next(i for i in body["items"]
                                if i["id"] == artifact_id)
                    self.assertTrue(item["retrievable"], item)
                    self.assertTrue(item["file"]["retrievable"])
                    status, content = self._bytes(
                        base, f"/artifacts/{artifact_id}/content")
                    self.assertEqual(status, 200)
                    self.assertEqual(content, payload)
                    status, headers, content = self._request(
                        base, f"/artifacts/{artifact_id}/content")
                    self.assertEqual(status, 200)
                    self.assertEqual(headers["Content-Type"],
                                     "text/x-python; charset=utf-8")
                    self.assertTrue(headers["Content-Disposition"]
                                    .startswith("inline"))
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(5)
            finally:
                fake.stop()

    def _serve(self, settings):
        server = create_server(settings)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return f"http://127.0.0.1:{server.server_address[1]}/v1", thread, server

    def _request(self, base: str, path: str):
        request = urllib.request.Request(
            base + path, headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers), exc.read()
            finally:
                exc.close()

    def _json(self, base: str, path: str):
        status, _headers, body = self._request(base, path)
        return status, json.loads(body)

    def _bytes(self, base: str, path: str):
        status, _headers, body = self._request(base, path)
        return status, body


if __name__ == "__main__":
    unittest.main()
