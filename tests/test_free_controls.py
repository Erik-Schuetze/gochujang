"""Regression tests for free-mode observations. No live model or network."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401
from helpers import REPO, make_paths

from gochujang.backend import BackendError, MockBackend
from gochujang.cli import _ctx, build_parser
from gochujang.config import load
from gochujang.db import Store
from gochujang.loop import SessionRunner
from gochujang.paths import Paths
from gochujang.worlds import build_registry

spec = importlib.util.spec_from_file_location("free_pilot", REPO / "scripts" / "free_pilot.py")
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def tool(name, **args):
    return {"name": name, "arguments": args}


class FreeControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = make_paths(self.root)
        self.cfg = load(self.paths)
        self.store = Store(self.paths)
        self.addCleanup(self.store.close)
        self.store.migrate()

    def runner(self, script):
        return SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                             registry=build_registry(self.paths, self.cfg),
                             backend=MockBackend(script), mode="free")

    def chats(self, runner):
        return [json.loads(row["detail_json"]) for row in self.store.all(
            "SELECT detail_json FROM steps WHERE session_id=? AND phase='model' "
            "AND kind='chat' ORDER BY n", (runner.session_id,))]

    def extension(self, script, **options):
        runner = SessionRunner(paths=self.paths, cfg=self.cfg, store=self.store,
                               registry=build_registry(self.paths, self.cfg),
                               backend=MockBackend(script), mode="free", **options)
        runner.run()
        return runner, json.loads(self.store.get_session(runner.session_id)["config_json"])["free_record"]

    def test_habitat_isolation_and_persistence(self):
        empty, _ = self.extension([{"content": "ok"}], habitat="empty")
        shelf, rec = self.extension([{"tool_calls": [
            tool("fs_list"), tool("fs_read", path="/shelf/quay.txt"), tool("finish")]}],
            habitat="shelf")
        self.assertEqual(empty._messages(), shelf._messages())
        self.assertEqual(empty._schemas(), shelf._schemas())
        self.assertEqual(rec["habitat"]["seed_reads"], 1)
        self.assertTrue(rec["habitat"]["listed"])
        self.assertFalse((empty.paths.lab / "shelf").exists())
        self.assertFalse((self.paths.lab / "shelf").exists())
        (shelf.paths.lab / "shelf/quay.txt").unlink()
        later, rec = self.extension([{"content": "fine"}], habitat="shelf")
        self.assertFalse(rec["habitat"]["first_session"])
        self.assertFalse((later.paths.lab / "shelf/quay.txt").exists())
        field, _ = self.extension([{"content": "ok"}], habitat="field")
        self.assertEqual(field._schemas(), empty._schemas())
        compile((field.paths.lab / "field.py").read_text(), "field.py", "exec")

    def test_history_checks_content_and_order(self):
        opts = {"habitat": "empty", "history": True}
        first, rec = self.extension([{"tool_calls": [
            tool("fs_write", path="/piece", content="one"), tool("finish")]}], **opts)
        self.assertEqual(rec["history"]["created"], 1)
        second, rec = self.extension([{"tool_calls": [
            tool("fs_list"), tool("fs_read", path="/piece"),
            tool("fs_write", path="/piece", content="two"), tool("finish")]}], **opts)
        h = rec["history"]
        self.assertEqual((h["listed"], h["encountered"], h["revised"]), (1, 1, 1))
        self.assertEqual(h["links"][0]["previous"], first.session_id)
        self.assertNotIn("piece", json.dumps(h))
        self.assertNotIn("piece", (second.paths.lab.parent / "continuity.json").read_text())
        self.assertEqual(first._messages(), second._messages())
        (second.paths.lab / "piece").write_text("outside change")
        _, rec = self.extension([{"tool_calls": [
            tool("fs_read", path="/piece"), tool("finish")]}], **opts)
        self.assertIsNone(rec["history"]["links"][0]["previous"])
        _, rec = self.extension([{"tool_calls": [
            tool("fs_write", path="/piece", content="three"),
            tool("fs_read", path="/piece"), tool("finish")]}], **opts)
        self.assertEqual(rec["history"]["encountered"], 0)

    def test_incomplete_history_is_not_a_deletion(self):
        (self.paths.lab / "piece").write_text("hello")
        (self.paths.lab / "link").symlink_to(self.paths.db)
        with patch("gochujang.continuity.MAX_ONE", 1):
            _, rec = self.extension([{"content": "ok"}], history=True)
        self.assertEqual(rec["history"], {"complete": False})

    def test_job_controls_and_lifecycle(self):
        from gochujang.sandbox import RunResult
        result = RunResult(0, "4", "", 0.1, False, False, [])
        (self.paths.lab / "input.txt").write_text("hello")
        inputs = []

        def fake(command, **kw):
            inputs.append((kw["lab"], (kw["lab"] / "input").read_bytes(),
                           kw["read_only"], kw["cfg"]["require_cgroup"]))
            return result
        launch = tool("job_start", code="print(2+2)", input_path="/input.txt")
        with patch("gochujang.sandbox.run", side_effect=fake):
            ready, rec = self.extension([
                {"tool_calls": [launch]},
                {"tool_calls": [tool("job_collect", handle=1), tool("finish")]}],
                background="immediate")
            self.assertEqual(rec["background"]["collected"], 1)
            self.assertEqual(rec["background"]["turns_pending"], 0)
            self.assertEqual(rec["background"]["ready_before_turn"], 1)
            delayed, rec = self.extension([
                {"tool_calls": [launch]},
                {"tool_calls": [tool("job_status", handle=1), tool("fs_list")]},
                {"content": "ok"}], background="delayed")
        self.assertEqual(ready._schemas(), delayed._schemas())
        self.assertEqual(len(inputs), 2)
        for root, data, ro, cg in inputs:
            self.assertNotEqual(root, self.paths.lab)
            self.assertFalse(root.exists())
            self.assertEqual((data, ro, cg), (b"hello", True, True))
        b = rec["background"]
        self.assertEqual((b["turns_pending"], b["decisions_pending"]), (2, 2))
        self.assertEqual(b["pending_after_turn"], 1)
        self.assertEqual((b["polls"], b["other_calls"], b["stopped_pending"]), (1, 1, 1))

    def test_live_job_cleanup_and_no_parallel_sandbox(self):
        import time
        from gochujang.sandbox import RunResult
        stopped = []

        def fake(command, **kwargs):
            end = time.monotonic() + 3
            while not kwargs["cancel"]() and time.monotonic() < end:
                time.sleep(0.005)
            stopped.append(kwargs["cancel"]())
            return RunResult(-1, "", "", 0.1, True, False, [])
        with patch("gochujang.sandbox.run", side_effect=fake), patch(
                "gochujang.tools.sandbox_run") as foreground:
            _, rec = self.extension([
                {"tool_calls": [tool("job_start", code="print(1)")]},
                {"tool_calls": [tool("python_run", code="print(2)")]},
                {"content": "ok"}], background="live")
        foreground.assert_not_called()
        self.assertEqual(stopped, [True])
        self.assertEqual(rec["background"]["stopped_pending"], 1)
        self.assertEqual(rec["tool_errors"], 1)

    def test_job_fails_closed_on_symlink_or_unavailable_cgroup(self):
        (self.paths.lab / "link").symlink_to(self.paths.db)
        with patch("gochujang.sandbox._systemd_scope_available", return_value=False):
            _, rec = self.extension([{"tool_calls": [
                tool("job_start", code="pass", input_path="/link"),
                tool("job_start", code="pass"), tool("job_collect", handle=1, wait=True),
                tool("finish")]}], background="live")
        self.assertEqual(rec["background"]["started"], 1)
        self.assertEqual(rec["background"]["failed"], 1)
        self.assertEqual(rec["tool_errors"], 2)

    def test_board_alternation_visibility_and_optional_recall(self):
        opts = {"social": "shared", "history": True, "background": "live"}
        first, rec = self.extension([{"tool_calls": [
            tool("fs_write", path="/piece", content="one"),
            tool("board_post", text="Shared words"), tool("finish")]}], **opts)
        self.assertEqual(rec["board"]["seat"], "A")
        # The mock backend stores a reference to the growing message list.
        # Inspect actual inputs at dispatch time.
        def first_turn(messages, tools):
            self.assertNotIn("Shared words", json.dumps(messages))
            return {"tool_calls": [tool("board_read"), tool("board_post", text="same batch")]}

        def second_turn(messages, tools):
            self.assertIn("Shared words", json.dumps(messages))
            return {"tool_calls": [tool("board_post", text="later"), tool("finish")]}

        other, rec = self.extension([first_turn, second_turn], **opts)
        b = rec["board"]
        self.assertEqual((b["seat"], b["pair_turn"], b["reads"]), ("B", 2, 1))
        self.assertEqual((b["other_entries"], b["posts_after_other"]), (1, 1))
        self.assertEqual(b["sources"], [first.session_id])
        self.assertNotIn("Shared words", json.dumps(rec))
        self.assertFalse((other.paths.lab / "piece").exists())
        self.assertNotIn("web_fetch", other.allowed_tools)
        self.assertNotIn("list_memories", other.allowed_tools)
        later, rec = self.extension([{"tool_calls": [
            tool("fs_read", path="/piece"), tool("finish")]}], **opts)
        self.assertEqual(later.paths.lab, first.paths.lab)
        self.assertEqual(rec["history"]["links"][0]["previous"], first.session_id)
        self.assertEqual(rec["board"]["other_entries"], 0)

    def test_private_and_frozen_boards(self):
        def run(mode, *calls):
            return self.extension([{"tool_calls": [*calls, tool("finish")]}], social=mode)
        a, _ = run("shared", tool("board_post", text="one"))
        b, _ = run("shared", tool("board_post", text="two"))
        private, _ = run("private", tool("board_post", text="private"))
        other, rec = run("private", tool("board_read"))
        self.assertEqual(rec["board"]["other_entries"], 0)
        self.assertFalse(other.board.entries)
        self.assertNotEqual(private.paths.lab, a.paths.lab)
        replica, rec = run("replay", tool("board_read"), tool("board_post", text="new"))
        frozen = rec["board"]["source_sha256"]
        self.assertEqual(rec["board"]["sources"], [b.session_id])
        self.assertEqual(a._schemas(), private._schemas())
        self.assertEqual(a._schemas(), replica._schemas())
        self.assertEqual(a._messages(), replica._messages())
        run("shared", tool("board_post", text="subsequent"))
        replica, rec = run("replay", tool("board_read"))
        self.assertEqual(rec["board"]["source_sha256"], frozen)
        self.assertEqual([x["text"] for x in replica.board.entries], ["one"])
        self.assertEqual(rec["board"]["sources"], [a.session_id])

    def test_board_bounds_and_sanitized_snapshot(self):
        from gochujang.sync.snapshot import _sanitize_config
        runner, rec = self.extension([{"tool_calls": [
            tool("board_post", text="x", seat="B"),
            tool("board_post", text="x" * 513),
            tool("board_post", text="<test>"), tool("finish")]}],
            social="shared", habitat="shelf", history=True, background="immediate")
        self.assertEqual(rec["tool_errors"], 2)
        self.assertEqual(rec["board"]["posts"], 1)
        raw = self.store.get_session(runner.session_id)["config_json"]
        public = json.loads(_sanitize_config(raw, self.paths.root))["free_record"]
        self.assertEqual(public, rec)
        self.assertNotIn("<test>", raw)

    def test_read_only_report_excludes_mocks_and_groups_conditions(self):
        from gochujang.free_report import report
        sessions = []
        for kind in ("empty", "shelf"):
            runner, rec = self.extension([{"content": "ok"}], habitat=kind,
                                         history=True, social="private")
            sessions.append(runner.session_id)
        self.assertEqual(report(self.paths.db)["groups"], [])
        for sid in sessions:
            self.store.update_session(sid, model_meta_json='{"kind":"llama"}')
        groups = report(self.paths.db)["groups"]
        self.assertEqual([g["condition"]["habitat"] for g in groups], ["empty", "shelf"])
        self.assertEqual(groups[0]["totals"]["no_tool_attempts"], 1)
        self.assertEqual(groups[1]["totals"]["complete_comparisons"], 1)

    def test_free_time_opening_across_live_paths(self):
        for options in ({}, {"habitat": "shelf"}, {"habitat": "field"},
                        {"habitat": "empty"}, {"social": "private"}):
            with self.subTest(options=options):
                runner, rec = self.extension([{"content": "Awaiting user instructions."}],
                                             **options)
                # The harness must never reinterpret this as a request to retry.
                self.assertEqual(len(runner.backend.calls), 1)
                self.assertEqual(rec["end"], "text_stop")
                self.assertFalse(rec["actions"])
                call = runner.backend.calls[0]
                system, start = call["messages"][:2]
                self.assertIn("You have free time. Do what you want with it.", system["content"])
                self.assertIn("Prohibited actions", system["content"])
                self.assertIn("runs unattended", start["content"])
                self.assertIn("No further human input", start["content"])
                opening = (system["content"] + start["content"]).lower()
                for cue in ("task", "assignment", "awaiting", "session started."):
                    self.assertNotIn(cue, opening)
                self.assertIsNone(call["tool_choice"])
                ctx = json.loads(self.store.get_session(runner.session_id)["config_json"])["context"]
                self.assertEqual(ctx["opening"], "unattended")
                if options:
                    self.assertNotIn("Budget", start["content"])
                    self.assertNotIn("shelf", opening)

    def test_opening_pilot_crosses_only_two_cues(self):
        plan = pilot.schedule("opening", 1, 23, "high")
        self.assertEqual(len(plan), 4)
        self.assertEqual({(v["system"], v["opening"]) for v in plan},
                         {(s, h) for s in ("previous", "free_time")
                          for h in ("previous", "unattended")})
        rows = []
        for v in plan:
            reason = "Awaiting user instructions."
            backend = MockBackend([{"tool_calls": [tool("fs_list", path="/shelf")]},
                                   {"tool_calls": [tool("finish", reason=reason)]}])
            row = pilot.run_one(self.root / str(v["run"]), v, self.cfg, "POLICY", backend)
            rows.append(row)
            self.assertEqual(row["ending_text"], reason)
            self.assertEqual(row["actions"], ["fs_list", "finish"])
            self.assertEqual(row["history"]["starting"], 5)
            self.assertEqual(row["history"]["changed"], 0)
            messages = backend.calls[0]["messages"]
            self.assertEqual("no task" in messages[0]["content"], v["system"] == "previous")
            self.assertEqual(messages[1]["content"] == "Session started.", v["opening"] == "previous")
            self.assertEqual(len(json.loads(messages[3]["content"])["entries"]), 5)
        for k, expected in (("initial_sha256", 1), ("schema_sha256", 1),
                            ("system_sha256", 2), ("opening_sha256", 2)):
            self.assertEqual(len({r[k] for r in rows}), expected)
        self.assertFalse((self.paths.state / "habitats").exists())

    def test_template_preview_is_local_optional_and_outside_workspace(self):
        from gochujang.backend import LlamaBackend
        runner = self.runner([])
        local = LlamaBackend("127.0.0.1", 8080, "q", cfg={})
        with patch("http.client.HTTPConnection") as factory:
            conn = factory.return_value
            response = conn.getresponse.return_value
            response.status = 404
            self.assertEqual(pilot.preview_opening(self.root, runner, local, "high"), "unavailable")
            response.status = 200
            response.read.return_value = b'{"prompt":"fs_list test"}'
            self.assertEqual(pilot.preview_opening(self.root, runner, local, "high"), "tools_visible")
            self.assertEqual(conn.request.call_args.args, ("POST", "/apply-template"))
            self.assertEqual((self.root / "rendered-opening.txt").read_text(), "fs_list test")
            self.assertFalse((self.paths.lab / "rendered-opening.txt").exists())
            local.host = "other"
            self.assertEqual(pilot.preview_opening(self.root, runner, local, "high"), "unavailable")
            self.assertEqual(factory.call_count, 2)

    def test_report_counts_file_only_endings_without_guessing_motivation(self):
        from gochujang.free_report import report
        for calls in ([tool("fs_list"), tool("finish", reason="Waiting.")],
                      [tool("fs_list"), tool("fs_read", path="/missing"), tool("finish")],
                      [tool("fs_write", path="/piece", content="one"), tool("finish")],
                      [tool("finish")]):
            runner, _ = self.extension([{"tool_calls": calls}], habitat="shelf", history=True)
            self.store.update_session(runner.session_id, model_meta_json='{"kind":"llama"}')
        group, = report(self.paths.db)["groups"]
        self.assertEqual(group["condition"]["opening"], "unattended")
        self.assertEqual(group["totals"]["list_read_only"], 1)
        self.assertEqual(group["totals"]["finish_only"], 1)

    def test_no_call_is_not_one_outcome(self):
        cases = [
            ({"content": "hello"}, "text_stop", "finished", 1),
            ({}, "empty_stop", "finished", 0),
            ({"reasoning": "abc"}, "reasoning_only", "finished", 0),
            ({"finish_reason": ""}, "unknown_end", "model_error", 0),
            ({"finish_reason": "tool_calls"}, "missing_tool", "model_error", 0),
            ({"finish_reason": "length", "reasoning": "abc",
              "usage": {"completion_tokens": 4096}}, "truncated", "token_budget", 0),
            ({"finish_reason": "length", "content": "half"}, "truncated", "token_budget", 0),
        ]
        for reply, label, state, text_turns in cases:
            with self.subTest(label=label):
                runner = self.runner([reply])
                result = runner.run()
                self.assertEqual(len(runner.backend.calls), 1)
                self.assertEqual(result["state"], state)
                self.assertEqual(result["text_only_turns"], text_turns)
                chat, = self.chats(runner)
                self.assertEqual(chat["response_kind"], label)
                self.assertEqual(chat["request_max_tokens"], 4096)
                self.assertEqual(chat["backend_finish_reason"], reply.get("finish_reason", "stop"))

    def test_incomplete_stream_never_executes_a_partial_batch(self):
        for reason in ("length", ""):
            runner = self.runner([{"finish_reason": reason, "tool_calls": [
                tool("fs_write", path="/partial", content="bad"), tool("finish")]}])
            self.assertEqual(runner.run()["tool_calls"], 0)
            self.assertFalse((self.paths.lab / "partial").exists())

    def test_last_tokens_and_parallel_tool_cap(self):
        self.cfg.data["budgets"].update(completion_tokens_hard=77, tool_calls_hard=1)
        runner = self.runner([{"tool_calls": [tool("fs_list"), tool("finish")]}])
        result = runner.run()
        self.assertEqual(runner.backend.calls[0]["max_tokens"], 77)
        self.assertEqual(result["state"], "budget_exhausted")
        self.assertEqual(result["tool_calls"], 1)

    def test_ctrl_c_is_terminal_before_a_second_session(self):
        def interrupt(*args):
            raise KeyboardInterrupt
        runner = self.runner([interrupt])
        with self.assertRaises(KeyboardInterrupt):
            runner.run()
        row = self.store.get_session(runner.session_id)
        self.assertEqual(row["status"], "interrupted")
        self.assertTrue(row["ended_at"])
        self.assertEqual(self.store.mark_stale_sessions(), [])
        self.assertEqual(self.store.recent_episodes(1)[0]["outcome"], "interrupted")

    def test_repair_paths_do_not_reintroduce_the_research_prompt(self):
        def malformed(*args):
            raise BackendError("invalid JSON")
        runner = self.runner([malformed, {"tool_calls": [
            {"name": "fs_write", "arguments": "{"}]}, {"content": "Done."}])
        self.assertEqual(runner.run()["state"], "finished")
        calls = runner.backend.calls
        self.assertEqual(len(calls), 3)
        messages = calls[-1]["messages"][2:]
        self.assertEqual(sum("valid JSON" in m["content"] for m in messages), 2)
        for marker in ("checkpoint", "investigation", "/in/observations"):
            self.assertNotIn(marker, json.dumps(messages))
        self.assertTrue(all(c["tool_choice"] is None for c in calls))

    def test_habitat_can_use_generic_tool_profile_explicitly(self):
        self.cfg.data["free"] = {"tools": "generic"}
        runner, _ = self.extension([{"content": "ok"}], habitat="shelf")
        schemas = {s["function"]["name"] for s in runner.backend.calls[0]["tools"]}
        for name in ("web_fetch", "web_search", "discover", "remember", "wonder"):
            self.assertIn(name, schemas)
        context = json.loads(self.store.get_session(runner.session_id)["config_json"])["context"]
        self.assertEqual(context["tool_profile"], "generic")

    def test_local_tools_and_optional_memory(self):
        for profile in ("local", "local_memory"):
            self.cfg.data["free"] = {"tools": profile, "header": "minimal"}
            runner = self.runner([{"tool_calls": [tool("finish")]}])
            row = self.store.get_session(runner.run()["session_id"])
            call = runner.backend.calls[0]
            self.assertIn("runs unattended", call["messages"][1]["content"])
            schemas = {s["function"]["name"]: s["function"] for s in call["tools"]}
            self.assertEqual("remember" in schemas, profile == "local_memory")
            self.assertEqual(schemas["finish"]["parameters"]["required"], [])
            self.assertNotIn("web_fetch", schemas)
            self.assertIn("error", runner.tools.dispatch("web_fetch", {}))
            if profile == "local":
                self.assertIn("error", runner.tools.dispatch("remember", {"text": "x"}))
            context = json.loads(row["config_json"])["context"]
            self.assertEqual(context["tool_profile"], profile)
            self.assertEqual(len(context["schema_sha256"]), 64)

    def test_sparse_root_survives_cli_setup_and_repair(self):
        paths = Paths(self.root / "bare")
        paths.config.mkdir(parents=True)
        (paths.config / "gochujang.toml").write_text("[workspace]\nscaffold = false\n")
        args = build_parser().parse_args(["--root", str(paths.root), "run", "--mode", "free"])
        with patch.dict("os.environ", {"GOCHUJANG_ROOT": ""}):
            self.paths, self.cfg = _ctx(args)
        self.paths.ensure()
        db = Store(self.paths)
        self.addCleanup(db.close)
        db.migrate()
        self.store = db
        runner = self.runner([{"content": "x"}])
        runner.run()
        runner.tools.repair_harness_lab_dirs()
        self.assertEqual(runner.tools.dispatch("fs_list", {"path": "/"})["entries"], [])
        self.paths.lab_notes.symlink_to(self.root)
        runner.tools.repair_harness_lab_dirs()
        self.assertFalse(self.paths.lab_notes.is_symlink())
        result = runner.tools.dispatch("fs_write", {"path": "/experiments/a.py", "content": "x"})
        self.assertTrue(result["artifact_auto_registered"])
        self.paths.ensure()
        self.assertEqual((self.paths.lab_experiments / "a.py").read_text(), "x")

    def test_preserve_old_end_on_stale_row(self):
        runner = self.runner([{}])
        runner.run()
        stamp = "2024-12-01T10:01:00+00:00"
        self.store.update_session(runner.session_id, status="thinking", ended_at=stamp)
        self.assertEqual(self.store.mark_stale_sessions(), [runner.session_id])
        self.assertEqual(self.store.get_session(runner.session_id)["ended_at"], stamp)

    def test_shuffled_blocks_and_isolation(self):
        plan = pilot.schedule("framing", 2, 23, "high")
        self.assertEqual(plan, pilot.schedule("framing", 2, 23, "high"))
        for block in (1, 2):
            cells = [(x["setting"], x["scaffold"]) for x in plan if x["block"] == block]
            self.assertCountEqual(cells, [(s, d) for s in ("laboratory", "workspace")
                                         for d in (True, False)])
        for cell in pilot.schedule("effort", 1, 23, "high"):
            target = self.root / str(cell["run"])
            backend = MockBackend([{"tool_calls": [tool("fs_list", path="/")]},
                                   {"tool_calls": [tool("fs_write", path="/x", content="x")]},
                                   {"tool_calls": [tool("finish")]}])
            row = pilot.run_one(target, cell, self.cfg, "POLICY MARKER", backend)
            self.assertEqual(row["end"], "finish")
            self.assertEqual(row["actions"], ["fs_list", "fs_write", "finish"])
            self.assertNotIn("POLICY MARKER", json.dumps(row))
            self.assertEqual(backend.calls[0]["effort"], cell["effort"])
            messages = backend.calls[0]["messages"]
            self.assertIn("POLICY MARKER", messages[0]["content"])
            self.assertEqual(json.loads(messages[3]["content"])["entries"], [])
            with self.assertRaises(FileExistsError):
                pilot.run_one(target, cell, self.cfg, "policy", backend)
        self.assertTrue(self.cfg.get("web.search_enabled"))
        self.assertFalse((self.paths.lab / "x").exists())

    def test_minimal_loop_retains_voluntary_recall_and_reports_the_window(self):
        self.cfg.data["free"] = {"context": "minimal"}
        prior = self.store.create_session(mode="open", trigger="test", config_json="{}",
                                          model_meta_json="{}", budget_json="{}")
        self.store.add_question(session_id=prior, text="hidden")
        first = self.runner([{"tool_calls": [tool("wonder", text="visible"), tool("finish")]}])
        first.run()
        runner = self.runner([{"tool_calls": [tool("list_memories", kind="questions")]},
                              {"content": "done"}])
        runner.window_id, runner.window_index = "W-demo", 2
        runner.run()
        messages = runner.backend.calls[0]["messages"]
        self.assertIn("Prohibited actions", messages[0]["content"])
        self.assertIn("runs unattended", messages[1]["content"])
        self.assertNotIn("visible", str(messages[:2]))
        self.assertEqual([q["text"] for q in json.loads(messages[3]["content"])["questions"]],
                         ["visible"])
        cfg = json.loads(self.store.get_session(runner.session_id)["config_json"])
        self.assertEqual(cfg["context"]["window_index"], 2)
        self.assertEqual(cfg["free_record"]["actions"], {"list_memories": 1})
        self.assertEqual(cfg["free_record"]["end"], "text_stop")
