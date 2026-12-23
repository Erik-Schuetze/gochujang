"""Descriptive free-mode counts with read-only access to the local record."""
from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing

from . import util
from .db import research_session_sql


def report(path, *, by_window=False):
    if not path.is_file():
        return {"groups": [], "unclassified": 0}
    groups = {}
    unknown = 0
    sql = ("SELECT config_json,config_sha256,prompt_sha256,model_meta_json "
           "FROM sessions WHERE mode='free' AND " + research_session_sql("id")
           + " ORDER BY rowid")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for raw, cfg, prompt, model in db.execute(sql):
            c = util.loads(raw, {})
            r = c.get("free_record") if isinstance(c, dict) else None
            if (not isinstance(r, dict) or r.get("version") != 1
                    or not isinstance(r.get("actions"), dict) or not r.get("end")):
                unknown += 1
                continue
            ctx = c.get("context") or {}
            w = ctx.get("window_id")
            board, jobs = r.get("board", {}), r.get("background", {})
            history, habitat = r.get("history", {}), r.get("habitat", {})
            meta = util.loads(model, {}) or {}
            design = {k: ctx.get(k) for k in (
                "framing", "header", "opening", "opening_sha256",
                "tool_profile", "effort", "schema_sha256")}
            design.update(
                habitat=habitat.get("kind", "ordinary"), initial_sha256=habitat.get("sha256"),
                history=bool(history), background=jobs.get("mode"),
                social=board.get("social"), seat=board.get("seat"),
                replay_sha256=board.get("source_sha256"),
                config_sha256=cfg, prompt_sha256=prompt,
                model_id=util.sha256_text(str(meta.get("model", "")))[:16])
            if by_window:
                design["window_id"] = w
            group = groups.setdefault(util.dumps(design), {
                "condition": design, "windows": set(), "totals": Counter(),
                "endings": Counter()})
            if w:
                group["windows"].add(w)
            group["endings"][r["end"]] += 1
            t = group["totals"]
            t["sessions"] += 1
            t["no_tool_attempts"] += int(not r["actions"])
            t["finish_only"] += int(set(r["actions"]) == {"finish"})
            # A shape of activity, not a judgment about why it ended.
            actions = set(r["actions"]) - {"finish"}
            t["list_read_only"] += int(bool(actions) and actions <= {"fs_list", "fs_read"}
                                       and not r.get("tool_errors")
                                       and r["end"] in {"finish", "text_stop"})
            t["estimated_sessions"] += int(bool(r.get("completion_estimated")))
            for k in ("model_calls", "completion_tokens", "model_seconds", "tool_errors"):
                t[k] += r.get(k, 0)
            if habitat:
                t["initial_installations"] += int(habitat["first_session"])
                t["sessions_listing_root"] += int(habitat["listed"])
                t["sessions_using_supplied_paths"] += int(bool(
                    habitat["seed_reads"] or habitat["seed_runs"]))
            if history:
                t["complete_comparisons"] += int(history["complete"])
                if history["complete"]:
                    for k in ("encountered", "revised", "rerun", "created", "changed", "removed"):
                        t[k] += history[k]
            if jobs:
                t["sessions_without_submission"] += int(not jobs["started"])
                for k, n in jobs.items():
                    if type(n) is int:
                        t["job_" + k] += n
            if board:
                t["sessions_returning_peer_text"] += int(bool(board["other_entries"]))
                for k in ("reads", "posts", "other_entries", "posts_after_other"):
                    t["board_" + k] += board[k]
    for group in groups.values():
        group["windows"] = len(group["windows"])
        t = group["totals"]
        t["model_seconds"] = round(t["model_seconds"], 3)
    return {"groups": list(groups.values()), "unclassified": unknown}
