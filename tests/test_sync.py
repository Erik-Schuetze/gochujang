from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import urllib.parse
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochujang import util
from gochujang.artifact_curation import CurationStore
from gochujang.artifact_store import ArtifactStore
from gochujang.config import load as load_config
from gochujang.db import Store
from gochujang.status import append_feed, write_status
from gochujang.sync import PROTOCOL_VERSION
from gochujang.sync.canonical import (canonical_bytes, canonical_text,
                                  generation_id, seal, verify)
from gochujang.sync.config import (PublishConfigError, load_publish_settings,
                               parse_env_file)
from gochujang.sync.manifest import build_manifest
from gochujang.sync.publisher import Publisher, local_status
from gochujang.sync.snapshot import (FOREIGN_KEY_TABLES, SanitizationError,
                                 SnapshotError, build_snapshot,
                                 resolve_artifact, scan_manifest)
from gochujang.sync.state import (load_pending, load_state, load_uploaded,
                              publish_root)
from fake_ingest import TOKEN, FakeIngest, make_cert

ARTIFACT_BYTES = b'{"mae": 0.01}\n'


def _fixture(tmp: str):
    paths = make_paths(tmp)
    store = Store(paths)
    store.migrate()
    session = store.create_session(
        mode="open", trigger="cli",
        config_json=util.dumps({"mode": "open",
                                "model": {"path": "/home/alice/model.gguf"}}),
        model_meta_json=util.dumps({
            "kind": "llama", "host": "127.0.0.1", "port": 8083,
            "model": "qwen3.8-27b", "stream": True, "secret_extra": "drop-me"}),
        budget_json="{}", pid=4242, prompt_sha256="p" * 64,
        config_sha256="c" * 64, git_commit="abc1234",
        server_json={"host": "127.0.0.1", "port": 8083,
                     "api_token": "server-secret",
                     "binary": "/home/alice/bin/llama-server"},
        overrides_json={"temperature": 0.2, "password": "override-secret",
                        "model_path": "/home/alice/model.gguf"})
    store.update_session(session, ended_at=util.now_iso(), status="finished")
    obs = store.add_observation(
        session_id=session, world="synthetic", action="probe",
        action_json={"x": 0.0}, content="probe(0,0) -> y1=0.1",
        features={"y1": 0.1}, trust="harness", source="synthetic:seed=1",
        requested_url="https://example.com/seed",
        final_url="https://www.example.com/seed.pdf",
        retrieved_at=util.now_iso(), http_status=200,
        content_type="application/pdf", raw_sha256="b" * 64,
        provenance={"engine": "searxng", "cache_hit": True, "pdf": True,
                    "token": "provenance-secret",
                    "download_path": "/home/alice/cache/seed.pdf"})
    store.add_observation_sources(obs, [
        {"rank": 1, "url": "https://example.com/seed",
         "title": "Seed paper", "snippet": "abstract", "engine": "searxng",
         "retrieved_at": util.now_iso()},
        {"rank": 2, "url": "https://docs.example.org/notes",
         "title": "Notes", "engine": "searxng"},
    ])
    # A historical row that predates schema v2: new fields stay null.
    legacy = store.add_observation(
        session_id=session, world="local", action="probe",
        action_json={}, content="legacy observation", features={},
        trust="harness", source="local:legacy")
    question = store.add_question(
        session_id=session, text="Is the output linear?",
        kind="formal", scope="synthetic", measurable_outcome="residual",
        falsification="residual > 0.2", required_evidence="grid",
        origin={"observation_ids": [obs]})
    store.park_question(question, note="waiting for a second run")
    store.conclude_question(question, note="linear within tolerance",
                            observation_ids=[obs])
    note = store.add_note(session_id=session, text="a research note",
                          observation_ids=[obs])

    step_id = store.next_step(session, "action", "world_observe", "completed", {})
    artifact_path = paths.lab_artifacts / "EXP-test" / "result.json"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(ARTIFACT_BYTES)
    artifact_store = ArtifactStore(paths.artifact_store)
    stored = artifact_store.put(artifact_path)
    artifact = store.add_artifact(
        session_id=session, name="result.json",
        path=str(artifact_path.relative_to(paths.root)),
        hash=stored.sha256, size=stored.size,
        kind="experiment_output", manifest={"experiment_id": "EXP-test"},
        content_type="application/json", step_id=step_id,
        source="experiment:EXP-test")
    curation = CurationStore(paths.artifact_curation,
                             paths.locks / "artifact-curation.lock")
    curation.set_decision(artifact, stored.sha256, stored.size,
                          recommendation="eligible",
                          reason="fixture source artifact")
    # A released registration whose protected bytes are absent: it must appear
    # explicitly as missing rather than silently substituting anything.
    missing_sha = "1" * 64
    missing = store.add_artifact(
        session_id=session, name="missing.json",
        path="lab/artifacts/EXP-test/missing.json", hash=missing_sha, size=1)
    curation.set_decision(missing, missing_sha, 1,
                          recommendation="eligible",
                          reason="fixture exercises missing-blob withholding")
    # Inside the repository but outside the artifact roots.
    outside_file = paths.lab_out / "secret.txt"
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_file.write_text("not an artifact")
    outside = store.add_artifact(
        session_id=session, name="secret.txt",
        path=str(outside_file.relative_to(paths.root)), hash=None, size=None)
    # Symlink under an allowed root.
    link = paths.lab_artifacts / "evil-link"
    symlink = None
    try:
        link.symlink_to("/etc/passwd")
        symlink = store.add_artifact(
            session_id=session, name="evil-link",
            path="lab/artifacts/evil-link", hash=None, size=None)
    except OSError:
        pass

    status = {
        "generated_at": util.now_iso(),
        "state": "finished",
        "session": {"id": session, "status": "finished", "mode": "open"},
        "model": {
            "owned": True, "pid": 999, "port": 8083,
            "provenance": {
                "binary": "/home/alice/bin/llama-server",
                "argv_hash": "abc",
                "model": {"path": "/home/alice/model.gguf", "size": 10},
                "template": {"path": "/home/alice/template.jinja"},
            },
        },
        "counts": {"sessions": 1},
        "token": "should-not-leak",
    }
    util.atomic_write(paths.status_json, json.dumps(status, indent=2), mode=0o600)
    store.close()
    return paths, {
        "session": session, "note": note, "artifact": artifact,
        "missing": missing, "outside": outside, "symlink": symlink,
        "question": question, "legacy": legacy, "step_id": step_id,
    }


def _settings(paths, fake, *, attempts: int = 1, timeout_s: float = 5.0,
              url: str | None = None, connect_addr: str | None = None):
    cfg = load_config(paths)
    return load_publish_settings(
        paths, cfg, url=url or fake.base_url(), token=TOKEN,
        connect_addr=connect_addr, attempts=attempts, timeout_s=timeout_s,
        env_file=str(Path(paths.root) / "no-publish.env"))


