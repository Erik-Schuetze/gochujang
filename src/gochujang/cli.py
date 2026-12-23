"""Command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import calibration, config as config_mod, util
from .backend import LlamaBackend, MockBackend
from .db import Store
from .doctor import run_doctor
from .loop import SessionRunner, session_lock
from .mock_session import demo_responses
from .paths import get_paths
from .server import ServerManager
from .status import build_status, render_markdown
from .worlds import SyntheticWorld, build_registry


def _ctx(args):
    paths = get_paths(getattr(args, "root", None))
    cfg = config_mod.load(paths)
    if getattr(args, "free_context", None):
        cfg.data.setdefault("free", {})["context"] = args.free_context
    if getattr(args, "free_tools", None):
        cfg.data.setdefault("free", {})["tools"] = args.free_tools
    minimal = (cfg.get("free.context") == "minimal"
               and getattr(args, "mode", "free") == "free")
    if getattr(args, "habitat", None) or cfg.get("workspace.scaffold", not minimal) is False:
        paths = replace(paths, scaffold=False)
    if getattr(args, "max_turns", None):
        cfg.data.setdefault("session", {})["max_model_turns"] = int(args.max_turns)
    return paths, cfg


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {text!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _non_negative_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _wait_between_sessions(paths, seconds: float) -> bool:
    """Sleep between sessions, noticing STOP/PAUSE within a few seconds."""
    deadline = time.monotonic() + seconds
    while True:
        if paths.stop_flag.exists() or paths.pause_flag.exists():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(5.0, remaining))


def _publish(paths) -> None:
    try:
        from .sync.trigger import launch_after_session

        launch_after_session(paths)
    except Exception:  # noqa: BLE001 - never affect the session
        pass


# --------------------------------------------------------------------------
def cmd_init(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    store = Store(paths)
    version = store.migrate()
    integrity = store.integrity()
    store.close()
    _print_json({"ok": integrity == "ok", "root": str(paths.root),
                 "db": str(paths.db), "schema_version": version,
                 "integrity": integrity})
    return 0 if integrity == "ok" else 1


def cmd_doctor(args) -> int:
    paths, cfg = _ctx(args)
    result = run_doctor(paths, cfg, include_network=not args.no_network,
                        include_sandbox=not args.no_sandbox)
    if args.json:
        _print_json(result)
    else:
        print(f"gochujang doctor — {'OK' if result['ok'] else 'FAILED'}")
        for c in result["checks"]:
            mark = "ok" if c["ok"] else ("FAIL" if c["required"] else "warn")
            print(f"  [{mark:4}] {c['name']}: {c['detail']}")
    return 0 if result["ok"] else 1


def cmd_probe(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    from .probe import run_probe

    result = run_probe(paths, cfg, attach=args.attach, keep=args.keep)
    tests = result.get("tests", {})
    _print_json({
        "ok": True,
        "native_tool_calls": bool(tests.get("native_tool", {}).get("tool_calls")),
        "forced_tool_calls": bool(tests.get("forced_tool", {}).get("tool_calls")),
        "xml_fallback": bool(tests.get("xml_fallback", {}).get("fallback_parsed")),
        "docs": "docs/MODEL_CAPABILITIES.md",
        "state": "state/probe.json",
    })
    return 0


def cmd_serve(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    manager = ServerManager(paths, cfg.get("server", {}))
    if args.attach:
        _print_json(manager.attach())
        return 0
    result = manager.start(wait=True)
    _print_json(result)
    return 0


def cmd_stop(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    util.atomic_write(paths.stop_flag, util.now_iso() + "\n")
    manager = ServerManager(paths, cfg.get("server", {}))
    stopped = manager.stop(force=args.force)
    _print_json({"stop_flag": "set", "server": stopped})
    return 0


def cmd_pause(args) -> int:
    paths, _ = _ctx(args)
    paths.ensure()
    util.atomic_write(paths.pause_flag, util.now_iso() + "\n")
    print("paused (takes effect between steps; remove with `gochujang resume`)")
    return 0


def cmd_resume(args) -> int:
    paths, _ = _ctx(args)
    paths.ensure()
    for flag in (paths.pause_flag, paths.stop_flag):
        try:
            flag.unlink()
        except OSError:
            pass
    print("resumed")
    return 0


def cmd_free_report(args) -> int:
    from .free_report import report
    paths = get_paths(getattr(args, "root", None))
    _print_json(report(paths.db, by_window=args.by_window))
    return 0


def cmd_run(args) -> int:
    if getattr(args, "background", None) and (args.mode != "free" or args.mock):
        raise ValueError("--background requires non-mock free mode")
    if getattr(args, "history", False) and (args.mode != "free" or args.mock):
        raise ValueError("--history requires non-mock free mode")
    if getattr(args, "social", None):
        args.habitat = args.habitat or "empty"
    if getattr(args, "habitat", None):
        if args.mode != "free" or args.free_context == "standard" or args.mock:
            raise ValueError("--habitat requires non-mock free mode and minimal framing")
        args.free_context = "minimal"
    if getattr(args, "free_context", None) and args.mode != "free":
        raise ValueError("--free-context requires --mode free")
    if getattr(args, "free_tools", None) and args.mode != "free":
        raise ValueError("--free-tools requires --mode free")
    paths, cfg = _ctx(args)
    paths.ensure()
    store = Store(paths)
    store.migrate()
    # Ordinary exploration gets a deliberately small surface: the synthetic
    # calibration instrument and routine host telemetry are opt-in.  A
    # synthetic-mode session is the instrument's intended context; the
    # config flag is for an operator who explicitly needs the old surface.
    # The scripted mock session is harness plumbing, not exploration: it uses
    # the synthetic world deliberately, so keep its long-standing surface.
    include_synthetic = (
        args.mock
        or args.mode == "synthetic"
        or (args.mode != "free"
            and bool(cfg.get("synthetic.available_in_open", False))))
    include_host_diagnostics = (
        args.mock
        or (args.mode != "free"
            and bool(cfg.get("local.diagnostics_in_open", False))))
    registry = build_registry(
        paths, cfg, include_synthetic=include_synthetic,
        include_host_diagnostics=include_host_diagnostics)
    manager = ServerManager(paths, cfg.get("server", {}))
    started = False
    backend = None
    # 0 means "until Ctrl+C, STOP, or PAUSE".
    limit = 0 if args.loop else int(args.batch or 1)
    states: list[str] = []
    interrupted = False
    try:
        if args.mock:
            backend = MockBackend(demo_responses())
        else:
            if args.attach:
                manager.attach()
            else:
                result = manager.start(wait=True)
                started = bool(result.get("started"))
            backend = LlamaBackend(manager.host, manager.port, manager.alias,
                                   cfg=cfg.get("model", {}))
        # Persist provenance so the Observatory can distinguish scripted plumbing
        # runs from real open-ended model sessions.  Calibration runs are marked
        # by mode=synthetic in the session record.
        trigger = "mock" if args.mock else "cli"
        session = 0
        window_id = util.new_id("W")
        while True:
            if session and (paths.stop_flag.exists() or paths.pause_flag.exists()):
                print("run: stop or pause flag present; no further sessions",
                      file=sys.stderr)
                break
            if session and not args.mock:
                if args.attach:
                    if not manager.healthy():
                        raise RuntimeError("attached model server is no longer healthy")
                elif not manager.healthy():
                    # A long batch should recover from a crashed server instead
                    # of turning every remaining session into a model_error.
                    print("run: model server is not healthy; restarting",
                          file=sys.stderr)
                    result = manager.start(wait=True)
                    started = started or bool(result.get("started"))
            session += 1
            if limit > 1 or limit == 0:
                where = f"{session}/{limit}" if limit else f"{session}"
                print(f"run: session {where}", file=sys.stderr)
            runner = SessionRunner(paths=paths, cfg=cfg, store=store,
                                   backend=backend, registry=registry,
                                   mode=args.mode, trigger=trigger,
                                   background=getattr(args, "background", None),
                                   social=getattr(args, "social", None),
                                   history=getattr(args, "history", False),
                                   habitat=getattr(args, "habitat", None),
                                   window_id=window_id, window_index=session)
            result = runner.run()
            _print_json(result)
            states.append(str(result.get("state")))
            # Between sessions, spend a small bounded budget on public-artifact
            # curation and presentation titles using the already-running model
            # server.  Neither sees a session prompt/tool surface, touches
            # research memory, or changes research behavior; failure only
            # withholds a decision/title.
            if not args.mock and args.mode != "synthetic":
                try:
                    from .artifact_curation import curate_pending_artifacts
                    curate_pending_artifacts(paths, cfg, backend=backend)
                except Exception:  # noqa: BLE001 - never affect research
                    pass
                try:
                    from .session_titles import curate_pending_session_titles
                    curate_pending_session_titles(
                        paths, cfg, backend=backend, store=store)
                except Exception:  # noqa: BLE001 - never affect research
                    pass
            # Best-effort, detached publication after each session.  It never
            # delays or fails the research loop.
            _publish(paths)
            if limit and session >= limit:
                break
            if args.interval > 0:
                if not _wait_between_sessions(paths, args.interval):
                    break
    except KeyboardInterrupt:
        interrupted = True
        print("interrupted", file=sys.stderr)
    except Exception as exc:
        print(f"gochujang run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if started and not args.keep_server:
            manager.stop()
        store.close()
        if interrupted or not states:
            _publish(paths)
    if interrupted:
        return 130
    return 0 if states and all(
        state in ("finished", "completed") for state in states) else 2


def cmd_status(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    if args.file:
        try:
            print(paths.status_json.read_text())
            return 0
        except OSError:
            pass
    store = Store(paths)
    store.migrate()
    status = build_status(paths, store, state="idle")
    if args.json:
        _print_json(status)
    else:
        print(render_markdown(status))
    store.close()
    return 0


def cmd_trail(args) -> int:
    paths, _ = _ctx(args)
    store = Store(paths)
    store.migrate()
    rows = store.recent_episodes(args.limit)
    for e in rows:
        print(f"{e['created_at']}  {e['id']}  {e['title']}")
        print(f"  {e['summary']}")
        if e.get("causal_summary"):
            print(f"  next: {e['causal_summary']}")
    if not rows:
        print("no episodes yet")
    store.close()
    return 0


def cmd_journal(args) -> int:
    paths, _ = _ctx(args)
    from .status import render_journal

    store = Store(paths)
    store.migrate()
    text, sid = render_journal(store, args.session)
    if args.file and (paths.state / "journal.md").exists():
        print((paths.state / "journal.md").read_text())
    else:
        print(text)
    store.close()
    return 0 if sid else 1


def cmd_recover(args) -> int:
    paths, _ = _ctx(args)
    from .loop import record_missing_checkpoint

    store = Store(paths)
    store.migrate()
    sid = args.session
    if not sid:
        row = store.one("SELECT id FROM sessions ORDER BY started_at DESC LIMIT 1")
        sid = row["id"] if row else None
    if not sid:
        print("no sessions to recover", file=sys.stderr)
        store.close()
        return 2
    session = store.get_session(sid)
    eid = record_missing_checkpoint(store, paths, sid,
                                    session["status"] if session else "unknown",
                                    source="recover")
    _print_json({"session_id": sid, "episode_id": eid, "recovered": eid is not None})
    store.close()
    return 0 if eid else 1


def cmd_memory(args) -> int:
    paths, _ = _ctx(args)
    store = Store(paths)
    store.migrate()
    rows = store.search(args.query, limit=args.limit)
    for r in rows:
        print(f"[{r['_kind']}] {r.get('id')}: {r.get('_snippet', '')}")
    if not rows:
        print("no relevant memory (no weak matches)")
    store.close()
    return 0


def cmd_research(args) -> int:
    paths, _ = _ctx(args)
    store = Store(paths)
    store.migrate()
    table = {"questions": "questions", "theories": "theories",
             "experiments": "experiments", "predictions": "predictions"}[args.what]
    order = "created_at DESC"
    rows = store.all(f"SELECT * FROM {table} ORDER BY {order} LIMIT ?", (args.limit,))
    _print_json(rows)
    store.close()
    return 0


def _artifact_rows(store: Store, limit: int | None = None) -> list[dict[str, Any]]:
    sql = ("SELECT id, session_id, name, kind, path, hash, size, source, "
           "content_type, created_at FROM artifacts ORDER BY created_at DESC")
    if limit is not None:
        return store.all(sql + " LIMIT ?", (int(limit),))
    return store.all(sql)


def _artifact_store(paths):
    from .artifact_store import ArtifactStore
    return ArtifactStore(paths.artifact_store)


def _curation_store(paths):
    from .artifact_curation import CurationStore
    return CurationStore(paths.artifact_curation,
                         paths.locks / "artifact-curation.lock")


def _artifact_publication_view(paths, row: dict[str, Any],
                               records: dict[str, dict[str, Any]]
                               ) -> dict[str, Any]:
    store = _artifact_store(paths)
    digest = str(row.get("hash") or "")
    size = row.get("size")
    record = records.get(str(row.get("id"))) or {}
    blob = store.blob_status(digest, size) if digest else "no_hash"
    bound = bool(record.get("sha256")
                 and str(record.get("sha256")).lower() == digest.lower())
    recommendation = str(record.get("recommendation") or "uncurated")
    if record and not bound:
        recommendation = "stale"
    return {
        "recommendation": recommendation,
        "reason": record.get("reason"),
        "exhibition": record.get("exhibition"),
        "curated_at": record.get("curated_at"),
        "source": record.get("source"),
        "hash_bound": bound,
        "blob": blob,
        "retrievable": (blob == "present" and bound
                        and recommendation == "eligible"),
    }


def _print_artifact_list(paths, rows, curation, status: str) -> None:
    records = curation.decisions()
    out = []
    for row in rows:
        publication = _artifact_publication_view(paths, row, records)
        if status != "all" and publication["recommendation"] != status:
            continue
        out.append({**row, "publication": publication})
    _print_json({
        "count": len(out),
        "status": status,
        "artifacts": out,
        "note": ("internal preservation is unconditional; public publication "
                 "requires an eligible, hash-bound curator decision and a "
                 "passing deterministic policy check."),
    })


def _artifact_show(paths, store: Store, args) -> int:
    artifact_id = str(args.artifact_id or "")
    row = store.one(
        "SELECT id, session_id, name, kind, path, hash, size, source, "
        "content_type, created_at FROM artifacts WHERE id=?", (artifact_id,))
    if row is None:
        print(f"unknown artifact: {artifact_id}", file=sys.stderr)
        return 2
    digest = str(row.get("hash") or "")
    max_bytes = max(1, int(args.max_bytes))
    try:
        data = _artifact_store(paths).read_bytes(digest, max_bytes=max_bytes)
    except FileNotFoundError:
        print("protected artifact bytes are missing; run "
              "`gochujang artifacts verify --recover`", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"cannot read protected artifact: {exc}", file=sys.stderr)
        return 1
    from .sync.snapshot import scan_bytes
    hits = scan_bytes(data, f"artifact:{artifact_id}")
    if args.json:
        _print_json({"artifact": row, "content": data.decode("utf-8", "replace"),
                     "truncated": len(data) >= max_bytes,
                     "denylist_hits": hits})
    else:
        print(f"# {row['id']} {row['name']} ({row['size']} bytes, sha256={digest})",
              file=sys.stderr)
        for hit in hits:
            print(f"# WARNING denylist {hit['pattern']}: {hit['excerpt']}",
                  file=sys.stderr)
        sys.stdout.write(data.decode("utf-8", "replace"))
    return 0


def _artifact_verify(paths, store: Store, args) -> int:
    from .artifact_store import recover_registered_artifacts
    rows = [dict(row) for row in store.all(
        "SELECT id, name, path, hash, size FROM artifacts "
        "ORDER BY created_at, id")]
    report = recover_registered_artifacts(
        rows, lab=paths.lab, store=_artifact_store(paths),
        recover=bool(args.recover))
    payload = report.as_dict()
    payload["recovered"] = bool(args.recover)
    payload["ok"] = all(
        entry.status in ("present", "recovered", "recoverable")
        for entry in report.entries)
    _print_json(payload)
    return 0 if payload["ok"] else 1


def _artifact_curate(paths, cfg, store: Store, args) -> int:
    from .artifact_curation import curate_pending_artifacts
    report = curate_pending_artifacts(paths, cfg, max_artifacts=args.limit)
    _print_json(report)
    return 0 if report.get("ok") else 1


def cmd_titles(args) -> int:
    paths, cfg = _ctx(args)
    paths.ensure()
    from .session_titles import curate_pending_session_titles
    report = curate_pending_session_titles(
        paths, cfg, max_sessions=args.limit)
    _print_json(report)
    return 0 if report.get("ok") else 1


def cmd_artifacts(args) -> int:
    paths, cfg = _ctx(args)
    store = Store(paths)
    store.migrate()
    try:
        action = getattr(args, "action", "list") or "list"
        if action == "list":
            _print_artifact_list(paths, _artifact_rows(
                store, args.limit if args.limit is not None else 20),
                _curation_store(paths), args.status)
            return 0
        if action == "show":
            return _artifact_show(paths, store, args)
        if action == "verify":
            return _artifact_verify(paths, store, args)
        if action == "curate":
            return _artifact_curate(paths, cfg, store, args)
        print(f"unknown artifacts action: {action}", file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_config(args) -> int:
    _, cfg = _ctx(args)
    _print_json(cfg.as_dict())
    return 0


def cmd_publish(args) -> int:
    paths, cfg = _ctx(args)
    from .sync.cli import run_command

    return run_command(
        paths, cfg, status=args.status, dry_run=args.dry_run,
        force=args.force, url=args.url, token_file=args.token_file,
        connect_addr=args.connect_addr, attempts=args.attempts,
        timeout_s=args.timeout, trigger=args.trigger)


def cmd_eval(args) -> int:
    if args.what != "synthetic":
        print("only `eval synthetic` is implemented", file=sys.stderr)
        return 2
    result = calibration.run_c1_c2(seed=args.seed)
    _print_json(result)
    return 0 if result["c1_heldout_improvement"] and result["c2_beats_shuffled_control"] else 1


def cmd_promote(args) -> int:
    print("promotion is intentionally not implemented before M3; "
          "no automatic changes to the runtime, prompts, or policy", file=sys.stderr)
    return 2


def cmd_watch(args) -> int:
    paths, _ = _ctx(args)
    try:
        while True:
            if args.json:
                try:
                    print(paths.status_json.read_text(), flush=True)
                except OSError:
                    print("status not written yet", flush=True)
            else:
                try:
                    status = json.loads(paths.status_json.read_text())
                    text = render_markdown(status)
                except (OSError, ValueError, TypeError):
                    text = "status not written yet"
                print("\033[2J\033[H" + text, end="", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gochujang", description="Gochujang — harness for Gochu, an open-ended artificial naturalist")
    p.add_argument("--root", help="repository root (default: autodetect)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="create directories and initialize the database")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("doctor", help="check environment and integrity")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--no-network", action="store_true")
    sp.add_argument("--no-sandbox", action="store_true")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("probe", help="measure the installed model stack")
    sp.add_argument("--attach", action="store_true")
    sp.add_argument("--keep", action="store_true", help="leave an owned server running")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("serve", help="start the owned llama-server")
    sp.add_argument("--attach", action="store_true")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("stop", help="stop the owned server and set the stop flag")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("pause", help="pause between steps")
    sp.set_defaults(func=cmd_pause)
    sp = sub.add_parser("resume", help="clear pause/stop flags")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("run", help="run bounded sessions")
    sp.add_argument("--once", action="store_true", default=True,
                    help="run a single session (default)")
    sp.add_argument("--mock", action="store_true", help="scripted backend, no model")
    sp.add_argument("--mode", choices=["open", "synthetic", "wander", "free"],
                    default="open",
                    help="open (restored brief), synthetic (calibration), "
                         "wander (independent context with one sampled source), or "
                         "free (minimal prompt, generic tools, no restored brief; "
                         "stop by replying without a tool call)")
    sp.add_argument("--attach", action="store_true", help="use an already-running server")
    sp.add_argument("--social", choices=["private", "shared", "replay"],
                    help="alternate two isolated histories on one server with a local text board")
    sp.add_argument("--background", choices=["live", "immediate", "delayed"],
                    nargs="?", const="live",
                    help="optional isolated job tools or matched result-release controls")
    sp.add_argument("--history", action="store_true",
                    help="observe file reuse privately, without restoring model context")
    sp.add_argument("--habitat", choices=["empty", "shelf", "field"],
                    help="separate persistent workspace, minimal framing and local tools")
    sp.add_argument("--free-context", choices=["standard", "minimal"],
                    help="free mode only: minimal omits the activity list, clock, "
                         "model and budget reminders, with no new topic directories")
    sp.add_argument("--free-tools", choices=["generic", "local", "local_memory"],
                    help="free mode tool profile: generic includes web, discovery "
                         "and optional memory/question tools; local is files, "
                         "Python, shell and finish; local_memory adds memory and "
                         "questions without web (habitats default to local)")
    sp.add_argument("--keep-server", action="store_true")
    sp.add_argument("--max-turns", type=int, default=None)
    batch = sp.add_mutually_exclusive_group()
    batch.add_argument(
        "--batch", type=_positive_int, metavar="N",
        help="run N sessions back-to-back, keeping the model server warm")
    batch.add_argument(
        "--loop", action="store_true",
        help="run sessions until Ctrl+C, state/STOP, or state/PAUSE")
    sp.add_argument(
        "--interval", type=_non_negative_float, default=0.0, metavar="SECONDS",
        help="wait between sessions (default: 0)")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("status", help="show real harness status")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--file", action="store_true", help="print state/status.json verbatim")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("trail", help="show recent episodes")
    sp.add_argument("--limit", type=int, default=10)
    sp.set_defaults(func=cmd_trail)

    sp = sub.add_parser("recover", help="recover a rejected checkpoint from the step record")
    sp.add_argument("--session", default=None)
    sp.set_defaults(func=cmd_recover)

    sp = sub.add_parser("journal", help="show recorded model text and reasoning excerpts")
    sp.add_argument("--session", default=None)
    sp.add_argument("--file", action="store_true", help="print state/journal.md")
    sp.set_defaults(func=cmd_journal)

    sp = sub.add_parser("memory", help="search memory")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=8)
    sp.set_defaults(func=cmd_memory)

    sp = sub.add_parser("research", help="list research records")
    sp.add_argument("what", choices=["questions", "theories", "experiments", "predictions"])
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_research)

    sp = sub.add_parser(
        "artifacts",
        help="list, inspect, verify and curate artifacts")
    sp.add_argument("action", nargs="?", default="list",
                    choices=["list", "show", "verify", "curate"])
    sp.add_argument("artifact_id", nargs="?", help="artifact id (show)")
    sp.add_argument("--limit", type=int, default=None,
                    help="list: max rows (default 20); curate: candidate cap")
    sp.add_argument("--status", default="all",
                    choices=["all", "uncurated", "stale", "eligible",
                             "withhold", "uncertain"])
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--recover", action="store_true",
                    help="verify: copy originals that still match their hash")
    sp.add_argument("--max-bytes", type=int, default=65536,
                    help="show preview limit (default 65536)")
    sp.set_defaults(func=cmd_artifacts)

    sp = sub.add_parser(
        "titles", help="generate human titles for finished sessions")
    sp.add_argument("--limit", type=int, default=None,
                    help="max sessions to title in this run")
    sp.set_defaults(func=cmd_titles)

    sp = sub.add_parser("free-report", help="read-only counts by free-mode condition")
    sp.add_argument("--by-window", action="store_true", help="split by run invocation")
    sp.set_defaults(func=cmd_free_report)

    sp = sub.add_parser("config", help="print effective configuration")
    sp.set_defaults(func=cmd_config)

    sp = sub.add_parser(
        "publish", help="publish a sanitized research snapshot")
    sp.add_argument("--status", action="store_true",
                    help="show local publisher state; no upload")
    sp.add_argument("--dry-run", action="store_true",
                    help="build and validate a snapshot without uploading")
    sp.add_argument("--force", action="store_true",
                    help="abandon a pending generation and start a fresh one")
    sp.add_argument("--url", help="ingest base URL")
    sp.add_argument("--token-file", help="bearer token file (mode 0600)")
    sp.add_argument("--connect-addr", metavar="HOST:PORT",
                    help="TCP destination override; SNI/Host/TLS use --url")
    sp.add_argument("--attempts", type=int, help="attempts per request (1-20)")
    sp.add_argument("--timeout", type=float, metavar="SECONDS",
                    help="HTTP timeout (0.1-600)")
    sp.add_argument("--trigger", default="manual",
                    help="trigger label recorded in local state")
    sp.set_defaults(func=cmd_publish)

    sp = sub.add_parser("eval", help="harness-owned evaluations")
    sp.add_argument("what", choices=["synthetic"])
    sp.add_argument("--seed", type=int, default=20261203)
    sp.set_defaults(func=cmd_eval)

    sp = sub.add_parser("promote", help="promote a strategy (not implemented before M3)")
    sp.add_argument("what", nargs="?", default="")
    sp.set_defaults(func=cmd_promote)

    sp = sub.add_parser("watch", help="watch status")
    sp.add_argument("--interval", type=float, default=2.0)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_watch)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
