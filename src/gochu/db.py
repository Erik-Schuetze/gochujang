"""SQLite store: the canonical, single-writer research record.

The harness is the only writer.  The sandbox never sees this file.  Every
mutable scientific object keeps history (revisions, supersede links) rather
than being overwritten.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import util
from .paths import Paths

SCHEMA_VERSION = 1

_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    trigger TEXT,
    mode TEXT,
    config_json TEXT,
    model_meta_json TEXT,
    budget_json TEXT,
    summary TEXT,
    last_step INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status, started_at);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    n INTEGER NOT NULL,
    phase TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, n)
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    world TEXT NOT NULL,
    action TEXT NOT NULL,
    action_json TEXT,
    content TEXT NOT NULL,
    features_json TEXT,
    noise_estimate REAL,
    is_heldout INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    trust TEXT NOT NULL DEFAULT 'harness',
    content_hash TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_world ON observations(world, created_at);
CREATE INDEX IF NOT EXISTS idx_obs_session ON observations(session_id);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'exploratory',
    status TEXT NOT NULL DEFAULT 'open',
    scope TEXT,
    measurable_outcome TEXT,
    falsification TEXT,
    required_evidence TEXT,
    estimated_cost REAL,
    expected_lp_json TEXT,
    origin_json TEXT,
    mission_link TEXT,
    parent_id TEXT,
    predicted_lp REAL,
    realized_lp REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status, created_at);

CREATE TABLE IF NOT EXISTS theories (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL DEFAULT 'theory',
    statement TEXT NOT NULL,
    scope TEXT,
    mechanism TEXT,
    assumptions TEXT,
    parameters_json TEXT,
    competing_json TEXT,
    confidence REAL,
    model_kind TEXT,
    model_path TEXT,
    model_hash TEXT,
    created_at TEXT NOT NULL,
    supersedes TEXT
);
CREATE INDEX IF NOT EXISTS idx_theories_question ON theories(question_id);

CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    theory_id TEXT,
    question_id TEXT,
    target_json TEXT NOT NULL,
    expected_json TEXT NOT NULL,
    probability REAL,
    tolerance REAL,
    error_kind TEXT,
    error_value REAL,
    brier REAL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    is_heldout INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pred_unresolved ON predictions(resolved, created_at);

CREATE TABLE IF NOT EXISTS revisions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    theory_id TEXT NOT NULL,
    from_version INTEGER,
    to_version INTEGER,
    reason TEXT NOT NULL,
    prediction_error_ids TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    action_json TEXT NOT NULL,
    cost REAL,
    expected_lp REAL,
    chosen INTEGER NOT NULL DEFAULT 0,
    rationale TEXT,
    realized_gain REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surprises (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    prediction_id TEXT,
    expected_json TEXT,
    observed_json TEXT,
    error_value REAL,
    classification TEXT NOT NULL DEFAULT 'unknown',
    noise_estimate REAL,
    follow_up TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    question_id TEXT,
    theory_id TEXT,
    prediction_id TEXT,
    title TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'exploratory',
    protocol TEXT,
    criteria_json TEXT,
    entrypoint TEXT NOT NULL,
    frozen_dir TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'frozen',
    result_json TEXT,
    conclusion TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    exit_code INTEGER,
    stdout_path TEXT,
    stderr_path TEXT,
    stdout_sha TEXT,
    metrics_json TEXT,
    artifacts_json TEXT,
    env_hash TEXT,
    seed INTEGER,
    wall_time REAL,
    status TEXT NOT NULL DEFAULT 'running',
    intent_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_experiment ON experiment_runs(experiment_id, created_at);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    outcome TEXT,
    tags TEXT,
    artifacts_json TEXT,
    causal_summary TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id, created_at);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    path TEXT NOT NULL,
    hash TEXT,
    size INTEGER,
    manifest_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retrieval_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    query TEXT,
    result_ids_json TEXT,
    used INTEGER NOT NULL DEFAULT 0,
    helped INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    text TEXT NOT NULL,
    observation_ids TEXT,
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
    obs_id UNINDEXED, content, features_json
);
CREATE VIRTUAL TABLE IF NOT EXISTS questions_fts USING fts5(
    q_id UNINDEXED, text, measurable_outcome, falsification
);
CREATE VIRTUAL TABLE IF NOT EXISTS theories_fts USING fts5(
    t_id UNINDEXED, statement, mechanism, scope
);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    e_id UNINDEXED, title, summary, causal_summary
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    n_id UNINDEXED, text
);
"""


