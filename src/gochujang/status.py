"""Status exports generated from real harness events, never from model claims."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import util
from .db import SYNTHETIC_WORLDS, research_session_sql
from .paths import Paths


def _session_clause(*, include_mock: bool, include_synthetic: bool,
                    column: str = "session_id") -> str:
    return research_session_sql(
        column, include_mock=include_mock,
        include_synthetic_sessions=include_synthetic)


def _scope_clauses(*, include_mock: bool, include_synthetic: bool,
                   exclude_worlds: tuple[str, ...]) -> tuple[str, list[Any]]:
    """SQL predicate fragment for the research / raw scope choice."""
    clauses: list[str] = []
    params: list[Any] = []
    session_clause = _session_clause(
        include_mock=include_mock, include_synthetic=include_synthetic)
    if session_clause != "1=1":
        clauses.append(session_clause)
    worlds = tuple(exclude_worlds)
    if include_synthetic:
        # Explicit inclusion wins over the default synthetic-world exclusion,
        # while any other caller-supplied excluded worlds still apply.
        worlds = tuple(w for w in worlds if w not in SYNTHETIC_WORLDS)
    else:
        worlds = tuple(dict.fromkeys((*worlds, *SYNTHETIC_WORLDS)))
    if worlds:
        clauses.append("(world IS NULL OR world NOT IN (" +
                       ",".join("?" for _ in worlds) + "))")
        params.extend(worlds)
    return ((" AND " + " AND ".join(clauses)) if clauses else ""), params


def build_status(paths: Paths, store, *, state: str, session_id: str | None = None,
                 extra: dict[str, Any] | None = None, include_mock: bool = False,
                 include_synthetic: bool = False,
                 exclude_worlds: tuple[str, ...] = SYNTHETIC_WORLDS) -> dict[str, Any]:
    """Build the machine-readable status export.

    Research-facing by default: mock sessions (including legacy
    ``model_meta.kind='mock'`` rows) and synthetic-mode or synthetic-world
    records are omitted from counts, evidence, last action and recent activity.
    ``include_synthetic=True`` restores both synthetic modes (world and
    session) consistently; pass ``include_mock=True`` for raw mock views.
    ``research_scope`` always reports the breakdown of what was hidden.
    """
    session = store.get_session(session_id) if session_id else None
    stats = store.stats(include_mock=include_mock,
                        include_synthetic=include_synthetic)
    session_clause = _session_clause(
        include_mock=include_mock, include_synthetic=include_synthetic)
    last_step = store.one(
        f"SELECT * FROM steps WHERE {session_clause} ORDER BY id DESC LIMIT 1")
    open_questions = store.all(
        "SELECT id,text,kind,status,created_at FROM questions WHERE status='open' "
        f"AND {session_clause} ORDER BY created_at DESC LIMIT 8")
    last_surprise = store.one(
        f"SELECT * FROM surprises WHERE {session_clause} "
        "ORDER BY created_at DESC LIMIT 1")
    last_artifact = store.one(
        f"SELECT * FROM artifacts WHERE {session_clause} "
        "ORDER BY created_at DESC LIMIT 1")
    unresolved = store.all(
        "SELECT id,theory_id,target_json,expected_json,created_at FROM predictions "
        f"WHERE resolved=0 AND {session_clause} ORDER BY created_at DESC LIMIT 5")
    scope_sql, scope_params = _scope_clauses(
        include_mock=include_mock, include_synthetic=include_synthetic,
        exclude_worlds=exclude_worlds)
    evidence = store.all(
        "SELECT trust, COUNT(*) AS n FROM observations WHERE 1=1" + scope_sql +
        " GROUP BY trust", tuple(scope_params))
    model_meta = None
    meta_path = paths.server_dir / "server.json"
    if meta_path.exists():
        try:
            model_meta = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            model_meta = None
    status: dict[str, Any] = {
        "generated_at": util.now_iso(),
        "state": state,
        "session": {
            "id": session["id"] if session else None,
            "status": session["status"] if session else None,
            "mode": session["mode"] if session else None,
            "started_at": session["started_at"] if session else None,
            "last_step": session["last_step"] if session else None,
        },
        "last_action": {
            "phase": last_step["phase"] if last_step else None,
            "kind": last_step["kind"] if last_step else None,
            "status": last_step["status"] if last_step else None,
            "at": last_step["created_at"] if last_step else None,
        },
        "open_questions": open_questions,
        "unresolved_predictions": unresolved,
        "last_surprise": last_surprise,
        "last_artifact": last_artifact,
        "evidence_balance": {row["trust"]: row["n"] for row in evidence},
        "counts": stats,
        "research_scope": {
            "include_mock": include_mock,
            "include_synthetic": include_synthetic,
            "excluded_worlds": list(exclude_worlds),
            "worlds": stats.get("worlds", {}),
            "excluded": stats.get("excluded", {}),
            "sources": store.source_breakdown(
                exclude_mock=not include_mock,
                exclude_worlds=() if include_synthetic else tuple(exclude_worlds),
                include_synthetic_sessions=include_synthetic),
        },
        "model": {
            "owned": bool(model_meta and model_meta.get("owned")),
            "pid": model_meta.get("pid") if model_meta else None,
            "port": model_meta.get("port") if model_meta else None,
            "provenance": model_meta.get("provenance") if model_meta else None,
        },
    }
    if extra:
        status["budgets"] = extra.pop("budgets", None)
        status["last_tool"] = extra.pop("last_tool", None)
        status.update(extra)
    return status


def write_status(paths: Paths, store, *, state: str, session_id: str | None = None,
                 extra: dict[str, Any] | None = None, include_mock: bool = False,
                 include_synthetic: bool = False,
                 exclude_worlds: tuple[str, ...] = SYNTHETIC_WORLDS) -> dict[str, Any]:
    status = build_status(
        paths, store, state=state, session_id=session_id, extra=extra,
        include_mock=include_mock, include_synthetic=include_synthetic,
        exclude_worlds=exclude_worlds)
    text = json.dumps(status, indent=2, sort_keys=True, ensure_ascii=False)
    # Validate the model-writable output directory before writing anything so a
    # symlinked lab/out fails closed instead of redirecting the harness export.
    util.safe_mkdir(paths.lab_out)
    util.safe_write_atomic(paths.status_json, text, mode=0o600)
    util.safe_write_atomic(paths.lab_out / "status.json", text, mode=0o644)
    util.safe_write_atomic(paths.lab_out / "status.md", _markdown(status),
                           mode=0o644)
    return status


def render_journal(store, session_id: str | None = None, limit: int = 400) -> tuple[str, str | None]:
    """Bounded view of recorded steps, including assistant text excerpts.

    Model text is truncated; reasoning is a 2 KB excerpt and is never fed back
    into later turns.  This is for human inspection, not a research record.
    """
    if not session_id:
        row = store.one("SELECT id FROM sessions ORDER BY started_at DESC LIMIT 1")
        session_id = row["id"] if row else None
    if not session_id:
        return "# Gochu journal\n\nNo sessions yet.\n", None
    session = store.get_session(session_id)
    rows = store.all(
        "SELECT n,phase,kind,status,detail_json,created_at FROM steps "
        "WHERE session_id=? ORDER BY n LIMIT ?", (session_id, limit))
    lines = [f"# Gochu journal — `{session_id}`", "",
             f"Session status: `{session['status'] if session else 'unknown'}`", "",
             "Harness-written view of recorded steps. Assistant text is a bounded "
             "excerpt; reasoning is truncated and is not used as context in later "
             "turns. Tool arguments are the model's own words; results are harness "
             "records.", ""]
    for row in rows:
        detail = util.loads(row["detail_json"], {})
        if row["phase"] == "model":
            lines.append(f"## step {row['n']} — model turn ({row['created_at']})")
            content = detail.get("content")
            reasoning = detail.get("reasoning_excerpt")
            if content:
                lines.append(str(content))
            elif detail.get("content_chars"):
                lines.append(f"(older record: text not stored; {detail.get('content_chars')} chars)")
            if reasoning:
                lines.append("")
                lines.append("Reasoning excerpt (truncated):")
                lines.append("> " + str(reasoning).replace("\n", "\n> "))
            names = detail.get("tool_calls") or []
            if names:
                lines.append("")
                lines.append("Tool calls: " + ", ".join(str(n) for n in names))
            lines.append("")
        else:
            args = util.truncate(str(detail.get("args", "")), 700)
            lines.append(f"- step {row['n']} `{row['kind']}`: {args}")
    return "\n".join(lines) + "\n", session_id


def write_journal(paths: Paths, store, session_id: str | None = None) -> None:
    text, _ = render_journal(store, session_id)
    util.atomic_write(paths.state / "journal.md", text, mode=0o600)


# lab/out/feed.md is model-writable.  Keep a bound on the history we read and
# rewrite so a runaway feed cannot turn a status append into an unbounded read.
MAX_FEED_BYTES = 8 * 1024 * 1024


def append_feed(paths: Paths, line: str) -> None:
    util.safe_mkdir(paths.lab_out)
    p = paths.lab_out / "feed.md"
    # atomic append: read+write keeps the file single-writer and consistent.
    # A missing feed is normal; a symlinked feed fails closed so host content
    # (for example /proc/self/environ) can never be copied into the export.
    existing = ""
    try:
        existing = util.safe_read_text(p, max_bytes=MAX_FEED_BYTES)
    except FileNotFoundError:
        pass
    except util.PathTooLargeError:
        # Discard an oversized model-written feed rather than reading it into
        # memory; the next line restarts a bounded feed.
        existing = ""
    lines = existing.splitlines()
    lines.append(line)
    util.safe_write_atomic(p, "\n".join(lines[-400:]) + "\n", mode=0o644)


def _markdown(s: dict[str, Any]) -> str:
    out = [f"# Gochu status — {s['state']}", "",
           f"Generated: {s['generated_at']}", ""]
    sess = s.get("session") or {}
    out.append(f"- Session: `{sess.get('id')}` ({sess.get('status')}, mode {sess.get('mode')})")
    out.append(f"- Last action: {s.get('last_action', {}).get('kind')} "
               f"[{s.get('last_action', {}).get('status')}]")
    out.append(f"- Model: owned={s.get('model', {}).get('owned')} "
               f"port={s.get('model', {}).get('port')}")
    out.append(f"- Evidence balance: {s.get('evidence_balance')}")
    out.append(f"- Counts: {s.get('counts')}")
    out.append("")
    out.append("## Open questions")
    for q in s.get("open_questions", []):
        out.append(f"- `{q['id']}` [{q['kind']}] {q['text']}")
    if not s.get("open_questions"):
        out.append("- (none)")
    out.append("")
    out.append("## Unresolved predictions")
    for p in s.get("unresolved_predictions", []):
        out.append(f"- `{p['id']}` theory `{p['theory_id']}`: {p['expected_json']}")
    if not s.get("unresolved_predictions"):
        out.append("- (none)")
    out.append("")
    if s.get("last_surprise"):
        sup = s["last_surprise"]
        out.append(f"## Last surprise\n- `{sup['id']}` classification={sup['classification']} "
                   f"error={sup['error_value']}")
        out.append("")
    if s.get("last_artifact"):
        art = s["last_artifact"]
        display_path = (str(art['path'])[4:] if str(art['path']).startswith("lab/")
                        else str(art['path']))
        if display_path and not display_path.startswith("/"):
            display_path = "/" + display_path
        out.append(f"## Last artifact\n- `{art['id']}` {display_path} ({art['size']} bytes)")
        out.append("")
    return "\n".join(out)