class CanonicalTests(unittest.TestCase):
    def test_canonical_and_identity(self) -> None:
        manifest = {"sequence": 42, "source_id": "src-" + "a" * 32,
                    "format": "gochujang-research-snapshot",
                    "format_version": 1, "protocol_version": PROTOCOL_VERSION}
        text = canonical_text(manifest)
        self.assertEqual(text, '{"format":"gochujang-research-snapshot",'
                               '"format_version":1,"protocol_version":1,'
                               '"sequence":42,"source_id":"src-' + "a" * 32 + '"}')
        sealed = seal(manifest)
        self.assertTrue(sealed["generation_id"].startswith("g-0000000042-"))
        self.assertEqual(len(sealed["manifest_sha256"]), 64)
        ok, digest, gid = verify(sealed)
        self.assertTrue(ok)
        self.assertEqual(digest, sealed["manifest_sha256"])
        self.assertEqual(gid, sealed["generation_id"])
        tampered = dict(sealed)
        tampered["sequence"] = 43
        self.assertFalse(verify(tampered)[0])

    def test_canonical_is_stable_for_unicode(self) -> None:
        a = canonical_bytes({"b": "café", "a": 1})
        b = canonical_bytes({"a": 1, "b": "café"})
        self.assertEqual(a, b)
        self.assertNotIn(b" ", a)


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths, self.ids = _fixture(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _build(self, name: str = "build"):
        build = Path(self.tmp.name) / name
        return build_snapshot(
            self.paths,
            artifact_roots=(self.paths.lab_artifacts,
                            self.paths.lab_experiments,
                            self.paths.lab_theories,
                            self.paths.lab_notes),
            status_stale_seconds=900, build_dir=build)

    def _build_aborts_with_note(self, text: str, name: str) -> None:
        """Prove a real publication build rejects ``text`` as a note.

        A fresh fixture per case keeps earlier (intentionally leaking) notes
        from masking whether this specific value is detected.
        """
        with tempfile.TemporaryDirectory() as tmp:
            paths, ids = _fixture(tmp)
            store = Store(paths)
            store.migrate()
            store.add_note(session_id=ids["session"], text=text)
            store.close()
            with self.assertRaises(SanitizationError):
                build_snapshot(
                    paths,
                    artifact_roots=(paths.lab_artifacts,
                                    paths.lab_experiments,
                                    paths.lab_theories,
                                    paths.lab_notes),
                    status_stale_seconds=900,
                    build_dir=Path(tmp) / name)

    def test_sanitizes_pid_model_meta_and_status(self) -> None:
        result = self._build()
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT pid, model_meta_json FROM sessions").fetchone()
            self.assertIsNone(row["pid"])
            meta = json.loads(row["model_meta_json"])
            self.assertEqual(set(meta), {"kind", "model", "stream"})
            self.assertNotIn("host", meta)
            self.assertNotIn("port", meta)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0],
                             "delete")
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0],
                             "ok")
        finally:
            conn.close()
        status = json.loads(result.status_path.read_text())
        self.assertEqual(status["stale_after_seconds"], 900)
        self.assertEqual(status["state"], "finished")
        self.assertNotIn("pid", status["model"])
        self.assertNotIn("owned", status["model"])
        self.assertNotIn("token", status)
        serialized = json.dumps(status)
        self.assertNotIn("/home/", serialized)
        self.assertNotIn("should-not-leak", serialized)
        raw = result.db_path.read_bytes()
        for marker in (b"/home/", b"/Users/", b"api.token", b"PRIVATE KEY"):
            self.assertNotIn(marker, raw)
        self.assertNotIn(b"/home/", result.status_path.read_bytes())

    def test_schema_v2_data_and_sanitization_roundtrip(self) -> None:
        result = self._build("v2")
        self.assertTrue(result.foreign_keys_ok)
        self.assertEqual(result.foreign_key_violations, ())
        self.assertEqual(result.counts["observation_sources"], 2)
        self.assertEqual(result.counts["question_events"], 2)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            session = conn.execute(
                "SELECT prompt_sha256,config_sha256,git_commit,server_json,"
                "overrides_json,pid FROM sessions").fetchone()
            self.assertEqual(session["prompt_sha256"], "p" * 64)
            self.assertEqual(session["config_sha256"], "c" * 64)
            self.assertEqual(session["git_commit"], "abc1234")
            self.assertIsNone(session["pid"])
            server = json.loads(session["server_json"])
            self.assertNotIn("api_token", server)
            self.assertEqual(server["binary"], "llama-server")
            overrides = json.loads(session["overrides_json"])
            self.assertNotIn("password", overrides)
            self.assertEqual(overrides["model_path"], "model.gguf")
            self.assertEqual(overrides["temperature"], 0.2)

            observation = conn.execute(
                "SELECT requested_url,final_url,retrieved_at,http_status,"
                "content_type,raw_sha256,provenance_json FROM observations "
                "WHERE id=?", (self.ids["legacy"],)).fetchone()
            self.assertIsNone(observation["requested_url"])
            self.assertIsNone(observation["final_url"])
            self.assertIsNone(observation["http_status"])
            self.assertIsNone(observation["provenance_json"])
            observation = conn.execute(
                "SELECT requested_url,final_url,http_status,content_type,"
                "raw_sha256,provenance_json FROM observations "
                "WHERE source='synthetic:seed=1'").fetchone()
            self.assertIsNotNone(observation)
            self.assertEqual(observation["requested_url"],
                             "https://example.com/seed")
            self.assertEqual(observation["final_url"],
                             "https://www.example.com/seed.pdf")
            self.assertEqual(observation["http_status"], 200)
            self.assertEqual(observation["content_type"], "application/pdf")
            self.assertEqual(observation["raw_sha256"], "b" * 64)
            provenance = json.loads(observation["provenance_json"])
            self.assertTrue(provenance["cache_hit"])
            self.assertEqual(provenance["engine"], "searxng")
            self.assertNotIn("token", provenance)
            self.assertEqual(provenance["download_path"], "seed.pdf")

            sources = conn.execute(
                "SELECT rank,url,title,engine FROM observation_sources "
                "ORDER BY rank").fetchall()
            self.assertEqual([row["rank"] for row in sources], [1, 2])
            self.assertEqual(sources[0]["url"], "https://example.com/seed")
            events = conn.execute(
                "SELECT event,from_status,to_status,note,evidence_json "
                "FROM question_events ORDER BY created_at, rowid").fetchall()
            self.assertEqual([row["event"] for row in events],
                             ["park", "conclude"])
            self.assertEqual(events[1]["to_status"], "concluded")
            evidence = json.loads(events[1]["evidence_json"])
            self.assertEqual(len(evidence["observation_ids"]), 1)
            artifact = conn.execute(
                "SELECT content_type,step_id,source FROM artifacts WHERE id=?",
                (self.ids["artifact"],)).fetchone()
            self.assertEqual(artifact["content_type"], "application/json")
            self.assertEqual(artifact["step_id"], self.ids["step_id"])
            self.assertEqual(artifact["source"], "experiment:EXP-test")
        finally:
            conn.close()
        raw = result.db_path.read_bytes()
        for marker in (b"server-secret", b"override-secret",
                       b"provenance-secret", b"/home/"):
            self.assertNotIn(marker, raw)

    def test_dangling_foreign_key_aborts_snapshot(self) -> None:
        conn = sqlite3.connect(self.paths.db)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO observation_sources(observation_id,rank,url,"
                "created_at) VALUES (?,?,?,?)",
                ("OBS-does-not-exist", 1, "https://example.com/orphan",
                 util.now_iso()))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(SnapshotError) as caught:
            self._build("fk")
        self.assertIn("foreign-key", str(caught.exception))
        self.assertIn("observation_sources", str(caught.exception))

    def test_foreign_key_tables_match_snapshot_contract(self) -> None:
        self.assertEqual(set(FOREIGN_KEY_TABLES),
                         {"observation_sources", "question_events"})

    def test_denylist_aborts_with_precise_location(self) -> None:
        store = Store(self.paths)
        store.migrate()
        store.add_note(session_id=self.ids["session"],
                       text="leaked host path /home/alice/private")
        store.close()
        with self.assertRaises(SanitizationError) as caught:
            self._build("leak")
        hits = caught.exception.hits
        self.assertTrue(any("notes.text" in hit["location"] for hit in hits),
                        msg=json.dumps(hits))

    def test_plain_token_word_in_parser_output_is_not_a_secret(self) -> None:
        self.assertFalse(scan_manifest({"value": "?? token: D2F\nbar 1: MISMATCH\n"}))
        self.assertTrue(scan_manifest({"value": "token=AbCd1234"}))

    def test_credential_forms_are_detected(self) -> None:
        forms = (
            "sk-proj-AbCdEf1234567890",
            "sk-ant-api03-AbCdEf1234567890",
            "gsk_AbCdEf1234567890abcd",
            "hf_AbCdEf1234567890abcd",
            "api_key=AbCd1234",
            "api_key: AbCd1234",
            '"api_key": "AbCd1234"',
            "token=AbCd1234",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==",
            "Authorization: Bearer abc123def456",
            "Bearer abc123def4567890",
            "https://user:hunter2@example.com/resource",
            "https://example.com/?token=AbCd1234",
            "https://example.com/?api_key=AbCd1234&x=1",
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            "AKIAABCDEFGHIJKLMNOP",
            "ghp_abcdefghijklmnopqrst",
            "xoxb-1234567890-abcdefghij",
            "AIza" + "a" * 35,
            "glpat-abcdefghijklmnopqrst",
            "npm_abcdefghijklmnopqrst",
            "pypi-AbCdEf1234567890abcd",
            "sk_live_abcdefghijklmnop",
        )
        for form in forms:
            with self.subTest(form=form):
                self.assertTrue(scan_manifest({"value": form}),
                                msg=f"not detected: {form}")

    def test_percent_and_base64_encoded_secrets_are_detected(self) -> None:
        raw = "api_key=AbCd1234"
        encoded = urllib.parse.quote(raw, safe="")
        self.assertNotEqual(encoded, raw)
        self.assertTrue(scan_manifest({"value": encoded}))
        double = urllib.parse.quote(encoded, safe="")
        self.assertTrue(scan_manifest({"value": double}))
        token = "sk-proj-AbCdEf1234567890"
        for encoder in (base64.b64encode, base64.urlsafe_b64encode):
            blob = encoder(token.encode()).decode()
            with self.subTest(encoder=encoder.__name__):
                self.assertTrue(scan_manifest({"value": blob}))

    def test_host_path_prefixes_are_detected(self) -> None:
        # Every prefix documented in docs/SYNC.md must be enforced by the
        # denylist, not just the scrubber.
        paths = ("/etc/passwd", "/usr/local/lib", "/root/.ssh/id_rsa",
                 "/proc/self/cmdline", "/run/secrets/token",
                 "/tmp/alice-private/run42", "/var/lib/gochujang/secret-state",
                 "/home/alice/private-notes",
                 "/opt/private/weights.gguf", "/srv/gochujang/state.db",
                 "/mnt/scratch/evidence.txt", "/data/private/notes",
                 r"C:\Users\alice\secret.txt",
                 r"D:\Research\private\notes.txt",
                 r"E:/work/private/data.bin")
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(scan_manifest({"value": path}),
                                msg=f"not detected: {path}")

    def test_host_prefix_denylist_ignores_url_paths(self) -> None:
        # Search-result URLs routinely put host-looking absolute paths in the
        # path or query.  Broad host prefixes stay URL-scoped as long as the
        # location is not one of the high-confidence leaks below.
        for url in ("https://example.com/tmp/results",
                    "https://example.com/data/paper.pdf",
                    "https://example.com/opt/lookalike",
                    "https://example.com/path?file=/tmp/x",
                    "https://example.com/path?file=/opt/foo",
                    "https://example.com/path?file=/srv/data",
                    "https://example.com/path?next=/home",
                    "https://example.com/home/",
                    "https://example.com/?q=C:%5CUsers%5Calice",
                    r"https://example.com/?q=C:\Users\alice"):
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")
        # A real host path outside the URL is still a leak, including one that
        # follows a JSON-escaped newline in the serialized payload.
        for value in ("see https://example.com/home/alice and /home/alice",
                      "https://example.com/x\n/home/alice"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_high_confidence_url_paths_abort(self) -> None:
        # These specific locations are high-confidence host-path leaks and
        # abort even inside URL path/query text.  ``/home/<user>`` and
        # ``/Users/<user>`` require a user segment: a bare directory reference
        # such as ``?next=/home`` or ``/home/`` still publishes.
        for url in ("https://example.com/x/etc/passwd",
                    "https://example.com/x/etc/shadow",
                    "https://example.com/x/etc/hosts",
                    "https://example.com/x/etc/group",
                    "https://example.com/home/alice",
                    "https://example.com/home/alice/private",
                    "https://example.com/Users/alice",
                    "https://example.com/Users/alice/secret",
                    "https://example.com/root/.ssh/id_rsa",
                    "https://example.com/proc/self/cmdline",
                    "https://example.com/proc/1234/status",
                    "https://example.com/run/secrets/token",
                    "https://example.com/var/lib/gochujang/state.db",
                    "https://example.com/x?file=/etc/passwd",
                    "https://example.com/x?file=/var/lib/foo",
                    "https://example.com/x?path=/Users/alice",
                    "https://example.com/x?next=/home/alice",
                    "see https://example.com/home/alice for details"):
            with self.subTest(url=url):
                self.assertTrue(scan_manifest({"value": url}),
                                msg=f"not detected: {url}")

    def test_high_confidence_url_path_aborts_a_real_build(self) -> None:
        for index, url in enumerate(("https://example.com/x/etc/passwd",
                                     "https://example.com/home/alice",
                                     "https://example.com/Users/alice/secret",
                                     "https://example.com/x?file=/var/lib/foo")):
            with self.subTest(url=url):
                self._build_aborts_with_note(f"source: {url}", f"hc-{index}")

    def test_ordinary_url_punctuation_still_publishes(self) -> None:
        # High-confidence classification must not disturb normal research URLs.
        for url in ("https://en.wikipedia.org/wiki/Foo_(bar)",
                    "https://en.wikipedia.org/wiki/Foo,_bar?file=/tmp/x",
                    "https://example.com/path?file=/tmp/x",
                    "https://example.com/etc/passwords",
                    "https://example.com/etc/hostname",
                    "https://example.com/homepage/alice"):
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")

    def test_url_punctuation_does_not_hide_host_paths(self) -> None:
        # Punctuation that is not URL text may separate a URL from a real host
        # path.  The URL span must not swallow the path across the delimiter.
        delimiters = (")", ",", ";", "|", "]", "}", '"', "'", ">",
                      "\xa0", "\u2003", "%29", "%C2%A0", "%A0", "%85",
                      "%20")
        paths = ("/home/alice/private", "/Users/alice/secret", "/etc/passwd")
        for delimiter in delimiters:
            for path in paths:
                value = f"https://example.com/x{delimiter}{path}"
                with self.subTest(delimiter=delimiter, path=path):
                    self.assertTrue(scan_manifest({"value": value}),
                                    msg=f"not detected: {value!r}")
        # A literal newline is JSON-escaped to ``\n`` in the canonical manifest,
        # so it is covered here with the unconditional home/user prefixes.
        for path in ("/home/alice/private", "/Users/alice/secret"):
            value = f"https://example.com/x\n{path}"
            with self.subTest(delimiter="\\n", path=path):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_unmatched_url_bracket_does_not_hide_host_paths(self) -> None:
        # An opener with no matching closer makes the URL boundary ambiguous;
        # prefer flagging the following host path over publishing it.
        for value in ("https://example.com/x(/home/alice",
                      "https://example.com/x[/Users/alice",
                      "https://example.com/x{/etc/passwd"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_balanced_url_brackets_still_publish(self) -> None:
        # Parenthesised path components are common (for example Wikipedia).
        # A direct query/fragment continuation after the balanced closer is
        # still URL-scoped.
        for url in ("https://en.wikipedia.org/wiki/Foo_(bar)",
                    "https://en.wikipedia.org/wiki/Foo_(bar)?file=/tmp/x",
                    "https://example.com/a[b]",
                    "https://example.com/a{b}",
                    "https://example.com/a[b]?file=/tmp/x",
                    "https://example.com/a{b}?file=/tmp/x",
                    "https://example.com/search?q=Foo_(bar)&file=/tmp/x",
                    "https://example.com/search?q=a[b]&file=/tmp/x",
                    "see https://en.wikipedia.org/wiki/Foo_(bar) for details"):
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")

    def test_balanced_url_brackets_do_not_hide_following_host_paths(self) -> None:
        # Text after a balanced closer is scanned: a path merely following the
        # bracket is not part of the URL.
        for value in ("https://example.com/Foo_(bar)/etc/passwd",
                      "https://example.com/Foo_(bar)/home/alice",
                      "https://example.com/wiki/File_(data)/home/alice",
                      "https://example.com/a[b]/tmp/x",
                      "https://example.com/a{b}/var/log",
                      "https://example.com/Foo_(bar)/etc/passwd?x=1",
                      "https://example.com/Foo_(bar)/Users/alice"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_unicode_url_paths_still_publish(self) -> None:
        # A non-ASCII path must not be mistaken for a span-ending whitespace
        # byte; otherwise a query value after it would be flagged.
        for url in ("https://example.com/café/naïve?file=/tmp/x",
                    "https://example.com/†?file=/tmp/x",
                    "https://example.com/日本語?file=/tmp/x",
                    "https://example.com/русский?file=/tmp/x"):
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")

    def test_url_separator_matrix_does_not_hide_host_paths(self) -> None:
        # Every Unicode whitespace (str.isspace), zero-width/format character
        # and C0/C1 control must terminate the URL span.  The table is not
        # exhaustive on purpose: the implementation decodes UTF-8 code points.
        separators = {
            "u1680": "\u1680", "u2028": "\u2028", "u2029": "\u2029",
            "u2000": "\u2000", "u202f": "\u202f", "u205f": "\u205f",
            "u3000": "\u3000", "u00a0": "\u00a0", "u0085": "\u0085",
            "u200b": "\u200b", "u200c": "\u200c", "u200d": "\u200d",
            "ufeff": "\ufeff", "del": "\x7f",
            "c0-01": "\x01", "c0-07": "\x07", "c0-0b": "\x0b",
            "c0-1b": "\x1b", "c0-1f": "\x1f",
            "c1-80": "\x80", "c1-9b": "\x9b", "c1-9f": "\x9f",
        }
        for label, separator in separators.items():
            for path in ("/home/alice", "/etc/passwd"):
                value = f"https://example.com/x{separator}{path}"
                with self.subTest(separator=label, path=path):
                    self.assertTrue(scan_manifest({"value": value}),
                                    msg=f"not detected: {label} {path}")

    def test_url_separator_matrix_aborts_a_real_build(self) -> None:
        # Same matrix through a real snapshot build: the DB row scan must see
        # the host path after the separator, not just the manifest scan.
        separators = {
            "u1680": "\u1680", "u2028": "\u2028", "u2029": "\u2029",
            "u2000": "\u2000", "u202f": "\u202f", "u205f": "\u205f",
            "u3000": "\u3000", "u00a0": "\u00a0", "u0085": "\u0085",
            "u200b": "\u200b", "u200c": "\u200c", "u200d": "\u200d",
            "ufeff": "\ufeff", "del": "\x7f",
            "c0-01": "\x01", "c0-07": "\x07", "c0-0b": "\x0b",
            "c0-1b": "\x1b", "c0-1f": "\x1f",
            "c1-80": "\x80", "c1-9b": "\x9b", "c1-9f": "\x9f",
        }
        for label, separator in separators.items():
            with self.subTest(separator=label):
                self._build_aborts_with_note(
                    f"https://example.com/x{separator}/home/alice",
                    f"separator-{label}")

    # Every Unicode format character named in the round-6 re-review, plus the
    # variation-selector ranges.  They are invisible URL modifiers that must
    # terminate a span instead of hiding a following host path.
    _FORMAT_SEPARATORS = {
        "u00ad": "\u00ad", "u061c": "\u061c", "u180e": "\u180e",
        "u200e": "\u200e", "u200f": "\u200f",
        "u202a": "\u202a", "u202b": "\u202b", "u202c": "\u202c",
        "u202d": "\u202d", "u202e": "\u202e",
        "u2060": "\u2060", "u2061": "\u2061", "u2062": "\u2062",
        "u2063": "\u2063", "u2064": "\u2064",
        "u2066": "\u2066", "u2067": "\u2067", "u2068": "\u2068",
        "u2069": "\u2069",
        "ufe00": "\ufe00", "ufe0f": "\ufe0f",
        "ue0100": "\U000e0100", "ue01ef": "\U000e01ef",
    }

    @staticmethod
    def _json_escape_char(char: str) -> str:
        code_point = ord(char)
        if code_point <= 0xFFFF:
            return f"\\u{code_point:04x}"
        code_point -= 0x10000
        high = 0xD800 + (code_point >> 10)
        low = 0xDC00 + (code_point & 0x3FF)
        return f"\\u{high:04x}\\u{low:04x}"

    def test_format_character_separators_do_not_hide_host_paths(self) -> None:
        # Use a broad prefix path (not high-confidence) so this test exercises
        # the URL-span terminator, not the always-on host-file patterns.
        for label, separator in self._FORMAT_SEPARATORS.items():
            for path in ("/tmp/alice-private", "/etc/passwd",
                         "/home/alice"):
                value = f"https://example.com/x{separator}{path}"
                with self.subTest(separator=label, path=path):
                    self.assertTrue(scan_manifest({"value": value}),
                                    msg=f"not detected: {label} {path}")

    def test_json_escaped_format_characters_do_not_hide_host_paths(self) -> None:
        for label, separator in self._FORMAT_SEPARATORS.items():
            escaped = self._json_escape_char(separator)
            value = f"https://example.com/x{escaped}/tmp/alice-private"
            with self.subTest(separator=label, escape=escaped):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {label} {escaped}")

    def test_format_character_separators_abort_a_real_build(self) -> None:
        # One real build per code point proves the row-level scanner sees the
        # path after the invisible character, not just the manifest scan.
        for label, separator in self._FORMAT_SEPARATORS.items():
            with self.subTest(separator=label):
                self._build_aborts_with_note(
                    f"https://example.com/x{separator}/tmp/alice-private",
                    f"format-{label}")

    def test_json_escaped_format_characters_abort_a_real_build(self) -> None:
        for label, separator in self._FORMAT_SEPARATORS.items():
            escaped = self._json_escape_char(separator)
            with self.subTest(separator=label):
                self._build_aborts_with_note(
                    f"https://example.com/x{escaped}/tmp/alice-private",
                    f"format-escaped-{label}")

    @staticmethod
    def _nested_escape(base: str, depth: int) -> str:
        """Nest ``base`` through ``depth`` levels of JSON escaping."""
        text = base
        for _ in range(depth - 1):
            text = text.replace("\\", "\\\\")
        return text

    def test_json_escape_depths_do_not_hide_host_paths(self) -> None:
        # Depth 1 is ``\n``; each further level escapes the preceding
        # backslashes.  Use non-high-confidence prefixes so the assertion
        # depends on escape expansion and span termination, not the
        # always-on host-file patterns.
        for base_label, base in (("newline", "\n"), ("tab", "\t"),
                                 ("carriage-return", "\r"),
                                 ("unicode-newline", "\\u000a")):
            for depth in range(1, 13):
                escaped = self._nested_escape(base, depth)
                for path in ("/tmp/alice-private", "/var/log/private"):
                    value = f"https://example.com/x{escaped}{path}"
                    with self.subTest(base=base_label, depth=depth,
                                      path=path):
                        self.assertTrue(scan_manifest({"value": value}),
                                        msg=(f"not detected: {base_label} "
                                             f"depth {depth} {path}"))

    def test_json_escape_depths_abort_a_real_build(self) -> None:
        for depth in range(1, 13):
            escaped = self._nested_escape("\n", depth)
            with self.subTest(depth=depth):
                self._build_aborts_with_note(
                    f"https://example.com/x{escaped}/tmp/alice-private",
                    f"depth-{depth}")

    def test_residual_escape_sequences_act_as_delimiters(self) -> None:
        # Past the bounded fixpoint, or for non-JSON ``\xNN`` escapes, the
        # normalized scan copy treats the escape as whitespace so the path is
        # still seen.
        deep = self._nested_escape("\n", 20)
        for value in (f"https://example.com/x{deep}/tmp/alice-private",
                      r"https://example.com/x\x0a/tmp/alice-private"):
            with self.subTest(value=value[:40]):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value[:80]!r}")

    def test_visible_unicode_url_paths_still_publish(self) -> None:
        # Only invisible/separator categories terminate a span.  Visible
        # letters, numbers, punctuation, symbols and non-variation marks are
        # valid URL path code points and must not be truncated.
        for url in ("https://example.com/café/naïve?file=/tmp/x",
                    "https://example.com/日本語?file=/tmp/x",
                    "https://example.com/русский?file=/tmp/x",
                    "https://example.com/emoji/😀?file=/tmp/x",
                    "https://example.com/combining/é?file=/tmp/x",
                    "https://example.com/symbol/†§¶?file=/tmp/x"):
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")

    # ------------------------------------------------------ round 7: normalization
    # POSIX-equivalent spellings, Unicode usernames and broadened sensitive
    # locations.  Every value must abort, not merely be scrubbed.
    _ROUND7_LEAKS = (
        # Collapsed, ``.`` and ``..`` spellings of high-confidence paths.
        "/etc//passwd", "/etc/./passwd", "/etc/foo/../passwd",
        "/home//alice", "/home/./alice", "/home/x/../alice",
        "/Users//alice", "/Users/./alice", "/Users/x/../alice",
        "/root//.ssh/id_rsa", "/proc//self/cmdline",
        "/run//secrets/token", "/var/lib//gochujang/state.db",
        "/var/log//auth.log",
        # Unicode usernames.
        "/home/álice", "/home/日本語", "/Users/álice", "/Users/Üser",
        # Broadened sensitive surfaces.
        "/etc/passwd-", "/etc/shadow-", "/etc/group-", "/etc/gshadow-",
        "/etc/sudoers", "/etc/ssh/sshd_config", "/etc/hosts",
        "/proc/self", "/proc/self/cmdline", "/proc/self/environ",
        "/proc/1234/status", "/var/log/auth.log",
        # Trailing-dash backup spellings combined with normalization.
        "/etc//passwd-", "/etc/./shadow-",
    )

    def test_round7_leaks_abort_manifest_scan(self) -> None:
        for value in self._ROUND7_LEAKS:
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value}")

    def test_round7_leaks_abort_a_real_build(self) -> None:
        for index, value in enumerate(self._ROUND7_LEAKS):
            with self.subTest(value=value):
                self._build_aborts_with_note(value, f"round7-{index}")

    def test_encoded_normalized_leaks_abort(self) -> None:
        values = []
        for raw in ("/etc//passwd", "/home//álice",
                    "/var/log//auth.log", "/etc/./shadow-"):
            once = urllib.parse.quote(raw, safe="")
            values.append(once)
            values.append(urllib.parse.quote(once, safe=""))  # double-encoded
        # JSON backslash escapes, including ``\/`` and ``\u002f`` for the
        # separators that normalization collapses.
        values += (r"/etc\/\/passwd", r"/home\/\/alice",
                   r"/etc/\u002fpasswd", r"/var\/log\/auth.log",
                   r"/etc\/foo\/..\/passwd")
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")
        for index, value in enumerate(values):
            with self.subTest(real_build=value):
                self._build_aborts_with_note(value, f"round7-enc-{index}")

    def test_round7_false_positive_controls(self) -> None:
        # Ordinary research URLs and benign non-ASCII paths still publish.
        urls = (
            "https://example.com/etc/passwords",
            "https://example.com/etc/hostname",
            "https://example.com/home/",
            "https://example.com/homepage/alice",
            "https://example.com/path?file=/tmp/x",
            "https://example.com/data/paper.pdf",
            "https://example.com/opt/lookalike",
            "https://example.com/path?next=/home",
            "https://example.com/procurement/list",
            "https://example.com/runway/x",
            "https://example.com/variable/lib",
            "https://example.com/a/../b?file=/tmp/x",
            "https://example.com/café/naïve?file=/tmp/x",
            "https://example.com/日本語?file=/tmp/x",
            "https://example.com/emoji/😀?file=/tmp/x",
            "https://example.com/greek/αβγ?file=/tmp/x",
            "https://example.com/?q=C:%5CUsers%5Calice",
            r"https://example.com/?q=C:\Users\alice",
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")
        store = Store(self.paths)
        store.migrate()
        store.add_note(session_id=self.ids["session"],
                       text="sources: " + " ".join(urls))
        store.close()
        result = self._build("round7-fp")
        self.assertEqual(result.integrity, "ok")

    # Standard read-only kernel interfaces are ordinary research text.  Naming
    # one must never abort publication; the model routinely cites these while
    # investigating the local machine.
    _BENIGN_PROC_REFERENCES = (
        "/proc/cpuinfo", "/proc/meminfo", "/proc/loadavg", "/proc/stat",
        "/proc/self/smaps", "/proc/self/smaps_rollup", "/proc/self/status",
        "/proc//cpuinfo", "/proc/foo/../cpuinfo",
        "(see /proc/cpuinfo)", "check /proc/self/smaps for THP",
        "https://example.com/proc/cpuinfo",
    )

    def test_benign_proc_introspection_files_publish(self) -> None:
        for value in self._BENIGN_PROC_REFERENCES:
            with self.subTest(value=value):
                self.assertFalse(scan_manifest({"value": value}),
                                 msg=f"false positive: {value}")
        store = Store(self.paths)
        store.migrate()
        store.add_note(
            session_id=self.ids["session"],
            text=("The box reports cache sizes in /proc/cpuinfo; check "
                  "/proc/self/smaps for huge-page correlation."))
        store.close()
        result = self._build("benign-proc")
        self.assertEqual(result.integrity, "ok")

    def test_process_state_proc_entries_still_abort(self) -> None:
        for value in ("/proc/1234/status", "/proc/self/cmdline",
                      "/proc/self/environ", "/proc/self/fd/3"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value}")

    # Default-ignorable code points that are not Cf/Cc/Zs/Zl/Zp (or that are
    # invisible modifiers in visible categories).  Each must terminate a URL
    # span so a following broad-prefix host path is scanned.
    _DEFAULT_IGNORABLE_SEPARATORS = {
        "u00ad": "\u00ad", "u034f": "\u034f", "u061c": "\u061c",
        "u115f": "\u115f", "u1160": "\u1160",
        "u17b4": "\u17b4", "u17b5": "\u17b5",
        "u180b": "\u180b", "u180c": "\u180c", "u180d": "\u180d",
        "u180e": "\u180e", "u180f": "\u180f",
        "u200b": "\u200b", "u200f": "\u200f",
        "u202a": "\u202a", "u202e": "\u202e",
        "u2060": "\u2060", "u206f": "\u206f",
        "u3164": "\u3164", "ufe00": "\ufe00", "ufe0f": "\ufe0f",
        "ufeff": "\ufeff", "uffa0": "\uffa0",
        "ufff0": "\ufff0", "ufff8": "\ufff8",
        "u1bca0": "\U0001bca0", "u1bca3": "\U0001bca3",
        "u1d173": "\U0001d173", "u1d17a": "\U0001d17a",
        "ue0000": "\U000e0000", "ue0fff": "\U000e0fff",
    }

    def test_default_ignorable_separators_do_not_hide_host_paths(self) -> None:
        # ``/tmp/alice-private`` is a broad (URL-scoped) prefix: only span
        # termination, not a high-confidence pattern, can expose it.  The same
        # separation is checked for a now-high-confidence ``/var/log`` path.
        for label, separator in self._DEFAULT_IGNORABLE_SEPARATORS.items():
            for path in ("/tmp/alice-private", "/var/log/private"):
                value = f"https://example.com/x{separator}{path}"
                with self.subTest(separator=label, path=path):
                    self.assertTrue(scan_manifest({"value": value}),
                                    msg=f"not detected: {label} {path}")

    def test_json_escaped_default_ignorable_separators(self) -> None:
        for label, separator in self._DEFAULT_IGNORABLE_SEPARATORS.items():
            escaped = self._json_escape_char(separator)
            value = f"https://example.com/x{escaped}/tmp/alice-private"
            with self.subTest(separator=label, escape=escaped):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {label} {escaped}")

    def test_default_ignorable_separators_abort_a_real_build(self) -> None:
        for label, separator in self._DEFAULT_IGNORABLE_SEPARATORS.items():
            with self.subTest(separator=label):
                self._build_aborts_with_note(
                    f"https://example.com/x{separator}/tmp/alice-private",
                    f"ignorable-{label}")

    def test_json_escaped_default_ignorable_separators_abort_a_real_build(
            self) -> None:
        for label, separator in self._DEFAULT_IGNORABLE_SEPARATORS.items():
            escaped = self._json_escape_char(separator)
            with self.subTest(separator=label):
                self._build_aborts_with_note(
                    f"https://example.com/x{escaped}/tmp/alice-private",
                    f"ignorable-escaped-{label}")

    def test_json_escaped_host_paths_are_detected_in_manifest(self) -> None:
        # Raw (literal backslash) escapes, as they appear inside a canonical
        # manifest string or a note that stores the escape text itself.
        values = {
            "newline": r"https://example.com/x\n/etc/passwd",
            "tab": r"https://example.com/x\t/var/log",
            "carriage-return": r"https://example.com/x\r/root/x",
            "backspace": r"https://example.com/x\b/usr/local",
            "form-feed": r"https://example.com/x\f/opt/x",
            "unicode-newline": r"https://example.com/x\u000a/etc/passwd",
            "unicode-tab": r"https://example.com/x\u0009/var/log",
            "unicode-space": r"https://example.com/x\u0020/home/alice",
            "windows": r"https://example.com/x\nC:\Users\alice",
            "escaped-quote": r'https://example.com/x\"/home/alice',
            "real-newline": "https://example.com/x\n/etc/passwd",
        }
        for label, value in values.items():
            with self.subTest(escape=label):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {label} {value!r}")

    def test_json_escaped_host_paths_abort_a_real_build(self) -> None:
        values = {
            "newline": r"https://example.com/x\n/etc/passwd",
            "tab": r"https://example.com/x\t/var/log",
            "carriage-return": r"https://example.com/x\r/root/x",
            "backspace": r"https://example.com/x\b/usr/local",
            "form-feed": r"https://example.com/x\f/opt/x",
            "unicode-newline": r"https://example.com/x\u000a/etc/passwd",
            "unicode-tab": r"https://example.com/x\u0009/var/log",
            "unicode-space": r"https://example.com/x\u0020/home/alice",
            "windows": r"https://example.com/x\nC:\Users\alice",
            "escaped-quote": r'https://example.com/x\"/home/alice',
            "real-newline": "https://example.com/x\n/etc/passwd",
        }
        for label, value in values.items():
            with self.subTest(escape=label):
                self._build_aborts_with_note(value, f"json-{label}")

    def test_windows_path_denylist_ignores_json_escapes_and_latex(self) -> None:
        # A drive letter plus separator is not enough: serialized JSON text
        # stores ``d:\n`` for the string ``d:`` followed by a newline escape,
        # and prose/math carries LaTeX-style ``x:\y``.  None of these are
        # Windows paths, so publication must not abort on them.
        false_positives = (
            "d:\\n",
            "f:\\t",
            "t:\\\"",
            "a:\\u1234",
            "x:\\r",
            "x:\\y",
            # A JSON newline escape followed immediately by prose text.
            "linearity in y:\\ny=-1: y1=1.3864",
            # The drive letter itself serialized as a Unicode escape.
            "\\u0043:\\",
        )
        for value in false_positives:
            with self.subTest(value=value):
                self.assertFalse(scan_manifest({"value": value}),
                                 msg=f"false positive: {value!r}")
        store = Store(self.paths)
        store.migrate()
        store.add_note(session_id=self.ids["session"],
                       text="escaped text: " + " ".join(false_positives))
        store.close()
        result = self._build("windows-escapes")
        self.assertEqual(result.integrity, "ok")

    def test_windows_drive_paths_are_still_detected(self) -> None:
        paths = (
            r"C:\Users\alice",
            r"D:\data\file",
            r"C:/Users/alice",
            r"C:\Program Files\tool.exe",
            r"E:/work/private/data.bin",
            r"D:\Research\private\notes.txt",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(scan_manifest({"value": path}),
                                msg=f"not detected: {path!r}")
        self._build_aborts_with_note(
            r"leaked C:\Users\alice\secret.txt", "windows-real-path")

    def test_balanced_bracket_host_path_aborts_a_real_build(self) -> None:
        self._build_aborts_with_note(
            "https://example.com/Foo_(bar)/etc/passwd", "bracket")

    def test_url_query_credentials_abort(self) -> None:
        for value in ("https://example.com/Foo_(bar)?token=AbCd1234",
                      "https://example.com/a[b]?api_key=AbCd1234",
                      "https://example.com/a,b?token=AbCd1234",
                      "https://example.com/x\u2028?token=AbCd1234"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_punctuation_in_url_path_does_not_abort(self) -> None:
        # Commas and semicolons are valid URL text.  When the URL later enters
        # a query, host-looking query values stay URL-scoped, so ordinary
        # search-result URLs must publish.
        urls = (
            "https://example.com/search?q=alpha,beta&file=/tmp/x",
            "https://en.wikipedia.org/wiki/Foo,_bar?file=/tmp/x",
            "https://example.com/a;jsessionid=abc?file=/tmp/x",
            "https://example.com/a,b;c?file=/opt/foo",
            "https://example.com/list?items=1,2,3&path=/tmp/alice",
            "https://example.com/a,b",
            "https://example.com/a;b",
            "https://example.com/a|b",
        )
        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(scan_manifest({"value": url}),
                                 msg=f"false positive: {url}")
        store = Store(self.paths)
        store.migrate()
        for url in urls:
            store.add_note(session_id=self.ids["session"],
                           text=f"source: {url}")
        store.close()
        result = self._build("url-punctuation-publish")
        self.assertEqual(result.integrity, "ok")

    def test_punctuation_still_separates_host_paths(self) -> None:
        # Reduce false positives above without reopening the original bypass.
        for value in ("https://example.com/x,/home/alice",
                      "https://example.com/x;/etc/passwd",
                      "https://example.com/x|/root/.ssh/id_rsa",
                      "https://example.com/x,/tmp/x",
                      "https://example.com/x;(/home/alice",
                      "https://example.com/x|C:\\Users\\alice"):
            with self.subTest(value=value):
                self.assertTrue(scan_manifest({"value": value}),
                                msg=f"not detected: {value!r}")

    def test_url_host_path_components_publish_cleanly(self) -> None:
        store = Store(self.paths)
        store.migrate()
        store.add_note(
            session_id=self.ids["session"],
            text=("Sources: https://example.com/path?file=/tmp/x "
                  "https://example.com/data/paper.pdf "
                  "https://example.com/path?next=/home "
                  "https://example.com/?q=C:%5CUsers%5Calice"))
        store.close()
        result = self._build("url-paths")
        self.assertEqual(result.integrity, "ok")

    def test_url_credentials_still_abort(self) -> None:
        store = Store(self.paths)
        store.migrate()
        store.add_note(
            session_id=self.ids["session"],
            text="result https://example.com/?token=AbCd1234")
        store.close()
        with self.assertRaises(SanitizationError) as caught:
            self._build("url-credential")
        self.assertTrue(any("notes.text" in hit["location"]
                            for hit in caught.exception.hits),
                        msg=json.dumps(caught.exception.hits))

    def test_url_punctuation_bypass_aborts_snapshot(self) -> None:
        store = Store(self.paths)
        store.migrate()
        store.add_note(
            session_id=self.ids["session"],
            text="leak https://example.com/x)/home/alice")
        store.close()
        with self.assertRaises(SanitizationError) as caught:
            self._build("url-punctuation")
        self.assertTrue(any("notes.text" in hit["location"]
                            for hit in caught.exception.hits),
                        msg=json.dumps(caught.exception.hits))

    def test_ordinary_research_prose_still_publishes(self) -> None:
        store = Store(self.paths)
        store.migrate()
        store.add_note(
            session_id=self.ids["session"],
            text=("Basic research methods; the token budget was small; "
                  "a bearer of good news; the secret of success; "
                  "api keys are discussed conceptually."))
        store.close()
        result = self._build("prose")
        self.assertEqual(result.integrity, "ok")

    def test_encoded_secret_in_published_text_aborts(self) -> None:
        store = Store(self.paths)
        store.migrate()
        blob = base64.b64encode(b"sk-proj-AbCdEf1234567890").decode()
        store.add_observation(
            session_id=self.ids["session"], world="local", action="probe",
            action_json={}, content=f"cached credential {blob}",
            features={}, trust="harness", source="local:encoded")
        store.close()
        with self.assertRaises(SanitizationError) as caught:
            self._build("encoded")
        self.assertTrue(any("observations.content" in hit["location"]
                            for hit in caught.exception.hits),
                        msg=json.dumps(caught.exception.hits))

    def test_forbidden_traversal_artifact_paths_are_sanitized(self) -> None:
        store = Store(self.paths)
        store.migrate()
        source = self.paths.lab_artifacts / "EXP-test" / "safe.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"safe reviewed content\n")
        stored = ArtifactStore(self.paths.artifact_store).put(source)
        curation = CurationStore(self.paths.artifact_curation,
                                 self.paths.locks / "artifact-curation.lock")
        expected = {}
        for raw in ("../../etc/passwd", "~/secret/id_rsa",
                    r"..\..\windows\system32\x", r"C:\Users\alice\secret.txt"):
            artifact_id = store.add_artifact(
                session_id=self.ids["session"], name="evil.txt", path=raw,
                hash=stored.sha256, size=stored.size)
            curation.set_decision(artifact_id, stored.sha256, stored.size,
                                  recommendation="eligible",
                                  reason="safe content, malicious path metadata")
            expected[artifact_id] = Path(raw.replace("\\", "/")).name
        store.close()
        result = self._build("traversal")
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            rows = {row[0]: row[1] for row in conn.execute(
                "SELECT id,path FROM artifacts")}
        finally:
            conn.close()
        manifest_ids = {entry.id for entry in result.artifacts}
        # Identical registrations share one wire entry while every database
        # id remains; the manifest has one entry per unique content hash.
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            unique_hashes = {row[0] for row in conn.execute(
                "SELECT hash FROM artifacts WHERE hash IS NOT NULL")}
        finally:
            conn.close()
        self.assertEqual(len(manifest_ids), len(unique_hashes))
        for artifact_id, name in expected.items():
            with self.subTest(artifact_id=artifact_id):
                self.assertEqual(rows[artifact_id], name)
        for path in rows.values():
            self.assertNotIn("..", path)
            self.assertNotIn("~", path)
            self.assertNotIn("\\", path)
        raw_db = result.db_path.read_bytes()
        for marker in (b"/etc/", b"/root/", b"/usr/", b"~/",
                       b"C:\\Users"):
            self.assertNotIn(marker, raw_db)

    def test_fallback_status_and_counts_are_research_scoped(self) -> None:
        self.paths.status_json.unlink()
        (self.paths.lab_out / "status.json").unlink(missing_ok=True)
        store = Store(self.paths)
        store.migrate()
        mock_sid = store.create_session(
            mode="open", trigger="mock", config_json="{}",
            model_meta_json=util.dumps({"kind": "mock"}), budget_json="{}")
        kind_mock_sid = store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "mock"}), budget_json="{}")
        synth_sid = store.create_session(
            mode="synthetic", trigger="cli", config_json="{}",
            model_meta_json=util.dumps({"kind": "llama"}), budget_json="{}")
        for sid in (mock_sid, kind_mock_sid, synth_sid):
            store.update_session(sid, started_at="2999-01-01T00:00:00Z")
        store.add_observation(
            session_id=mock_sid, world="local", action="probe",
            action_json={}, content="mock observation", features={},
            trust="mock", source="mock:run")
        store.close()

        result = self._build("scoped")
        doc = result.status_doc
        self.assertEqual(doc["source"], "derived-from-snapshot")
        self.assertEqual(doc["session"]["id"], self.ids["session"])
        self.assertEqual(doc["state"], "finished")
        self.assertNotIn("mock", doc["evidence_balance"])
        self.assertEqual(doc["counts"]["sessions"], 1)
        self.assertEqual(doc["counts"]["observations"], 1)
        self.assertEqual(doc["counts_scope"]["kind"], "research")
        self.assertEqual(doc["counts_scope"]["excluded"]["sessions"], 3)
        self.assertEqual(doc["counts_scope"]["excluded"]["observations"], 2)

        # The manifest keeps raw counts for the receiver's COUNT(*) check, but
        # publishes the research view and what it excluded alongside them.
        self.assertEqual(result.counts["sessions"], 4)
        self.assertEqual(result.research_counts["sessions"], 1)
        self.assertEqual(result.excluded_counts["sessions"], 3)
        self.assertEqual(result.counts["observations"], 3)
        self.assertEqual(result.research_counts["observations"], 1)
        manifest = build_manifest(result, source_id="src-" + "a" * 32,
                                  sequence=1, source_version="0.1.0")
        self.assertEqual(manifest["counts"]["sessions"], 4)
        self.assertEqual(manifest["counts_scope"]["research"]["sessions"], 1)
        self.assertEqual(manifest["counts_scope"]["excluded"]["sessions"], 3)

    def test_artifact_manifest_preserves_registration_identity(self) -> None:
        result = self._build()
        by_id = {entry.id: entry for entry in result.artifacts}
        included = by_id[self.ids["artifact"]]
        self.assertFalse(included.missing)
        self.assertEqual(included.sha256, util.sha256_bytes(ARTIFACT_BYTES))
        self.assertEqual(included.size, len(ARTIFACT_BYTES))
        self.assertEqual(included.recorded_path, "lab/artifacts/EXP-test/result.json")
        # A curated artifact whose protected bytes are missing is withheld, and
        # the internal recovery report identifies the loss explicitly.
        self.assertNotIn(self.ids["missing"], by_id)
        self.assertGreaterEqual(result.artifact_recovery["counts"].get(
            "missing", 0), 1)
        # Uncurated artifacts never enter the published database.
        self.assertNotIn(self.ids["outside"], by_id)
        if self.ids["symlink"]:
            self.assertNotIn(self.ids["symlink"], by_id)
        self.assertGreaterEqual(result.withheld_artifacts, 2)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            digest, size = conn.execute(
                "SELECT hash, size FROM artifacts WHERE id=?",
                (self.ids["artifact"],)).fetchone()
            self.assertEqual(digest, util.sha256_bytes(ARTIFACT_BYTES))
            self.assertEqual(size, len(ARTIFACT_BYTES))
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM artifacts WHERE id=?",
                (self.ids["missing"],)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM artifacts WHERE id=?",
                (self.ids["outside"],)).fetchone())
        finally:
            conn.close()
        # Recovery is explicit internal state, not a manifest field.
        self.assertIn("counts", result.artifact_recovery)
        self.assertNotIn("artifact_recovery",
                         build_manifest(result, source_id="src-" + "a" * 32,
                                        sequence=1, source_version="0.1.0"))

    def test_withheld_content_cannot_reappear_in_journal_records(self) -> None:
        content = (
            "PROPRIETARY DRAFT: an unpublished manuscript chapter about "
            "restricted material. This exact wording must never be copied "
            "into a public journal, note, theory, observation or activity "
            "record while the artifact itself remains withheld from release.")
        surfaces = ("note", "theory", "observation", "episode", "step")
        for surface in surfaces:
            with self.subTest(surface=surface), tempfile.TemporaryDirectory() as tmp:
                paths, ids = _fixture(tmp)
                path = paths.lab_artifacts / "EXP-test" / "withheld.txt"
                path.write_text(content, encoding="utf-8")
                store = Store(paths)
                try:
                    stored = ArtifactStore(paths.artifact_store).put(path)
                    artifact_id = store.add_artifact(
                        session_id=ids["session"], name="withheld.txt",
                        path=str(path.relative_to(paths.root)),
                        hash=stored.sha256, size=stored.size)
                    CurationStore(
                        paths.artifact_curation,
                        paths.locks / "artifact-curation.lock").set_decision(
                            artifact_id, stored.sha256, stored.size,
                            recommendation="withhold",
                            reason="curator withheld this manuscript")
                    if surface == "note":
                        store.add_note(session_id=ids["session"],
                                       text=content)
                    elif surface == "theory":
                        store.add_theory(session_id=ids["session"],
                                         statement=content)
                    elif surface == "observation":
                        store.add_observation(
                            session_id=ids["session"], world="local",
                            action="probe", action_json={}, content=content,
                            features={}, trust="harness", source="test")
                    elif surface == "episode":
                        store.add_episode(session_id=ids["session"],
                                          title="journal episode",
                                          summary=content)
                    else:
                        store.next_step(ids["session"], "action", "fs_read",
                                        "completed", {"args": "{}",
                                                      "result": content})
                finally:
                    store.close()
                result = build_snapshot(
                    paths,
                    artifact_roots=(paths.lab_artifacts,),
                    status_stale_seconds=900,
                    build_dir=Path(tmp) / "withheld-content")
                self.assertGreaterEqual(
                    result.artifact_recovery["publication"].get(
                        "redacted_fields", 0), 1)
                conn = sqlite3.connect(
                    f"file:{result.db_path}?mode=ro", uri=True)
                try:
                    tables = [row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'")]
                    leaked = []
                    for table in tables:
                        columns = [row[1] for row in conn.execute(
                            f"PRAGMA table_info({table})")]
                        if not columns:
                            continue
                        for row in conn.execute(f"SELECT * FROM {table}"):
                            for value in row:
                                if (isinstance(value, str)
                                        and content in value):
                                    leaked.append(table)
                    self.assertEqual(leaked, [], msg=f"surface={surface}")
                    table, column = {
                        "note": ("notes", "text"),
                        "theory": ("theories", "statement"),
                        "observation": ("observations", "content"),
                        "episode": ("episodes", "summary"),
                        "step": ("steps", "detail_json"),
                    }[surface]
                    values = [row[0] for row in conn.execute(
                        f"SELECT {column} FROM {table}")]
                    self.assertTrue(
                        any("content matches an artifact" in str(v)
                            for v in values), msg=f"surface={surface}")
                finally:
                    conn.close()

    def test_corrupt_curation_state_aborts_rather_than_degrading(self) -> None:
        self.paths.artifact_curation.parent.mkdir(parents=True, exist_ok=True)
        self.paths.artifact_curation.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SnapshotError):
            self._build("corrupt-curation")

    def test_duplicate_registrations_publish_one_content_entry(self) -> None:
        store = Store(self.paths)
        try:
            original = store.one(
                "SELECT hash, size FROM artifacts WHERE id=?",
                (self.ids["artifact"],))
            duplicate_id = store.add_artifact(
                session_id=self.ids["session"], name="result-copy.json",
                path="lab/artifacts/EXP-test/result-copy.json",
                hash=original["hash"], size=original["size"],
                kind="experiment_output")
            CurationStore(
                self.paths.artifact_curation,
                self.paths.locks / "artifact-curation.lock").set_decision(
                    duplicate_id, original["hash"], original["size"],
                    recommendation="eligible",
                    reason="same bytes as an eligible registration")
        finally:
            store.close()
        result = self._build("duplicate-blob")
        shas = [entry.sha256 for entry in result.artifacts]
        self.assertEqual(len(shas), len(set(shas)))
        manifest = build_manifest(result, source_id="src-" + "a" * 32,
                                  sequence=1, source_version="0.1.0")
        manifest_shas = [entry["sha256"] for entry in manifest["artifacts"]]
        self.assertEqual(len(manifest_shas), len(set(manifest_shas)))
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            ids = {row[0] for row in conn.execute(
                "SELECT id FROM artifacts")}
            self.assertIn(self.ids["artifact"], ids)
            self.assertIn(duplicate_id, ids)
            self.assertEqual(result.counts["artifacts"], 2)
        finally:
            conn.close()

    def test_modified_working_file_is_not_published(self) -> None:
        original = util.sha256_bytes(ARTIFACT_BYTES)
        artifact_path = self.paths.lab_artifacts / "EXP-test" / "result.json"
        artifact_path.write_bytes(b"REPLACED WORKING COPY")
        result = self._build("immutable")
        by_id = {entry.id: entry for entry in result.artifacts}
        entry = by_id[self.ids["artifact"]]
        self.assertEqual(entry.sha256, original)
        self.assertEqual(entry.size, len(ARTIFACT_BYTES))
        self.assertFalse(entry.missing)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            self.assertEqual(
                conn.execute("SELECT hash FROM artifacts WHERE id=?",
                             (self.ids["artifact"],)).fetchone()[0], original)
        finally:
            conn.close()
        self.assertNotIn(b"REPLACED WORKING COPY", result.db_path.read_bytes())

    def test_resolve_artifact_rejects_escapes(self) -> None:
        allowed = (self.paths.lab_artifacts,)
        for raw in ("../../etc/passwd", "/etc/passwd", "~/secret"):
            self.assertEqual(resolve_artifact(raw, self.paths.root, allowed).status,
                             "forbidden")
        ok = resolve_artifact("lab/artifacts/EXP-test/result.json",
                              self.paths.root, allowed)
        self.assertEqual(ok.status, "ok")
        self.assertIsNotNone(ok.path)

    def test_concurrent_snapshot_is_consistent(self) -> None:
        stop = threading.Event()
        errors: list[BaseException] = []
        inserted = [0]

        def writer() -> None:
            try:
                store = Store(self.paths)
                store.migrate()
                while not stop.is_set():
                    store.add_note(session_id=self.ids["session"],
                                   text=f"concurrent note {inserted[0]}")
                    inserted[0] += 1
                    time.sleep(0.002)
                store.close()
            except BaseException as exc:  # noqa: BLE001 - surfaced in the test
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        observed: list[int] = []
        try:
            for index in range(4):
                result = self._build(f"concurrent-{index}")
                conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
                try:
                    self.assertEqual(
                        conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    observed.append(int(conn.execute(
                        "SELECT COUNT(*) FROM notes").fetchone()[0]))
                finally:
                    conn.close()
                self.assertEqual(result.journal_mode, "delete")
                self.assertFalse(Path(str(result.db_path) + "-wal").exists())
                self.assertFalse(Path(str(result.db_path) + "-shm").exists())
        finally:
            stop.set()
            thread.join(10)
        self.assertFalse(errors, msg=repr(errors))
        self.assertGreater(inserted[0], 0)
        self.assertEqual(observed, sorted(observed))

    def test_status_derived_when_export_missing(self) -> None:
        self.paths.status_json.unlink()
        (self.paths.lab_out / "status.json").unlink(missing_ok=True)
        result = self._build("derived")
        self.assertEqual(result.status_doc["state"], "finished")
        self.assertEqual(result.status_doc.get("source"), "derived-from-snapshot")

    def test_status_write_refuses_symlinked_status_file(self) -> None:
        store = Store(self.paths)
        store.migrate()
        host = Path(self.tmp.name) / "host-status.json"
        host.write_text("HOST-ONLY-SECRET")
        self.paths.status_json.unlink(missing_ok=True)
        self.paths.status_json.symlink_to(host)
        try:
            with self.assertRaises(util.UnsafePathError):
                write_status(self.paths, store, state="finished")
        finally:
            store.close()
        self.assertEqual(host.read_text(), "HOST-ONLY-SECRET")

    def test_status_write_stays_out_of_workspace_under_symlinked_lab_out(self) -> None:
        store = Store(self.paths)
        store.migrate()
        host = Path(self.tmp.name) / "host-out"
        host.mkdir()
        shutil.rmtree(self.paths.lab_out)
        self.paths.lab_out.symlink_to(host, target_is_directory=True)
        try:
            write_status(self.paths, store, state="finished")
        finally:
            store.close()
        self.assertTrue(self.paths.status_json.exists())
        self.assertTrue(self.paths.status_md.exists())
        self.assertEqual(list(host.iterdir()), [])

    def test_feed_never_reads_or_copies_through_a_symlink(self) -> None:
        host = Path(self.tmp.name) / "host-secret.txt"
        host.write_text("HOST-ONLY-SECRET")
        feed = self.paths.feed_md
        feed.symlink_to(host)
        with self.assertRaises(util.UnsafePathError):
            append_feed(self.paths, "harness line")
        # The host file must be untouched: no copy, no append.
        self.assertEqual(host.read_text(), "HOST-ONLY-SECRET")
        self.assertEqual(feed.read_text(), "HOST-ONLY-SECRET")

    def test_append_feed_caps_oversized_history(self) -> None:
        from gochujang import status as status_mod

        feed = self.paths.feed_md
        feed.write_text("old-line\n" + "A" * 4096 + "\n")
        with mock.patch.object(status_mod, "MAX_FEED_BYTES", 32):
            append_feed(self.paths, "new-line")
        text = feed.read_text()
        self.assertIn("new-line", text)
        self.assertLess(len(text), 128)

    def test_safe_read_bytes_does_not_block_on_stat_swap(self) -> None:
        fifo = Path(self.tmp.name) / "swapped-fifo"
        os.mkfifo(fifo)
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if (kwargs.get("dir_fd") is not None
                    and kwargs.get("follow_symlinks") is False
                    and os.fspath(path) == fifo.name):
                # Pretend the FIFO is regular so safe_read_bytes proceeds to
                # the open.  Without O_NONBLOCK that open blocks forever.
                return os.stat_result(
                    (stat.S_IFREG | 0o600,) + tuple(result)[1:])
            return result

        errors: list[BaseException] = []

        def read() -> None:
            try:
                util.safe_read_bytes(fifo, max_bytes=8)
            except BaseException as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        with mock.patch.object(util.os, "stat", side_effect=fake_stat):
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            reader.join(2)
        self.assertFalse(reader.is_alive(),
                         "safe_read_bytes blocked on a stat-to-open FIFO swap")
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], util.UnsafePathError)

    def test_snapshot_refuses_symlinked_status_file(self) -> None:
        host = Path(self.tmp.name) / "host-status.json"
        host.write_text(json.dumps({"state": "host-only-state",
                                    "generated_at": util.now_iso()}))
        self.paths.status_json.unlink(missing_ok=True)
        self.paths.status_json.symlink_to(host)
        with self.assertRaises(SnapshotError) as caught:
            self._build("symlink-status-file")
        self.assertIn("unsafe", str(caught.exception))
        self.assertNotIn("host-only-state", str(caught.exception))

    def test_snapshot_ignores_legacy_lab_out_status(self) -> None:
        self.paths.status_json.unlink()
        host = Path(self.tmp.name) / "host-out-dir"
        host.mkdir()
        (host / "status.json").write_text(json.dumps({
            "state": "host-only-state", "generated_at": util.now_iso()}))
        shutil.rmtree(self.paths.lab_out)
        self.paths.lab_out.symlink_to(host, target_is_directory=True)
        result = self._build("ignore-legacy-out")
        self.assertEqual(result.status_doc["state"], "finished")
        self.assertEqual(result.status_doc.get("source"), "derived-from-snapshot")
        self.assertNotIn("host-only-state", json.dumps(result.status_doc))

    def test_fallback_research_scope_uses_json1_mock_predicate(self) -> None:
        self.paths.status_json.unlink()
        (self.paths.lab_out / "status.json").unlink(missing_ok=True)
        store = Store(self.paths)
        store.migrate()
        # Canonical and whitespace variants of valid model_meta JSON must both
        # count as mock, exactly like db.research_session_sql.
        canonical = store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json='{"kind":"mock"}', budget_json="{}")
        spaced = store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json='{ "kind" : "mock" }', budget_json="{}")
        live = store.create_session(
            mode="open", trigger="cli", config_json="{}",
            model_meta_json='{ "kind" : "llama" }', budget_json="{}")
        for sid in (canonical, spaced, live):
            store.update_session(sid, started_at="2999-01-01T00:00:00Z")
        store.close()

        result = self._build("json1-mock")
        doc = result.status_doc
        self.assertEqual(doc["source"], "derived-from-snapshot")
        # The fixture's research session plus the non-mock "live" session.
        self.assertEqual(doc["counts"]["sessions"], 2)
        self.assertEqual(result.research_counts["sessions"], 2)
        self.assertEqual(result.excluded_counts["sessions"], 2)

    def test_fallback_scope_keeps_null_and_malformed_metadata(self) -> None:
        from gochujang.sync import snapshot as snapshot_mod

        self.paths.status_json.unlink()
        (self.paths.lab_out / "status.json").unlink(missing_ok=True)
        store = Store(self.paths)
        store.migrate()
        normal = [
            "{}",
            "null",
            "{not valid json",
            '{ "kind" : "llama" }',
        ]
        for meta in normal:
            sid = store.create_session(
                mode="open", trigger="cli", config_json="{}",
                model_meta_json=meta, budget_json="{}")
            store.update_session(sid, status="finished",
                                 started_at="2999-01-01T00:00:00Z")
        excluded = [
            dict(mode="open", trigger="mock", model_meta_json="{}"),
            dict(mode="open", trigger="cli",
                 model_meta_json='{"kind":"mock"}'),
            dict(mode="open", trigger="cli",
                 model_meta_json='{ "kind" : "mock" }'),
            dict(mode="synthetic", trigger="cli", model_meta_json="{}"),
        ]
        for fields in excluded:
            sid = store.create_session(
                config_json="{}", budget_json="{}", **fields)
            store.update_session(sid, status="finished",
                                 started_at="2999-01-01T00:00:00Z")
        store.close()

        # The raw predicate (before snapshot sanitization rewrites the JSON)
        # must keep ``{}``, JSON ``null`` and malformed metadata in scope.
        conn = sqlite3.connect(self.paths.db)
        try:
            raw_counts = snapshot_mod._research_counts(conn)
            raw_excluded = snapshot_mod._excluded_counts(conn)
        finally:
            conn.close()
        # The fixture session plus the four normal metadata variants.
        self.assertEqual(raw_counts["sessions"], 5)
        self.assertEqual(raw_excluded["sessions"], 4)

        result = self._build("null-meta")
        doc = result.status_doc
        self.assertEqual(doc["source"], "derived-from-snapshot")
        self.assertIsNotNone(doc["session"])
        self.assertEqual(doc["state"], "finished")
        self.assertEqual(doc["counts"]["sessions"], 5)
        self.assertEqual(doc["counts_scope"]["excluded"]["sessions"], 4)
        self.assertEqual(result.counts["sessions"], 9)
        self.assertEqual(result.research_counts["sessions"], 5)
        self.assertEqual(result.excluded_counts["sessions"], 4)

    def test_artifact_symlink_swap_cannot_redirect_publication(self) -> None:
        target = self.paths.lab_artifacts / "EXP-test" / "result.json"
        host = Path(self.tmp.name) / "host-secret.txt"
        host.write_text("sk-proj-SwappedSecret1234567890")
        target.unlink()
        target.symlink_to(host)
        result = self._build("toctou")
        by_id = {entry.id: entry for entry in result.artifacts}
        entry = by_id[self.ids["artifact"]]
        self.assertFalse(entry.missing)
        self.assertEqual(entry.sha256, util.sha256_bytes(ARTIFACT_BYTES))
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            digest = conn.execute("SELECT hash FROM artifacts WHERE id=?",
                                  (self.ids["artifact"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(digest, util.sha256_bytes(ARTIFACT_BYTES))
        self.assertNotIn(b"SwappedSecret", result.db_path.read_bytes())

    def test_artifact_size_caps_are_enforced(self) -> None:
        from gochujang.sync import snapshot as snapshot_mod

        with mock.patch.object(snapshot_mod, "MAX_PUBLIC_BYTES", 4):
            result = self._build("artifact-cap")
        by_id = {entry.id: entry for entry in result.artifacts}
        self.assertNotIn(self.ids["artifact"], by_id)
        self.assertGreaterEqual(result.withheld_artifacts, 1)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            # The published copy contains no row; nothing from the artifact is
            # exposed.  The canonical record and protected blob are untouched.
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM artifacts WHERE id=?",
                (self.ids["artifact"],)).fetchone())
        finally:
            conn.close()
        store = Store(self.paths)
        try:
            self.assertEqual(
                store.one("SELECT hash FROM artifacts WHERE id=?",
                          (self.ids["artifact"],))["hash"],
                util.sha256_bytes(ARTIFACT_BYTES))
        finally:
            store.close()

        with mock.patch.object(snapshot_mod, "MAX_ARTIFACT_TOTAL_BYTES", 4):
            with self.assertRaises(SnapshotError):
                self._build("artifact-total-cap")

    def test_artifact_is_hashed_and_scanned_as_a_stream(self) -> None:
        from gochujang.sync import snapshot as snapshot_mod

        artifact_path = self.paths.lab_artifacts / "EXP-test" / "result.json"
        real_read = util.safe_read_bytes

        def guard(path, **kwargs):
            if Path(path) == artifact_path:
                raise AssertionError("artifact body read into memory at once")
            return real_read(path, **kwargs)

        with mock.patch.object(util, "safe_read_bytes", side_effect=guard):
            result = self._build("artifact-stream")
        by_id = {entry.id: entry for entry in result.artifacts}
        self.assertEqual(by_id[self.ids["artifact"]].sha256,
                         util.sha256_bytes(ARTIFACT_BYTES))
        self.assertEqual(by_id[self.ids["artifact"]].size,
                         len(ARTIFACT_BYTES))
        # The chunk size itself is bounded well below both caps.
        self.assertLessEqual(snapshot_mod._ARTIFACT_CHUNK_BYTES,
                             snapshot_mod.MAX_ARTIFACT_BYTES)

    def test_artifact_scan_crosses_chunk_boundary(self) -> None:
        from gochujang.sync import snapshot as snapshot_mod

        store = Store(self.paths)
        store.migrate()
        chunk = snapshot_mod._ARTIFACT_CHUNK_BYTES
        payload = (b"A" * (chunk - 4) + b"/home/alice"
                   + b"B" * 32)
        path = self.paths.lab_artifacts / "EXP-test" / "boundary.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        stored = ArtifactStore(self.paths.artifact_store).put(path)
        artifact_id = store.add_artifact(
            session_id=self.ids["session"], name="boundary.txt",
            path=str(path.relative_to(self.paths.root)),
            hash=stored.sha256, size=stored.size)
        CurationStore(
            self.paths.artifact_curation,
            self.paths.locks / "artifact-curation.lock").set_decision(
                artifact_id, stored.sha256, stored.size,
                recommendation="eligible",
                reason="chunk-boundary curation fixture")
        store.close()

        # A denylist hit in an artifact withholds that artifact; it does not
        # abort publication of the rest of the research record.
        result = self._build("artifact-boundary")
        self.assertNotIn(artifact_id, {entry.id for entry in result.artifacts})
        self.assertGreaterEqual(result.withheld_artifacts, 1)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM artifacts WHERE id=?", (artifact_id,)).fetchone())
            self.assertNotIn(b"/home/alice", result.db_path.read_bytes())
        finally:
            conn.close()

    @unittest.skipUnless((REPO / "state" / "gochujang.db").exists(),
                         "canonical real database is not present")
    def test_real_database_snapshot(self) -> None:
        from gochujang.paths import Paths

        real = Paths(REPO)
        build = Path(self.tmp.name) / "real"
        # Count before the backup: the live harness may insert a session while
        # the snapshot is being built, which can only increase the snapshot.
        conn = sqlite3.connect("file:" + str(REPO / "state" / "gochujang.db")
                               + "?mode=ro", uri=True)
        try:
            expected = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        finally:
            conn.close()
        result = build_snapshot(
            real, artifact_roots=(real.lab_artifacts,),
            status_stale_seconds=900, build_dir=build)
        self.assertGreaterEqual(result.counts["sessions"], expected)
        conn = sqlite3.connect(f"file:{result.db_path}?mode=ro", uri=True)
        try:
            pids = [row[0] for row in conn.execute("SELECT pid FROM sessions")]
        finally:
            conn.close()
        self.assertTrue(all(pid is None for pid in pids))


class PublisherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths, self.ids = _fixture(self.tmp.name)
        self.fake = FakeIngest(Path(self.tmp.name) / "receiver").start()

    def tearDown(self) -> None:
        self.fake.stop()
        self.tmp.cleanup()

    def test_full_publish_and_commit(self) -> None:
        outcome = Publisher(self.paths, _settings(self.paths, self.fake)).publish()
        self.assertTrue(outcome.ok, msg=json.dumps(outcome.as_dict()))
        self.assertEqual(outcome.state, "active")
        self.assertEqual(outcome.sequence, 1)
        self.assertEqual(self.fake.active_gid, outcome.generation_id)
        self.assertTrue((self.fake.root / "current.json").is_file())
        current = json.loads((self.fake.root / "current.json").read_text())
        self.assertEqual(current["generation_id"], outcome.generation_id)
        manifest = json.loads((self.fake.generation_dir(
            outcome.generation_id) / "manifest.json").read_text())
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["counts"]["sessions"], 1)
        self.assertEqual(manifest["counts"]["observation_sources"], 2)
        self.assertEqual(manifest["counts"]["question_events"], 2)
        self.assertEqual(manifest["validation"],
                         {"integrity": "ok", "foreign_keys": "ok",
                          "foreign_key_tables": list(FOREIGN_KEY_TABLES)})
        # Only the eligible fixture with present bytes is published.  The
        # missing, outside-root and symlink rows are withheld.
        self.assertEqual(manifest["counts"]["artifacts"], 1)
        self.assertIn(util.sha256_bytes(ARTIFACT_BYTES),
                      {entry["sha256"] for entry in manifest["artifacts"]})
        self.assertIsNone(load_pending(self.paths))
        state = load_state(self.paths)
        self.assertEqual(state["sequence"], 1)
        self.assertEqual(state["last_generation_id"], outcome.generation_id)

    def test_auto_registered_lab_artifact_is_exported_from_config_roots(self) -> None:
        """A file auto-registered by fs_write under lab/artifacts is publishable."""
        from gochujang.tools import SessionTools
        from gochujang.worlds import WorldRegistry

        settings = _settings(self.paths, self.fake)
        # Roots come from [api].artifact_roots in the shipped config.
        self.assertIn(self.paths.lab_artifacts.resolve(), settings.artifact_roots)
        payload = b"auto-registered lab artifact\n"
        store = Store(self.paths)
        store.migrate()
        try:
            tools = SessionTools(
                paths=self.paths, cfg=load_config(self.paths), store=store,
                registry=WorldRegistry({}), session_id=self.ids["session"],
                budgets={})
            written = tools.dispatch("fs_write", {
                "path": "artifacts/auto/notes.txt",
                "content": payload.decode()})
        finally:
            store.close()
        self.assertNotIn("error", written)
        self.assertTrue(written["artifact_auto_registered"])
        digest = util.sha256_bytes(payload)
        # The auto-registration is a real row pointing at the durable file.
        store = Store(self.paths)
        try:
            row = store.one(
                "SELECT id,path,hash,size FROM artifacts WHERE id=?",
                (written["artifact_id"],))
        finally:
            store.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["path"], "lab/artifacts/auto/notes.txt")
        self.assertEqual(row["hash"], digest)
        self.assertEqual(row["size"], len(payload))
        # Registration preserved the exact bytes internally.
        self.assertTrue(
            ArtifactStore(self.paths.artifact_store).verify_blob(
                digest, len(payload)))
        # ...but an unreviewed artifact is not published.
        first = Publisher(self.paths, settings).publish()
        self.assertTrue(first.ok, msg=json.dumps(first.as_dict()))
        manifest = json.loads((self.fake.generation_dir(
            first.generation_id) / "manifest.json").read_text())
        entries = {entry["recorded_path"]: entry
                   for entry in manifest["artifacts"]}
        self.assertNotIn("lab/artifacts/auto/notes.txt", entries)
        self.assertFalse((self.fake.root / "artifacts" / digest).exists())
        self.assertIn("artifact_recovery", first.detail)

        # A reviewer approves the exact hash, and only then is it released.
        CurationStore(
            self.paths.artifact_curation,
            self.paths.locks / "artifact-curation.lock").set_decision(
                written["artifact_id"], digest, len(payload),
                recommendation="eligible",
                reason="auto-registered artifact curation fixture")
        second = Publisher(self.paths, settings).publish()
        self.assertTrue(second.ok, msg=json.dumps(second.as_dict()))
        manifest = json.loads((self.fake.generation_dir(
            second.generation_id) / "manifest.json").read_text())
        entries = {entry["recorded_path"]: entry
                   for entry in manifest["artifacts"]}
        self.assertIn("lab/artifacts/auto/notes.txt", entries)
        self.assertEqual(entries["lab/artifacts/auto/notes.txt"]["sha256"], digest)
        # The receiver accepted the byte-for-byte artifact.
        self.assertTrue((self.fake.root / "artifacts" / digest).is_file())
        self.assertEqual((self.fake.root / "artifacts" / digest).read_bytes(),
                         payload)

    def test_unchanged_artifacts_are_not_retransmitted(self) -> None:
        self.assertTrue(Publisher(self.paths, _settings(self.paths, self.fake))
                        .publish().ok)
        self.assertEqual(self.fake.artifact_puts, 1)
        store = Store(self.paths)
        store.migrate()
        store.add_note(session_id=self.ids["session"], text="second generation")
        store.close()
        second = Publisher(self.paths, _settings(self.paths, self.fake)).publish()
        self.assertTrue(second.ok, msg=json.dumps(second.as_dict()))
        self.assertEqual(second.sequence, 2)
        self.assertEqual(self.fake.artifact_puts, 1)
        self.assertIn(util.sha256_bytes(ARTIFACT_BYTES),
                      second.skipped_artifacts)

    def test_interrupted_upload_resumes(self) -> None:
        self.fake.fail_next_commit = 1
        first = Publisher(self.paths, _settings(self.paths, self.fake,
                                                attempts=1)).publish()
        self.assertFalse(first.ok)
        self.assertTrue(first.retryable)
        pending = load_pending(self.paths)
        self.assertIsNotNone(pending)
        self.assertEqual(self.fake.snapshot_puts, 1)
        self.assertEqual(self.fake.status_puts, 1)
        self.assertEqual(self.fake.commit_calls, 1)

        second = Publisher(self.paths, _settings(self.paths, self.fake,
                                                 attempts=3)).publish()
        self.assertTrue(second.ok, msg=json.dumps(second.as_dict()))
        self.assertEqual(second.generation_id, pending["generation_id"])
        self.assertEqual(self.fake.snapshot_puts, 1)
        self.assertEqual(self.fake.status_puts, 1)
        self.assertGreaterEqual(self.fake.get_calls, 1)

    def test_stale_generation_reconciles_sequence(self) -> None:
        self.fake.current_sequence = 5
        outcome = Publisher(self.paths, _settings(self.paths, self.fake)).publish()
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "stale_generation")
        self.assertEqual(load_state(self.paths)["sequence"], 5)
        self.assertIsNone(load_pending(self.paths))
        again = Publisher(self.paths, _settings(self.paths, self.fake)).publish()
        self.assertTrue(again.ok, msg=json.dumps(again.as_dict()))
        self.assertEqual(again.sequence, 6)

    def test_source_mismatch_keeps_pending_for_human(self) -> None:
        self.fake.source_id = "src-" + "b" * 32
        outcome = Publisher(self.paths, _settings(self.paths, self.fake)).publish()
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "source_mismatch")
        self.assertIsNotNone(load_pending(self.paths))

    def test_unreachable_endpoint_does_not_block_research(self) -> None:
        import socket

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        cfg = load_config(self.paths)
        settings = load_publish_settings(
            self.paths, cfg, url=f"http://127.0.0.1:{port}/v1/ingest",
            token=TOKEN, attempts=1, timeout_s=0.25,
            env_file=str(Path(self.tmp.name) / "no-publish.env"))
        outcome_box: list = []
        thread = threading.Thread(
            target=lambda: outcome_box.append(
                Publisher(self.paths, settings).publish()))
        store = Store(self.paths)
        store.migrate()
        before = int(store.connect().execute(
            "SELECT COUNT(*) FROM notes").fetchone()[0])
        thread.start()
        for index in range(20):
            store.add_note(session_id=self.ids["session"],
                           text=f"research continues {index}")
        thread.join(10)
        after = int(store.connect().execute(
            "SELECT COUNT(*) FROM notes").fetchone()[0])
        self.assertEqual(store.integrity(), "ok")
        store.close()
        self.assertFalse(thread.is_alive())
        self.assertFalse(outcome_box[0].ok)
        self.assertGreater(after, before + 10)

    def test_connect_addr_plain_http_preserves_host(self) -> None:
        cfg = load_config(self.paths)
        with mock.patch.dict(os.environ,
                             {"GOCHUJANG_PUBLISH_ALLOW_INSECURE_HTTP": "1"}):
            settings = load_publish_settings(
                self.paths, cfg,
                url=f"http://gochujang-ingest.test:{self.fake.port}/v1/ingest",
                token=TOKEN, connect_addr=f"127.0.0.1:{self.fake.port}",
                attempts=1, timeout_s=5,
                env_file=str(Path(self.tmp.name) / "no-publish.env"))
            outcome = Publisher(self.paths, settings).publish()
        self.assertTrue(outcome.ok, msg=json.dumps(outcome.as_dict()))
        self.assertTrue(self.fake.host_headers)
        self.assertTrue(self.fake.host_headers[-1].startswith("gochujang-ingest.test"))

    def test_connect_addr_tls_sni_and_verification(self) -> None:
        if shutil.which("openssl") is None:
            self.skipTest("openssl is not installed")
        tls_root = Path(self.tmp.name) / "tls"
        cert, key = make_cert(tls_root)
        fake = FakeIngest(Path(self.tmp.name) / "tls-receiver")
        fake.start(tls=True, certfile=cert, keyfile=key)
        try:
            cfg = load_config(self.paths)
            with mock.patch.dict(os.environ, {"SSL_CERT_FILE": cert}):
                settings = load_publish_settings(
                    self.paths, cfg,
                    url=f"https://gochujang-ingest.test:{fake.port}/v1/ingest",
                    token=TOKEN, connect_addr=f"127.0.0.1:{fake.port}",
                    attempts=1, timeout_s=5,
                    env_file=str(Path(self.tmp.name) / "no-publish.env"))
                outcome = Publisher(self.paths, settings).publish()
            self.assertTrue(outcome.ok, msg=json.dumps(outcome.as_dict()))
            self.assertIn("gochujang-ingest.test", fake.sni_names)
            self.assertTrue(fake.host_headers)
            self.assertTrue(fake.host_headers[-1].startswith("gochujang-ingest.test"))
        finally:
            fake.stop()

    def test_dry_run_does_not_consume_sequence(self) -> None:
        before = load_state(self.paths)["sequence"]
        outcome = Publisher(self.paths,
                            _settings(self.paths, self.fake)).publish(dry_run=True)
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.dry_run)
        self.assertEqual(outcome.counts["sessions"], 1)
        self.assertEqual(load_state(self.paths)["sequence"], before)
        self.assertIsNone(load_pending(self.paths))
        self.assertEqual(self.fake.begin_calls, 0)

    def test_publish_aborts_when_manifest_matches_denylist(self) -> None:
        settings = replace(_settings(self.paths, self.fake),
                           source_version="sk-proj-AbCdEf1234567890")
        outcome = Publisher(self.paths, settings).publish()
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.state, "denylist_abort")
        self.assertEqual(outcome.code, "denylist_hit")
        self.assertTrue(any(hit["location"] == "manifest"
                            for hit in outcome.hits),
                        msg=json.dumps(outcome.hits))
        self.assertEqual(self.fake.begin_calls, 0)
        self.assertIsNone(load_pending(self.paths))
        # A detached abort must leave a visible local trace rather than
        # freezing state.json at the previous successful generation.
        attempt = load_state(self.paths)["last_attempt"]
        self.assertFalse(attempt["ok"])
        self.assertEqual(attempt["state"], "denylist_abort")
        self.assertEqual(attempt["code"], "denylist_hit")
        self.assertGreater(attempt["denylist_hits"], 0)
        dry = Publisher(self.paths, settings).publish(dry_run=True)
        self.assertFalse(dry.ok)
        self.assertEqual(dry.code, "denylist_hit")
        self.assertEqual(self.fake.begin_calls, 0)

    def test_force_abandons_pending(self) -> None:
        self.fake.fail_next_commit = 1
        first = Publisher(self.paths, _settings(self.paths, self.fake,
                                                attempts=1)).publish()
        self.assertFalse(first.ok)
        old_pending = load_pending(self.paths)
        self.assertIsNotNone(old_pending)
        forced = Publisher(self.paths, _settings(self.paths, self.fake,
                                                 attempts=2)).publish(force=True)
        self.assertTrue(forced.ok, msg=json.dumps(forced.as_dict()))
        self.assertNotEqual(forced.generation_id, old_pending["generation_id"])
        abandoned = publish_root(self.paths) / "abandoned"
        self.assertTrue(any(abandoned.iterdir()))

    def test_local_status_never_prints_token(self) -> None:
        settings = _settings(self.paths, self.fake)
        payload = local_status(self.paths)
        payload["config"] = settings.printable()
        self.assertNotIn(TOKEN, json.dumps(payload))
        self.assertTrue(payload["config"]["has_token"])


class PublishConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths, _ids = _fixture(self.tmp.name)
        self.cfg = load_config(self.paths)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_env_file_requires_0600_and_is_parsed(self) -> None:
        env_file = Path(self.tmp.name) / "publish.env"
        env_file.write_text(f"GOCHUJANG_PUBLISH_TOKEN={TOKEN}\n"
                            "GOCHUJANG_PUBLISH_URL=http://127.0.0.1:9/v1/ingest\n")
        os.chmod(env_file, 0o644)
        with mock.patch.dict(os.environ,
                             {"GOCHUJANG_PUBLISH_ENV_FILE": str(env_file)}):
            for key in ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_PUBLISH_URL"):
                os.environ.pop(key, None)
            with self.assertRaises(PublishConfigError):
                load_publish_settings(self.paths, self.cfg)
        parsed = parse_env_file(env_file)
        self.assertEqual(parsed["GOCHUJANG_PUBLISH_TOKEN"], TOKEN)
        os.chmod(env_file, 0o600)
        with mock.patch.dict(os.environ,
                             {"GOCHUJANG_PUBLISH_ENV_FILE": str(env_file)}):
            for key in ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_PUBLISH_URL"):
                os.environ.pop(key, None)
            settings = load_publish_settings(self.paths, self.cfg)
            self.assertEqual(settings.token, TOKEN)
            self.assertEqual(settings.token_source, "env-file")

    def test_connect_addr_parsing(self) -> None:
        ok = load_publish_settings(
            self.paths, self.cfg, url="http://127.0.0.1:9/v1/ingest",
            token=TOKEN, connect_addr="192.0.2.90:443")
        self.assertEqual(ok.connect_addr, ("192.0.2.90", 443))
        v6 = load_publish_settings(
            self.paths, self.cfg, url="http://127.0.0.1:9/v1/ingest",
            token=TOKEN, connect_addr="[::1]:443")
        self.assertEqual(v6.connect_addr, ("::1", 443))
        for bad in ("192.0.2.90", "host:not-a-port", "host:70000"):
            with self.assertRaises(PublishConfigError):
                load_publish_settings(
                    self.paths, self.cfg, url="http://127.0.0.1:9/v1/ingest",
                    token=TOKEN, connect_addr=bad)

    def test_plaintext_non_loopback_is_refused(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOCHUJANG_PUBLISH_ALLOW_INSECURE_HTTP", None)
            with self.assertRaises(PublishConfigError):
                load_publish_settings(
                    self.paths, self.cfg,
                    url="http://gochujang-ingest.invalid/v1/ingest", token=TOKEN)

    def test_missing_token_is_refused_for_upload(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ("GOCHUJANG_PUBLISH_TOKEN", "GOCHUJANG_PUBLISH_ENV_FILE"):
                os.environ.pop(key, None)
            env_file = Path(self.tmp.name) / "missing.env"
            with mock.patch.dict(os.environ,
                                 {"GOCHUJANG_PUBLISH_ENV_FILE": str(env_file)}):
                with self.assertRaises(PublishConfigError):
                    load_publish_settings(self.paths, self.cfg)
                status_only = load_publish_settings(
                    self.paths, self.cfg, require_token=False)
                self.assertFalse(status_only.printable()["has_token"])


if __name__ == "__main__":
    unittest.main()