def _fts_query(text: str) -> str:
    terms = re.findall(r"[A-Za-z0-9_]{2,}", text.lower())
    seen: list[str] = []
    for term in terms:
        if term not in seen:
            seen.append(term)
    return " OR ".join(seen[:16])


def _now() -> str:
    return util.now_iso()


class Store:
    def __init__(self, paths: Paths):
        self.paths = paths
        self.path = paths.db
        self._conn: sqlite3.Connection | None = None

    # ---------------------------------------------------------------- connect
    def connect(self, readonly: bool = False) -> sqlite3.Connection:
        if self._conn is not None and not readonly:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if readonly:
            uri = f"file:{self.path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=15)
        else:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # -------------------------------------------------------------- migrations
    def migrate(self) -> int:
        conn = self.connect()
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current >= SCHEMA_VERSION:
            self._ensure_fts(conn)
            return current
        # executescript() commits any open transaction itself, so no explicit
        # BEGIN here.  Initialization is idempotent via IF NOT EXISTS.
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, applied_at, note) VALUES (?,?,?)",
            (SCHEMA_VERSION, _now(), "initial M1 schema"),
        )
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        return SCHEMA_VERSION

    def _ensure_fts(self, conn: sqlite3.Connection) -> None:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations_fts'"
        ).fetchone()
        if not exists:
            conn.executescript(_SCHEMA)

    def schema_version(self) -> int:
        return int(self.connect().execute("PRAGMA user_version").fetchone()[0])

    def integrity(self) -> str:
        return str(self.connect().execute("PRAGMA integrity_check").fetchone()[0])

    # ------------------------------------------------------------------ rows
    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        row = self.connect().execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.connect().execute(sql, params).fetchall()]

    # --------------------------------------------------------------- sessions
    def create_session(self, *, mode: str, trigger: str, config_json: str,
                       model_meta_json: str, budget_json: str, pid: int | None = None) -> str:
        sid = util.new_id("S")
        with self.tx() as c:
            c.execute(
                "INSERT INTO sessions(id,started_at,status,trigger,mode,config_json,"
                "model_meta_json,budget_json,pid,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sid, _now(), "running", trigger, mode, config_json, model_meta_json,
                 budget_json, pid, _now()),
            )
        return sid

    def update_session(self, sid: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE sessions SET {cols} WHERE id=?", (*fields.values(), sid))

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sessions WHERE id=?", (sid,))

    def mark_stale_sessions(self) -> list[str]:
        """Sessions left 'running' by a dead harness are marked interrupted."""
        stale = [r["id"] for r in self.all("SELECT id FROM sessions WHERE status='running'")]
        for sid in stale:
            with self.tx() as c:
                c.execute(
                    "UPDATE sessions SET status='interrupted', ended_at=? WHERE id=?",
                    (_now(), sid),
                )
        return stale

    def next_step(self, sid: str, phase: str, kind: str, status: str,
                  detail: dict[str, Any] | None = None) -> int:
        with self.tx() as c:
            row = c.execute(
                "SELECT COALESCE(MAX(n),0) AS n FROM steps WHERE session_id=?", (sid,)
            ).fetchone()
            n = int(row["n"]) + 1
            c.execute(
                "INSERT INTO steps(session_id,n,phase,kind,status,detail_json,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (sid, n, phase, kind, status, util.dumps(detail or {}), _now()),
            )
            c.execute("UPDATE sessions SET last_step=? WHERE id=?", (n, sid))
        return n

    # ----------------------------------------------------------- observations
    def add_observation(self, *, session_id: str | None, world: str, action: str,
                        action_json: Any, content: str, features: Any,
                        noise_estimate: float | None = None, is_heldout: bool = False,
                        source: str | None = None, trust: str = "harness") -> str:
        oid = util.new_id("OBS")
        content_hash = util.sha256_text(content)
        with self.tx() as c:
            c.execute(
                "INSERT INTO observations(id,session_id,world,action,action_json,content,"
                "features_json,noise_estimate,is_heldout,source,trust,content_hash,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, session_id, world, action, util.dumps(action_json), content,
                 util.dumps(features), noise_estimate, int(is_heldout), source, trust,
                 content_hash, _now()),
            )
            c.execute(
                "INSERT INTO observations_fts(obs_id,content,features_json) VALUES (?,?,?)",
                (oid, content, util.dumps(features)),
            )
        return oid

    def get_observation(self, oid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM observations WHERE id=?", (oid,))

    def recent_observations(self, limit: int = 24, *, exclude_heldout: bool = True,
                            exclude_session: str | None = None,
                            exclude_mock: bool = True) -> list[dict[str, Any]]:
        """Newest observations first.  Held-out probes and mock plumbing runs
        are excluded by default so a cross-session brief cannot leak calibration
        targets or confuse scripted runs with research evidence."""
        clauses: list[str] = []
        params: list[Any] = []
        if exclude_heldout:
            clauses.append("is_heldout=0")
        if exclude_session:
            clauses.append("(session_id IS NULL OR session_id != ?)")
            params.append(exclude_session)
        if exclude_mock:
            clauses.append("(session_id IS NULL OR session_id NOT IN "
                           "(SELECT id FROM sessions WHERE trigger='mock'))")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(200, int(limit))))
        return self.all(
            "SELECT id,session_id,world,action,action_json,features_json,content,"
            "trust,is_heldout,created_at FROM observations" + where +
            " ORDER BY created_at DESC, rowid DESC LIMIT ?", tuple(params))

    def recent_activity(self, sessions: int = 3, *, exclude_session: str | None = None,
                        exclude_mock: bool = True,
                        limit: int = 8) -> list[dict[str, Any]]:
        """Observation counts by world.action over the most recent sessions.

        Diagnostic only: it makes repetition visible without scoring it.
        """
        sub = "SELECT id FROM sessions"
        conds: list[str] = []
        params: list[Any] = []
        if exclude_session:
            conds.append("id != ?")
            params.append(exclude_session)
        if exclude_mock:
            conds.append("COALESCE(trigger,'') != 'mock'")
        if conds:
            sub += " WHERE " + " AND ".join(conds)
        sub += " ORDER BY started_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(50, int(sessions))))
        params.append(max(1, min(50, int(limit))))
        return self.all(
            "SELECT world, action, COUNT(*) AS n FROM observations "
            f"WHERE session_id IN ({sub}) "
            "GROUP BY world, action ORDER BY n DESC, world, action LIMIT ?",
            tuple(params))

    def recent_artifacts(self, limit: int = 8, *,
                         exclude_mock: bool = True) -> list[dict[str, Any]]:
        if exclude_mock:
            return self.all(
                "SELECT a.id,a.name,a.kind,a.path,a.hash,a.size,a.created_at "
                "FROM artifacts a LEFT JOIN sessions s ON a.session_id=s.id "
                "WHERE s.trigger IS NULL OR s.trigger != 'mock' "
                "ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?",
                (max(1, min(100, int(limit))),))
        return self.all(
            "SELECT id,name,kind,path,hash,size,created_at FROM artifacts "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (max(1, min(100, int(limit))),))

    # --------------------------------------------------------------- questions
    def add_question(self, *, session_id: str | None, text: str, kind: str = "exploratory",
                     scope: str | None = None, measurable_outcome: str | None = None,
                     falsification: str | None = None, required_evidence: str | None = None,
                     estimated_cost: float | None = None, origin: Any = None,
                     mission_link: str | None = None, parent_id: str | None = None,
                     predicted_lp: float | None = None) -> str:
        if kind not in ("exploratory", "formal"):
            raise ValueError("question kind must be exploratory or formal")
        if kind == "formal":
            missing = [name for name, value in (
                ("scope", scope), ("measurable_outcome", measurable_outcome),
                ("falsification", falsification), ("required_evidence", required_evidence),
            ) if not value]
            if missing:
                raise ValueError(
                    "formal question requires: " + ", ".join(missing) +
                    " (use kind=exploratory to keep exploring informally)"
                )
            if not origin or not (isinstance(origin, dict) and origin.get("observation_ids")):
                raise ValueError("formal question must cite at least one observation id")
        qid = util.new_id("Q")
        with self.tx() as c:
            c.execute(
                "INSERT INTO questions(id,session_id,text,kind,status,scope,measurable_outcome,"
                "falsification,required_evidence,estimated_cost,origin_json,mission_link,"
                "parent_id,predicted_lp,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (qid, session_id, text, kind, "open", scope, measurable_outcome,
                 falsification, required_evidence, estimated_cost, util.dumps(origin or {}),
                 mission_link, parent_id, predicted_lp, _now()),
            )
            c.execute(
                "INSERT INTO questions_fts(q_id,text,measurable_outcome,falsification) "
                "VALUES (?,?,?,?)",
                (qid, text, measurable_outcome or "", falsification or ""),
            )
        return qid

    def get_question(self, qid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM questions WHERE id=?", (qid,))

    def update_question(self, qid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE questions SET {cols} WHERE id=?", (*fields.values(), qid))

    # ---------------------------------------------------------------- theories
    def add_theory(self, *, session_id: str | None, statement: str, question_id: str | None = None,
                   kind: str = "theory", scope: str | None = None, mechanism: str | None = None,
                   assumptions: str | None = None, parameters: Any = None,
                   competing: Any = None, confidence: float | None = None,
                   model_kind: str | None = None, model_path: str | None = None,
                   model_hash: str | None = None, version: int = 1,
                   supersedes: str | None = None) -> str:
        tid = util.new_id("T")
        with self.tx() as c:
            c.execute(
                "INSERT INTO theories(id,session_id,question_id,version,kind,statement,scope,"
                "mechanism,assumptions,parameters_json,competing_json,confidence,model_kind,"
                "model_path,model_hash,created_at,supersedes) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, session_id, question_id, version, kind, statement, scope, mechanism,
                 assumptions, util.dumps(parameters or {}), util.dumps(competing or []),
                 confidence, model_kind, model_path, model_hash, _now(), supersedes),
            )
            c.execute(
                "INSERT INTO theories_fts(t_id,statement,mechanism,scope) VALUES (?,?,?,?)",
                (tid, statement, mechanism or "", scope or ""),
            )
        return tid

    def get_theory(self, tid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM theories WHERE id=?", (tid,))

    def latest_theory_for_question(self, qid: str) -> dict[str, Any] | None:
        return self.one(
            "SELECT * FROM theories WHERE question_id=? ORDER BY version DESC, created_at DESC LIMIT 1",
            (qid,),
        )

    # ------------------------------------------------------------- predictions
    def add_prediction(self, *, session_id: str | None, target: Any, expected: Any,
                       theory_id: str | None = None, question_id: str | None = None,
                       probability: float | None = None, tolerance: float | None = None,
                       is_heldout: bool = False) -> str:
        pid = util.new_id("P")
        with self.tx() as c:
            c.execute(
                "INSERT INTO predictions(id,session_id,theory_id,question_id,target_json,"
                "expected_json,probability,tolerance,is_heldout,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (pid, session_id, theory_id, question_id, util.dumps(target),
                 util.dumps(expected), probability, tolerance, int(is_heldout), _now()),
            )
        return pid

    def resolve_prediction(self, pid: str, observed: Any) -> dict[str, Any]:
        pred = self.one("SELECT * FROM predictions WHERE id=?", (pid,))
        if pred is None:
            raise KeyError(pid)
        expected = util.loads(pred["expected_json"], {})
        tolerance = pred["tolerance"]
        error_value: float | None
        brier: float | None = None
        kind = expected.get("kind", "numeric")
        if kind == "numeric":
            try:
                err = abs(float(expected["value"]) - float(observed))
            except (TypeError, ValueError, KeyError):
                err = None
            error_value = err
            success = err is not None and (tolerance is None or err <= float(tolerance))
            error_kind = "mae"
        elif kind == "categorical":
            err = 0.0 if str(expected.get("value")) == str(observed) else 1.0
            error_value = err
            success = err == 0.0
            error_kind = "categorical"
        elif kind == "probability":
            p = float(expected.get("p", pred["probability"] or 0.5))
            outcome = 1.0 if bool(observed) else 0.0
            brier = (p - outcome) ** 2
            error_value = brier
            success = (p >= 0.5) == bool(observed)
            error_kind = "brier"
        else:
            error_value = None
            brier = None
            success = False
            error_kind = "unknown"
        with self.tx() as c:
            c.execute(
                "UPDATE predictions SET resolved=1,resolved_at=?,error_kind=?,error_value=?,"
                "brier=? WHERE id=?",
                (_now(), error_kind, error_value, brier, pid),
            )
            if not success:
                c.execute(
                    "INSERT INTO surprises(id,session_id,prediction_id,expected_json,"
                    "observed_json,error_value,classification,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (util.new_id("SUP"), pred["session_id"], pid, pred["expected_json"],
                     util.dumps(observed), error_value, "unknown", _now()),
                )
        return {
            "prediction_id": pid,
            "success": success,
            "error_kind": error_kind,
            "error_value": error_value,
            "brier": brier,
        }

    def unresolved_predictions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            return self.all(
                "SELECT * FROM predictions WHERE resolved=0 AND session_id=? ORDER BY created_at",
                (session_id,),
            )
        return self.all("SELECT * FROM predictions WHERE resolved=0 ORDER BY created_at")

    # --------------------------------------------------------------- revisions
    def add_revision(self, *, session_id: str | None, theory_id: str, from_version: int,
                     to_version: int, reason: str,
                     prediction_error_ids: Any = None) -> str:
        rid = util.new_id("REV")
        with self.tx() as c:
            c.execute(
                "INSERT INTO revisions(id,session_id,theory_id,from_version,to_version,reason,"
                "prediction_error_ids,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (rid, session_id, theory_id, from_version, to_version, reason,
                 util.dumps(prediction_error_ids or []), _now()),
            )
        return rid

    # ----------------------------------------------------------------- actions
    def add_action(self, *, session_id: str | None, action: Any, question_id: str | None = None,
                   cost: float | None = None, expected_lp: float | None = None,
                   chosen: bool = False, rationale: str | None = None) -> str:
        aid = util.new_id("A")
        with self.tx() as c:
            c.execute(
                "INSERT INTO actions(id,session_id,question_id,action_json,cost,expected_lp,"
                "chosen,rationale,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (aid, session_id, question_id, util.dumps(action), cost, expected_lp,
                 int(chosen), rationale, _now()),
            )
        return aid

    # --------------------------------------------------------------- surprises
    def classify_surprise(self, prediction_id: str, classification: str,
                          note: str | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE surprises SET classification=?, follow_up=COALESCE(?,follow_up) "
                "WHERE prediction_id=?",
                (classification, note, prediction_id),
            )

    # ------------------------------------------------------------- experiments
    def add_experiment(self, *, session_id: str | None, title: str, entrypoint: str,
                       frozen_dir: str, code_hash: str, protocol: str | None = None,
                       criteria: Any = None, mode: str = "exploratory",
                       question_id: str | None = None, theory_id: str | None = None,
                       prediction_id: str | None = None,
                       experiment_id: str | None = None) -> str:
        eid = experiment_id or util.new_id("EXP")
        with self.tx() as c:
            c.execute(
                "INSERT INTO experiments(id,session_id,question_id,theory_id,prediction_id,"
                "title,mode,protocol,criteria_json,entrypoint,frozen_dir,code_hash,status,"
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid, session_id, question_id, theory_id, prediction_id, title, mode,
                 protocol, util.dumps(criteria or []), entrypoint, frozen_dir, code_hash,
                 "frozen", _now()),
            )
        return eid

    def get_experiment(self, eid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM experiments WHERE id=?", (eid,))

    def update_experiment(self, eid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE experiments SET {cols} WHERE id=?", (*fields.values(), eid))

    def completed_run(self, experiment_id: str, intent_key: str | None = None) -> dict[str, Any] | None:
        if intent_key:
            return self.one(
                "SELECT * FROM experiment_runs WHERE experiment_id=? AND intent_key=? "
                "AND status='completed' ORDER BY created_at DESC LIMIT 1",
                (experiment_id, intent_key),
            )
        return self.one(
            "SELECT * FROM experiment_runs WHERE experiment_id=? AND status='completed' "
            "ORDER BY created_at DESC LIMIT 1", (experiment_id,),
        )

    def begin_run(self, *, experiment_id: str, intent_key: str, seed: int,
                  env_hash: str, stdout_path: str, stderr_path: str) -> str:
        rid = util.new_id("RUN")
        with self.tx() as c:
            c.execute(
                "INSERT INTO experiment_runs(id,experiment_id,started_at,stdout_path,"
                "stderr_path,env_hash,seed,status,intent_key,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rid, experiment_id, _now(), stdout_path, stderr_path, env_hash, seed,
                 "running", intent_key, _now()),
            )
        return rid

    def finish_run(self, rid: str, *, exit_code: int, metrics: Any, artifacts: Any,
                   wall_time: float, stdout_sha: str | None = None,
                   status: str = "completed") -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE experiment_runs SET ended_at=?,exit_code=?,metrics_json=?,"
                "artifacts_json=?,wall_time=?,stdout_sha=?,status=? WHERE id=?",
                (_now(), exit_code, util.dumps(metrics or {}), util.dumps(artifacts or []),
                 wall_time, stdout_sha, status, rid),
            )

    # ---------------------------------------------------------------- episodes
    def add_episode(self, *, session_id: str | None, title: str, summary: str,
                    outcome: str | None = None, tags: Any = None,
                    artifacts: Any = None, causal_summary: str | None = None) -> str:
        eid = util.new_id("EP")
        with self.tx() as c:
            c.execute(
                "INSERT INTO episodes(id,session_id,title,summary,outcome,tags,artifacts_json,"
                "causal_summary,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (eid, session_id, title, summary, outcome,
                 ",".join(tags or []) if isinstance(tags, list) else (tags or ""),
                 util.dumps(artifacts or []), causal_summary, _now()),
            )
            c.execute(
                "INSERT INTO episodes_fts(e_id,title,summary,causal_summary) VALUES (?,?,?,?)",
                (eid, title, summary, causal_summary or ""),
            )
        return eid

    def recent_episodes(self, limit: int = 5, *,
                        exclude_mock: bool = False) -> list[dict[str, Any]]:
        limit = max(1, min(100, int(limit)))
        if exclude_mock:
            return self.all(
                "SELECT e.* FROM episodes e LEFT JOIN sessions s ON e.session_id=s.id "
                "WHERE s.trigger IS NULL OR s.trigger != 'mock' "
                "ORDER BY e.created_at DESC, e.rowid DESC LIMIT ?", (limit,))
        return self.all(
            "SELECT * FROM episodes ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,))

    # --------------------------------------------------------------- artifacts
    def add_artifact(self, *, session_id: str | None, name: str, path: str, hash: str | None,
                     size: int | None, kind: str = "file", manifest: Any = None) -> str:
        aid = util.new_id("ART")
        with self.tx() as c:
            c.execute(
                "INSERT INTO artifacts(id,session_id,name,kind,path,hash,size,manifest_json,"
                "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (aid, session_id, name, kind, path, hash, size, util.dumps(manifest or {}),
                 _now()),
            )
        return aid

    # ------------------------------------------------------------------- notes
    def add_note(self, *, session_id: str | None, text: str,
                 observation_ids: Any = None) -> str:
        nid = util.new_id("N")
        with self.tx() as c:
            c.execute(
                "INSERT INTO notes(id,session_id,text,observation_ids,created_at) "
                "VALUES (?,?,?,?,?)",
                (nid, session_id, text, util.dumps(observation_ids or []), _now()),
            )
            c.execute("INSERT INTO notes_fts(n_id,text) VALUES (?,?)", (nid, text))
        return nid

    # --------------------------------------------------------------- retrieval
    def search(self, query: str, kinds: tuple[str, ...] = ("observations", "questions",
                                                          "theories", "episodes", "notes"),
               limit: int = 8) -> list[dict[str, Any]]:
        match = _fts_query(query)
        if not match:
            return []
        results: list[dict[str, Any]] = []
        tables = {
            "observations": ("observations_fts", "obs_id", "observations", "id"),
            "questions": ("questions_fts", "q_id", "questions", "id"),
            "theories": ("theories_fts", "t_id", "theories", "id"),
            "episodes": ("episodes_fts", "e_id", "episodes", "id"),
            "notes": ("notes_fts", "n_id", "notes", "id"),
        }
        per = max(2, limit)
        for kind in kinds:
            if kind not in tables:
                continue
            fts, idcol, base, base_id = tables[kind]
            try:
                rows = self.all(
                    f"SELECT {idcol} AS item_id, bm25({fts}) AS score, snippet({fts},0,'[',']','…',12) AS snip "
                    f"FROM {fts} WHERE {fts} MATCH ? ORDER BY score LIMIT ?",
                    (match, per),
                )
            except sqlite3.OperationalError:
                continue
            for row in rows:
                item = self.one(f"SELECT * FROM {base} WHERE {base_id}=?", (row["item_id"],))
                if item:
                    item["_kind"] = kind
                    item["_score"] = row["score"]
                    item["_snippet"] = row["snip"]
                    results.append(item)
        # No weak match: bm25 is negative; require a real lexical hit (we already do).
        results.sort(key=lambda r: r["_score"])
        return results[:limit]

    def log_retrieval(self, session_id: str | None, query: str,
                      result_ids: list[str]) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO retrieval_log(session_id,query,result_ids_json,created_at) "
                "VALUES (?,?,?,?)",
                (session_id, query, util.dumps(result_ids), _now()),
            )

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for table in ("sessions", "steps", "observations", "questions", "theories",
                      "predictions", "revisions", "actions", "surprises", "experiments",
                      "experiment_runs", "episodes", "artifacts", "notes"):
            out[table] = int(self.connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        out["unresolved_predictions"] = int(
            self.connect().execute("SELECT COUNT(*) FROM predictions WHERE resolved=0").fetchone()[0]
        )
        out["db_bytes"] = self.path.stat().st_size if self.path.exists() else 0
        return out


def open_store(paths: Paths, migrate: bool = True) -> Store:
    store = Store(paths)
    if migrate:
        store.migrate()
    return store
