from __future__ import annotations

import fcntl
import json
import tempfile
import unittest
from types import SimpleNamespace

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochujang import util
from gochujang.config import load as load_config
from gochujang.db import Store
from gochujang.session_titles import (TITLE_SYSTEM,
                                      curate_pending_session_titles,
                                      parse_title_response)


class FakeTitleBackend:
    def __init__(self, title: str | None = "Coin run off-by-one audit",
                 *, session_id: str | None = None, raise_error: bool = False):
        self.title = title
        self.session_id = session_id
        self.raise_error = raise_error
        self.calls: list[dict] = []

    def describe(self):
        return {"kind": "test", "model": "fake-title-model"}

    def chat(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        if self.raise_error:
            raise RuntimeError("inference unavailable")
        sid = self.session_id
        if sid is None:
            # The first line of the user prompt is "Session id to copy: ...".
            first = messages[-1]["content"].splitlines()[0]
            sid = first.split(":", 1)[1].strip()
        return SimpleNamespace(content=json.dumps({
            "session_id": sid, "title": self.title}))


class SessionTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths)
        self.store.migrate()
        self.store.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _session(self, *, mode: str = "free", trigger: str = "cli",
                 status: str = "finished", config: dict | None = None) -> str:
        store = Store(self.paths)
        try:
            sid = store.create_session(
                mode=mode, trigger=trigger,
                config_json=util.dumps(config or {"mode": mode,
                                                  "context": {"kind": "test"}}),
                model_meta_json="{}", budget_json="{}")
            store.update_session(sid, status=status, ended_at=util.now_iso())
            return sid
        finally:
            store.close()

    def _note(self, sid: str, text: str) -> None:
        store = Store(self.paths)
        try:
            store.add_note(session_id=sid, text=text)
        finally:
            store.close()

    def _step(self, sid: str, detail: dict) -> None:
        store = Store(self.paths)
        try:
            store.next_step(sid, "thinking", "chat", "completed", detail)
        finally:
            store.close()

    def _config(self, sid: str) -> dict:
        store = Store(self.paths)
        try:
            row = store.get_session(sid)
            return util.loads((row or {}).get("config_json"), {})
        finally:
            store.close()

    def _run(self, backend=None, **kwargs):
        return curate_pending_session_titles(
            self.paths, self.cfg, backend=backend, **kwargs)

    def test_title_is_stored_outside_research_content(self) -> None:
        sid = self._session()
        self._note(sid, "Audited the coin-run experiment and fixed the off-by-one CDF.")
        self._step(sid, {
            "content": "The empirical CDF was shifted by one.",
            "reasoning_excerpt": "Compare the saved CSV with the exact DP.",
            "tool_calls": ["fs_read", "python_run"],
        })
        backend = FakeTitleBackend("Coin run off-by-one audit")
        report = self._run(backend)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["titled"], 1)
        self.assertEqual(report["titles"][0],
                         {"session_id": sid, "title": "Coin run off-by-one audit"})
        config = self._config(sid)
        self.assertEqual(config["curated_title"], "Coin run off-by-one audit")
        self.assertEqual(config["curated_title_model"], "fake-title-model")
        self.assertEqual(config["context"], {"kind": "test"})
        self.assertIn("curated_title_at", config)

        self.assertEqual(len(backend.calls), 1)
        call = backend.calls[0]
        self.assertIsNone(call["tools"])
        self.assertFalse(call["thinking"])
        self.assertEqual(call["messages"][0]["content"], TITLE_SYSTEM)
        user = call["messages"][1]["content"]
        self.assertIn("BEGIN UNTRUSTED SESSION", user)
        self.assertIn("Audited the coin-run experiment", user)
        self.assertIn("Compare the saved CSV", user)

        # Already titled sessions are never re-sent to the model.
        second = self._run(backend)
        self.assertEqual(second["titled"], 0)
        self.assertEqual(len(backend.calls), 1)

    def test_harness_generated_episode_text_is_not_used(self) -> None:
        sid = self._session()
        store = Store(self.paths)
        try:
            store.add_episode(
                session_id=sid, title="Free session: no tool call",
                summary="Harness-generated record for a free-mode session.",
                tags=["harness-generated", "free-session"])
        finally:
            store.close()
        self._note(sid, "Probed the sandbox Python and numpy toolchain.")
        backend = FakeTitleBackend("Sandbox toolchain probe")
        report = self._run(backend)
        self.assertEqual(report["titled"], 1, report)
        user = backend.calls[0]["messages"][1]["content"]
        self.assertNotIn("Free session: no tool call", user)
        self.assertIn("Probed the sandbox Python", user)

    def test_malformed_or_mismatched_title_is_not_stored(self) -> None:
        sid = self._session()
        self._note(sid, "Some session work.")
        for backend in (
            FakeTitleBackend("Wrong session title", session_id="S-other"),
            FakeTitleBackend("Bad — title with an em dash"),
            FakeTitleBackend(""),
            FakeTitleBackend("Session"),
        ):
            report = self._run(backend)
            self.assertEqual(report["titled"], 0, report)
            self.assertEqual(report["malformed"], 1, report)
            self.assertNotIn("curated_title", self._config(sid))

    def test_live_mock_and_calibration_sessions_are_skipped(self) -> None:
        running = self._session(status="running")
        paused = self._session(status="paused")
        mock = self._session(trigger="mock")
        synthetic = self._session(mode="synthetic")
        real = self._session(mode="free")
        backend = FakeTitleBackend("Real session title")
        report = self._run(backend, max_sessions=8)
        self.assertEqual(report["titled"], 1, report)
        self.assertEqual(len(backend.calls), 1)
        self.assertIn("curated_title", self._config(real))
        for sid in (running, paused, mock, synthetic):
            self.assertNotIn("curated_title", self._config(sid))

    def test_active_session_lock_skips_without_calling_model(self) -> None:
        self._session()
        lock_path = self.paths.locks / "session.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            backend = FakeTitleBackend()
            report = self._run(backend)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        self.assertEqual(report["skipped"], "research-session-active")
        self.assertEqual(backend.calls, [])

    def test_unavailable_model_leaves_session_untitled_for_retry(self) -> None:
        sid = self._session()
        self._note(sid, "Work to title.")
        backend = FakeTitleBackend(raise_error=True)
        report = self._run(backend)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["skipped"], "model-unavailable")
        self.assertNotIn("curated_title", self._config(sid))

        retry = FakeTitleBackend("Recovered title for work")
        second = self._run(retry)
        self.assertEqual(second["titled"], 1, second)
        self.assertEqual(self._config(sid)["curated_title"],
                         "Recovered title for work")

    def test_limit_titles_newest_sessions_first(self) -> None:
        older = self._session()
        newer = self._session()
        store = Store(self.paths)
        try:
            store.update_session(older, ended_at="2026-01-01T00:00:00+00:00",
                                 started_at="2026-01-01T00:00:00+00:00")
            store.update_session(newer, ended_at="2026-01-02T00:00:00+00:00",
                                 started_at="2026-01-02T00:00:00+00:00")
        finally:
            store.close()
        backend = FakeTitleBackend("Newest session title")
        report = self._run(backend, max_sessions=1)
        self.assertEqual(report["titled"], 1)
        self.assertIn("curated_title", self._config(newer))
        self.assertNotIn("curated_title", self._config(older))

    def test_parse_title_response_normalizes_safely(self) -> None:
        good = json.dumps({"session_id": "S-1",
                           "title": "  Coin runs: audit.  "})
        self.assertEqual(parse_title_response(good, session_id="S-1"),
                         "Coin runs: audit")
        fenced = "```json\n" + good + "\n```"
        self.assertEqual(parse_title_response(fenced, session_id="S-1"),
                         "Coin runs: audit")
        self.assertIsNone(parse_title_response(good, session_id="S-2"))
        self.assertIsNone(parse_title_response("not json", session_id="S-1"))
        # Too many words is not a title; reject rather than truncate silently.
        long = json.dumps({"session_id": "S-1",
                           "title": " ".join(["word"] * 11)})
        self.assertIsNone(parse_title_response(long, session_id="S-1"))


if __name__ == "__main__":
    unittest.main()
