"""Status exports generated from real harness events, never from model claims."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import util
from .paths import Paths


def build_status(paths: Paths, store, *, state: str, session_id: str | None = None,
                 extra: dict[str, Any] | None = None) -> dict[str, Any]:
    session = store.get_session(session_id) if session_id else None
    stats = store.stats()
    last_step = store.one("SELECT * FROM steps ORDER BY id DESC LIMIT 1")
    open_questions = store.all(
        "SELECT id,text,kind,status,created_at FROM questions WHERE status='open' "
        "ORDER BY created_at DESC LIMIT 8")
    last_surprise = store.one("SELECT * FROM surprises ORDER BY created_at DESC LIMIT 1")
    last_artifact = store.one("SELECT * FROM artifacts ORDER BY created_at DESC LIMIT 1")
    unresolved = store.all(
        "SELECT id,theory_id,target_json,expected_json,created_at FROM predictions "
        "WHERE resolved=0 ORDER BY created_at DESC LIMIT 5")
    evidence = store.all(
        "SELECT trust, COUNT(*) AS n FROM observations GROUP BY trust")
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
                 extra: dict[str, Any] | None = None) -> dict[str, Any]:
    status = build_status(paths, store, state=state, session_id=session_id, extra=extra)
    text = json.dumps(status, indent=2, sort_keys=True, ensure_ascii=False)
    util.atomic_write(paths.status_json, text, mode=0o600)
    paths.lab_out.mkdir(parents=True, exist_ok=True)
    util.atomic_write(paths.lab_out / "status.json", text, mode=0o644)
    util.atomic_write(paths.lab_out / "status.md", _markdown(status), mode=0o644)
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


def append_feed(paths: Paths, line: str) -> None:
    paths.lab_out.mkdir(parents=True, exist_ok=True)
    p = paths.lab_out / "feed.md"
    # atomic append: read+write keeps the file single-writer and consistent
    existing = ""
    try:
        existing = p.read_text()
    except OSError:
        pass
    lines = existing.splitlines()
    lines.append(line)
    util.atomic_write(p, "\n".join(lines[-400:]) + "\n", mode=0o644)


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
        out.append(f"## Last artifact\n- `{art['id']}` {art['path']} ({art['size']} bytes)")
        out.append("")
    return "\n".join(out)
