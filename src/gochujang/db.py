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
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence
from urllib.parse import urlsplit

from . import util
from .paths import Paths

SCHEMA_VERSION = 2

# Worlds whose observations are calibration instruments rather than research
# evidence.  They are preserved in the record but hidden from research-facing
# views unless explicitly requested.
SYNTHETIC_WORLDS: tuple[str, ...] = ("synthetic",)

# Additive columns introduced by schema v2.  Kept here so both fresh creation
# and in-place migration from v1 share one definition.
_ADDITIVE_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "observations": (
        ("requested_url", "TEXT"),
        ("final_url", "TEXT"),
        ("retrieved_at", "TEXT"),
        ("http_status", "INTEGER"),
        ("content_type", "TEXT"),
        ("raw_sha256", "TEXT"),
        ("provenance_json", "TEXT"),
    ),
    "artifacts": (
        ("content_type", "TEXT"),
        ("step_id", "INTEGER"),
        ("source", "TEXT"),
    ),
    "sessions": (
        ("prompt_sha256", "TEXT"),
        ("config_sha256", "TEXT"),
        ("server_json", "TEXT"),
        ("git_commit", "TEXT"),
        ("overrides_json", "TEXT"),
    ),
    "predictions": (
        ("target_key", "TEXT"),
        ("context_json", "TEXT"),
        ("resolved_by_kind", "TEXT"),
        ("resolved_by_id", "TEXT"),
        ("resolved_session_id", "TEXT"),
        ("resolution_note", "TEXT"),
    ),
}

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
    prompt_sha256 TEXT,
    config_sha256 TEXT,
    server_json TEXT,
    git_commit TEXT,
    overrides_json TEXT,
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
    requested_url TEXT,
    final_url TEXT,
    retrieved_at TEXT,
    http_status INTEGER,
    content_type TEXT,
    raw_sha256 TEXT,
    provenance_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_world ON observations(world, created_at);
CREATE INDEX IF NOT EXISTS idx_obs_session ON observations(session_id);

CREATE TABLE IF NOT EXISTS observation_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observation_id TEXT NOT NULL REFERENCES observations(id) ON DELETE CASCADE,
    rank INTEGER,
    url TEXT,
    title TEXT,
    snippet TEXT,
    engine TEXT,
    retrieved_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_sources_obs
    ON observation_sources(observation_id, rank);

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

CREATE TABLE IF NOT EXISTS question_events (
    id TEXT PRIMARY KEY,
    question_id TEXT NOT NULL REFERENCES questions(id),
    event TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    note TEXT,
    evidence_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qevents_question
    ON question_events(question_id, created_at);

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
    target_key TEXT,
    context_json TEXT,
    probability REAL,
    tolerance REAL,
    error_kind TEXT,
    error_value REAL,
    brier REAL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    resolved_by_kind TEXT,
    resolved_by_id TEXT,
    resolved_session_id TEXT,
    resolution_note TEXT,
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
    content_type TEXT,
    step_id INTEGER,
    source TEXT,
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


def _json_or_text(value: Any) -> str | None:
    """Serialize a structured optional value, passing strings through."""
    if value is None:
        return None
    return value if isinstance(value, str) else util.dumps(value)


_SESSION_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")

# ``json_extract`` is available in the SQLite builds shipped with supported
# Python versions.  Detect it once so a build without JSON1 still gets a
# (slightly less precise) LIKE-based legacy-mock check instead of an error.
_JSON_EXTRACT_AVAILABLE: bool | None = None


def _json_extract_available() -> bool:
    global _JSON_EXTRACT_AVAILABLE
    if _JSON_EXTRACT_AVAILABLE is None:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("SELECT json_extract('{\"kind\":\"mock\"}', '$.kind')")
            _JSON_EXTRACT_AVAILABLE = True
        except sqlite3.Error:
            _JSON_EXTRACT_AVAILABLE = False
        finally:
            if conn is not None:
                conn.close()
    return _JSON_EXTRACT_AVAILABLE


def _legacy_mock_sql() -> str:
    """SQL condition matching a legacy mock session.

    The API provenance classifier has always treated ``model_meta.kind='mock'``
    as mock even when ``trigger`` is not ``'mock'``.  Research reads must agree,
    otherwise legacy scripted rows leak into default lists.  Use JSON1 when the
    runtime provides it and fall back to a whitespace-tolerant LIKE scan over
    the serialized column.
    """
    if _json_extract_available():
        return ("(model_meta_json IS NOT NULL AND json_valid(model_meta_json) "
                "AND json_extract(model_meta_json,'$.kind')='mock')")
    return ("(COALESCE(model_meta_json,'') LIKE '%\"kind\":\"mock\"%' "
            "OR COALESCE(model_meta_json,'') LIKE '%\"kind\": \"mock\"%')")


def _validate_session_column(column: str) -> None:
    if not _SESSION_COLUMN_RE.match(str(column)):
        raise ValueError(f"invalid session column {column!r}")


def research_session_sql(column: str = "session_id", *,
                         include_mock: bool = False,
                         include_synthetic_sessions: bool = False,
                         exclude_modes: Iterable[str] = ()) -> str:
    """SQL predicate matching rows in the default research scope.

    ``column`` names a session-id column on the row being filtered.  A NULL
    session is a harness-level record and stays in scope.

    The excluded sessions are:

    * mock plumbing: ``trigger='mock'`` or ``model_meta.kind='mock'`` (the
      latter covers legacy scripted sessions that predate the trigger column);
    * calibration/synthetic sessions: ``mode='synthetic'`` unless
      ``include_synthetic_sessions=True``;
    * any additional mode names in ``exclude_modes``.  Ordinary open/wander
      continuity uses this to keep free-mode sessions out of the naturalist
      brief; free mode itself is not a research-record context.

    This is the single predicate shared by the store, the status exporter and
    the read-only API so research surfaces cannot drift apart.  Explicit
    ``include_mock`` / ``include_synthetic_sessions`` flags restore the hidden
    rows; historical records are never deleted.
    """
    _validate_session_column(column)
    excluded: list[str] = []
    if not include_mock:
        excluded.append("COALESCE(trigger,'')='mock'")
        excluded.append(_legacy_mock_sql())
    if not include_synthetic_sessions:
        excluded.append("COALESCE(mode,'')='synthetic'")
    for mode in exclude_modes:
        clean = str(mode).replace("'", "''")
        if clean:
            excluded.append(f"COALESCE(mode,'')='{clean}'")
    if not excluded:
        return "1=1"
    return (f"({column} IS NULL OR {column} NOT IN "
            "(SELECT id FROM sessions WHERE " + " OR ".join(excluded) + "))")


def _domain_of(value: str | None) -> str:
    """Return a normalised host for URL-like strings, else an empty string."""
    if not value:
        return ""
    try:
        host = urlsplit(str(value)).hostname or ""
    except ValueError:
        return ""
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def serialize_observation(row: dict[str, Any]) -> dict[str, Any]:
    """Decode JSON payloads on an observation row for API/tool consumers.

    Raw columns (including ``action``, ``trust``, ``content_hash`` and
    ``created_at``) keep their database semantics.  Parsed conveniences are
    added under separate keys so nothing is repurposed.
    """
    out = dict(row)
    if "provenance_json" in out:
        out["provenance"] = util.loads(out.get("provenance_json"), {})
    if "action_json" in out:
        out["action_params"] = util.loads(out.get("action_json"), {})
    if "features_json" in out:
        out["features"] = util.loads(out.get("features_json"), {})
    return out


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def derive_prediction_context(target: Any, context: Any = None) -> dict[str, Any]:
    """Derive the identity fields a prediction is registered against.

    An explicit ``context`` dict always wins.  Otherwise observation targets
    contribute world/action/params and experiment targets contribute
    experiment_id.  Value selectors (``feature``/``metric``) are not identity.
    """
    if context is not None:
        if not isinstance(context, dict):
            raise ValueError("prediction context must be a dict")
        return dict(context)
    if not isinstance(target, dict):
        return {}
    kind = target.get("kind")
    if kind == "observation":
        out = {key: target[key] for key in ("world", "action", "params")
               if target.get(key) is not None}
        return out
    if kind == "experiment":
        out = {}
        if target.get("experiment_id") is not None:
            out["experiment_id"] = target["experiment_id"]
        return out
    return {}


def _context_value_matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return float(expected) == float(actual)
    return expected == actual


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
        # BEGIN here.  Initialization is idempotent via IF NOT EXISTS; on a v1
        # database the CREATE statements leave existing tables untouched, so
        # additive columns are applied separately below.
        conn.executescript(_SCHEMA)
        self._ensure_columns(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at, note) VALUES (?,?,?)",
            (1, _now(), "initial M1 schema"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, applied_at, note) VALUES (?,?,?)",
            (SCHEMA_VERSION, _now(),
             "v2: observation provenance, search sources, question lifecycle, "
             "artifact metadata"),
        )
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        return SCHEMA_VERSION

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        """Add v2 columns to tables created by an older schema version."""
        for table, columns in _ADDITIVE_COLUMNS.items():
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not present:
                continue
            for name, decl in columns:
                if name not in present:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def _ensure_fts(self, conn: sqlite3.Connection) -> None:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations_fts'"
        ).fetchone()
        if not exists:
            conn.executescript(_SCHEMA)
            self._ensure_columns(conn)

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
                       model_meta_json: str, budget_json: str, pid: int | None = None,
                       prompt_sha256: str | None = None,
                       config_sha256: str | None = None,
                       server_json: Any = None,
                       git_commit: str | None = None,
                       overrides_json: Any = None) -> str:
        """Create a session row.

        The provenance keyword arguments are optional; population wiring is
        intentionally left to later callers.
        """
        sid = util.new_id("S")
        with self.tx() as c:
            c.execute(
                "INSERT INTO sessions(id,started_at,status,trigger,mode,config_json,"
                "model_meta_json,budget_json,pid,prompt_sha256,config_sha256,"
                "server_json,git_commit,overrides_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, _now(), "running", trigger, mode, config_json, model_meta_json,
                 budget_json, pid, prompt_sha256, config_sha256,
                 _json_or_text(server_json), git_commit,
                 _json_or_text(overrides_json), _now()),
            )
        return sid

    def add_session(self, *, mode: str, trigger: str, config_json: str = "{}",
                    model_meta_json: str = "{}", budget_json: str = "{}",
                    pid: int | None = None, prompt_sha256: str | None = None,
                    config_sha256: str | None = None, server_json: Any = None,
                    git_commit: str | None = None,
                    overrides_json: Any = None) -> str:
        """Alias for :meth:`create_session` (provenance-aware session insert)."""
        return self.create_session(
            mode=mode, trigger=trigger, config_json=config_json,
            model_meta_json=model_meta_json, budget_json=budget_json, pid=pid,
            prompt_sha256=prompt_sha256, config_sha256=config_sha256,
            server_json=server_json, git_commit=git_commit,
            overrides_json=overrides_json)

    def update_session(self, sid: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE sessions SET {cols} WHERE id=?", (*fields.values(), sid))

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM sessions WHERE id=?", (sid,))

    def mark_stale_sessions(self) -> list[str]:
        """Sessions left in a live phase by a dead harness are interrupted.

        A session writes ``restoring``/``thinking``/``acting`` while it is
        working.  This method runs under the session lock before a new row is
        created, so any such row still present belongs to a process that died
        without running its ``finally`` block (for example SIGKILL or an
        operator interrupt during a long model call).  ``paused`` is an
        intentional state and is not touched.
        """
        phases = ("running", "restoring", "thinking", "acting")
        marks = ",".join("?" for _ in phases)
        stale = [r["id"] for r in self.all(
            f"SELECT id FROM sessions WHERE status IN ({marks})", phases)]
        for sid in stale:
            with self.tx() as c:
                c.execute(
                    "UPDATE sessions SET status='interrupted', "
                    "ended_at=COALESCE(ended_at, ?) WHERE id=?",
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
                        source: str | None = None, trust: str = "harness",
                        requested_url: str | None = None,
                        final_url: str | None = None,
                        retrieved_at: str | None = None,
                        http_status: int | None = None,
                        content_type: str | None = None,
                        raw_sha256: str | None = None,
                        provenance: Any = None) -> str:
        """Record an observation.

        The provenance keyword arguments are optional and additive; callers
        that predate schema v2 keep working unchanged.
        """
        oid = util.new_id("OBS")
        content_hash = util.sha256_text(content)
        with self.tx() as c:
            c.execute(
                "INSERT INTO observations(id,session_id,world,action,action_json,content,"
                "features_json,noise_estimate,is_heldout,source,trust,content_hash,"
                "requested_url,final_url,retrieved_at,http_status,content_type,"
                "raw_sha256,provenance_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, session_id, world, action, util.dumps(action_json), content,
                 util.dumps(features), noise_estimate, int(is_heldout), source, trust,
                 content_hash, requested_url, final_url, retrieved_at,
                 None if http_status is None else int(http_status), content_type,
                 raw_sha256,
                 util.dumps(provenance) if provenance is not None else None,
                 _now()),
            )
            c.execute(
                "INSERT INTO observations_fts(obs_id,content,features_json) VALUES (?,?,?)",
                (oid, content, util.dumps(features)),
            )
        return oid

    def observation_exists(self, oid: str) -> bool:
        """True when an observation id exists (history is never deleted)."""
        return self.one("SELECT 1 FROM observations WHERE id=?", (oid,)) is not None

    def episode_exists(self, eid: str) -> bool:
        """True when an episode id exists, for evidence-reference validation."""
        return self.one("SELECT 1 FROM episodes WHERE id=?", (eid,)) is not None

    def experiment_exists(self, eid: str) -> bool:
        """True when an experiment id exists, for evidence-reference validation."""
        return self.one("SELECT 1 FROM experiments WHERE id=?", (eid,)) is not None

    def get_observation(self, oid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM observations WHERE id=?", (oid,))

    def get_observation_serialized(self, oid: str) -> dict[str, Any] | None:
        row = self.get_observation(oid)
        return serialize_observation(row) if row is not None else None

    # ----------------------------------------------------- observation sources
    def add_observation_source(self, *, observation_id: str, rank: int | None = None,
                               url: str | None = None, title: str | None = None,
                               snippet: str | None = None, engine: str | None = None,
                               retrieved_at: str | None = None) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO observation_sources(observation_id,rank,url,title,snippet,"
                "engine,retrieved_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (observation_id, None if rank is None else int(rank), url, title,
                 snippet, engine, retrieved_at, _now()),
            )
            return int(cur.lastrowid)

    def add_observation_sources(self, observation_id: str,
                                sources: Sequence[dict[str, Any]]) -> list[int]:
        """Insert ordered search-result rows for one observation."""
        ids: list[int] = []
        with self.tx() as c:
            for source in sources:
                cur = c.execute(
                    "INSERT INTO observation_sources(observation_id,rank,url,title,"
                    "snippet,engine,retrieved_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (observation_id,
                     None if source.get("rank") is None else int(source["rank"]),
                     source.get("url"), source.get("title"), source.get("snippet"),
                     source.get("engine"), source.get("retrieved_at"), _now()),
                )
                ids.append(int(cur.lastrowid))
        return ids

    def list_observation_sources(self, observation_id: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT id,observation_id,rank,url,title,snippet,engine,retrieved_at,"
            "created_at FROM observation_sources WHERE observation_id=? "
            "ORDER BY COALESCE(rank, 2147483647), id",
            (observation_id,),
        )

    def recent_observations(self, limit: int = 24, *, exclude_heldout: bool = True,
                            exclude_session: str | None = None,
                            exclude_mock: bool = True,
                            exclude_worlds: Iterable[str] = (),
                            include_synthetic_sessions: bool = False,
                            exclude_modes: Iterable[str] = ()
                            ) -> list[dict[str, Any]]:
        """Newest observations first.  Held-out probes and mock plumbing runs
        are excluded by default so a cross-session brief cannot leak calibration
        targets or confuse scripted runs with research evidence.  ``exclude_worlds``
        lets research-facing callers hide calibration worlds such as ``synthetic``
        without deleting the rows, and ``include_synthetic_sessions=True`` restores
        rows recorded by a ``sessions.mode='synthetic'`` session."""
        exclude_modes = tuple(exclude_modes)
        clauses: list[str] = []
        params: list[Any] = []
        if exclude_heldout:
            clauses.append("is_heldout=0")
        if exclude_session:
            clauses.append("(session_id IS NULL OR session_id != ?)")
            params.append(exclude_session)
        if exclude_mock or not include_synthetic_sessions or exclude_modes:
            clauses.append(research_session_sql(
                include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions,
                exclude_modes=exclude_modes))
        worlds = tuple(dict.fromkeys(exclude_worlds))
        if worlds:
            clauses.append("(world IS NULL OR world NOT IN (" +
                           ",".join("?" for _ in worlds) + "))")
            params.extend(worlds)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(200, int(limit))))
        return self.all(
            "SELECT id,session_id,world,action,action_json,features_json,content,"
            "trust,is_heldout,source,content_hash,requested_url,final_url,"
            "retrieved_at,http_status,content_type,raw_sha256,provenance_json,"
            "created_at FROM observations" + where +
            " ORDER BY created_at DESC, rowid DESC LIMIT ?", tuple(params))

    def recent_activity(self, sessions: int = 3, *, exclude_session: str | None = None,
                        exclude_mock: bool = True,
                        exclude_worlds: Iterable[str] = (),
                        limit: int = 8,
                        include_synthetic_sessions: bool = False,
                        exclude_modes: Iterable[str] = ()
                        ) -> list[dict[str, Any]]:
        """Observation counts by world.action over the most recent sessions.

        Diagnostic only: it makes repetition visible without scoring it.  Mock
        and synthetic-mode sessions, plus named calibration worlds, are hidden
        by default.
        """
        exclude_modes = tuple(exclude_modes)
        sub = "SELECT id FROM sessions"
        conds: list[str] = []
        params: list[Any] = []
        if exclude_session:
            conds.append("id != ?")
            params.append(exclude_session)
        if exclude_mock or not include_synthetic_sessions or exclude_modes:
            conds.append(research_session_sql(
                "id", include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions,
                exclude_modes=exclude_modes))
        if conds:
            sub += " WHERE " + " AND ".join(conds)
        sub += " ORDER BY started_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(50, int(sessions))))
        outer: list[str] = [f"session_id IN ({sub})"]
        worlds = tuple(dict.fromkeys(exclude_worlds))
        if worlds:
            outer.append("world NOT IN (" + ",".join("?" for _ in worlds) + ")")
            params.extend(worlds)
        params.append(max(1, min(50, int(limit))))
        return self.all(
            "SELECT world, action, COUNT(*) AS n FROM observations "
            "WHERE " + " AND ".join(outer) +
            " GROUP BY world, action ORDER BY n DESC, world, action LIMIT ?",
            tuple(params))

    def source_breakdown(self, *, limit: int = 25, exclude_mock: bool = True,
                         exclude_worlds: Iterable[str] = (),
                         include_synthetic_sessions: bool = False
                         ) -> dict[str, Any]:
        """Aggregate observation sources by domain and provenance metadata.

        Domains come from ``source``/``requested_url``/``final_url``; engines,
        cache hits and PDFs come from ``provenance_json``.  Counts are returned
        highest-first so API status can show what evidence exists.  Research
        scope hides mock and synthetic-mode sessions unless asked for.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if exclude_mock or not include_synthetic_sessions:
            clauses.append(research_session_sql(
                include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions))
        worlds = tuple(dict.fromkeys(exclude_worlds))
        if worlds:
            clauses.append("(world IS NULL OR world NOT IN (" +
                           ",".join("?" for _ in worlds) + "))")
            params.extend(worlds)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.all(
            "SELECT source,requested_url,final_url,provenance_json FROM observations" +
            where, tuple(params))
        domains: dict[str, int] = {}
        sources: dict[str, int] = {}
        engines: dict[str, int] = {}
        cache_hits = 0
        pdf_documents = 0
        for row in rows:
            source = row.get("source")
            if source:
                sources[str(source)] = sources.get(str(source), 0) + 1
            for value in (source, row.get("requested_url"), row.get("final_url")):
                domain = _domain_of(value)
                if domain:
                    domains[domain] = domains.get(domain, 0) + 1
                    break
            provenance = util.loads(row.get("provenance_json"), {})
            if not isinstance(provenance, dict):
                continue
            names = provenance.get("engines")
            if names is None and provenance.get("engine"):
                names = [provenance.get("engine")]
            if isinstance(names, str):
                names = [names]
            if isinstance(names, (list, tuple)):
                for name in names:
                    if name:
                        engines[str(name)] = engines.get(str(name), 0) + 1
            if provenance.get("cache_hit") or provenance.get("cache_hits"):
                cache_hits += 1
            if provenance.get("pdf"):
                pdf_documents += 1

        def _top(counts: dict[str, int], key: str) -> list[dict[str, Any]]:
            ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            return [{key: name, "count": n} for name, n in ordered[:max(1, int(limit))]]

        return {
            "domains": _top(domains, "domain"),
            "sources": _top(sources, "source"),
            "engines": _top(engines, "engine"),
            "cache_hits": cache_hits,
            "pdf_documents": pdf_documents,
        }

    def recent_artifacts(self, limit: int = 8, *,
                         exclude_mock: bool = True,
                         include_synthetic_sessions: bool = False,
                         exclude_modes: Iterable[str] = ()
                         ) -> list[dict[str, Any]]:
        limit = max(1, min(100, int(limit)))
        exclude_modes = tuple(exclude_modes)
        if exclude_mock or not include_synthetic_sessions or exclude_modes:
            pred = research_session_sql(
                "a.session_id", include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions,
                exclude_modes=exclude_modes)
            return self.all(
                "SELECT a.id,a.name,a.kind,a.path,a.hash,a.size,a.created_at "
                "FROM artifacts a WHERE " + pred +
                " ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?", (limit,))
        return self.all(
            "SELECT id,name,kind,path,hash,size,created_at FROM artifacts "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))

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
        row = self.one("SELECT * FROM questions WHERE id=?", (qid,))
        if row is not None:
            row["latest_conclusion"] = self.latest_conclusion(qid)
        return row

    def update_question(self, qid: str, **fields: Any) -> None:
        # Retained for compatibility; lifecycle changes must go through the
        # explicit transition methods below so history is never overwritten.
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE questions SET {cols} WHERE id=?", (*fields.values(), qid))

    def _transition_question(self, qid: str, *, event: str,
                             allowed_from: tuple[str, ...], to_status: str,
                             note: str | None,
                             evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        evidence = evidence or {}
        with self.tx() as c:
            row = c.execute("SELECT status FROM questions WHERE id=?", (qid,)).fetchone()
            if row is None:
                raise KeyError(f"unknown question {qid!r}")
            from_status = str(row["status"])
            if from_status not in allowed_from:
                raise ValueError(
                    f"cannot {event} question {qid!r}: status is {from_status!r}; "
                    f"expected one of {allowed_from}")
            created_at = _now()
            event_id = util.new_id("QEV")
            c.execute("UPDATE questions SET status=? WHERE id=?", (to_status, qid))
            c.execute(
                "INSERT INTO question_events(id,question_id,event,from_status,"
                "to_status,note,evidence_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (event_id, qid, event, from_status, to_status, note,
                 util.dumps(evidence), created_at),
            )
        return {
            "id": event_id,
            "question_id": qid,
            "event": event,
            "from_status": from_status,
            "to_status": to_status,
            "note": note,
            "evidence": evidence,
            "created_at": created_at,
        }

    def park_question(self, qid: str, note: str | None = None) -> dict[str, Any]:
        """Transition open -> parked.  A parked question keeps its history."""
        return self._transition_question(
            qid, event="park", allowed_from=("open",), to_status="parked", note=note)

    def conclude_question(self, qid: str, *, note: str,
                          episode_ids: Sequence[str] | None = None,
                          experiment_ids: Sequence[str] | None = None,
                          observation_ids: Sequence[str] | None = None) -> dict[str, Any]:
        """Transition open|parked -> concluded; a non-empty note is required.

        Linked evidence ids are stored with the event.  Prior conclusions are
        never overwritten: reopening and concluding again appends a new event.
        """
        if not isinstance(note, str) or not note.strip():
            raise ValueError("concluding a question requires a non-empty note")
        evidence: dict[str, Any] = {}
        if episode_ids:
            evidence["episode_ids"] = list(episode_ids)
        if experiment_ids:
            evidence["experiment_ids"] = list(experiment_ids)
        if observation_ids:
            evidence["observation_ids"] = list(observation_ids)
        return self._transition_question(
            qid, event="conclude", allowed_from=("open", "parked"),
            to_status="concluded", note=note, evidence=evidence)

    def reopen_question(self, qid: str, note: str | None = None) -> dict[str, Any]:
        """Transition concluded -> open without deleting the conclusion."""
        return self._transition_question(
            qid, event="reopen", allowed_from=("concluded",), to_status="open",
            note=note)

    def question_status_history(self, qid: str) -> list[dict[str, Any]]:
        if self.one("SELECT id FROM questions WHERE id=?", (qid,)) is None:
            raise KeyError(f"unknown question {qid!r}")
        rows = self.all(
            "SELECT id,question_id,event,from_status,to_status,note,evidence_json,"
            "created_at FROM question_events WHERE question_id=? "
            "ORDER BY created_at, rowid", (qid,))
        for row in rows:
            row["evidence"] = util.loads(row.get("evidence_json"), {})
        return rows

    def latest_conclusion(self, qid: str) -> dict[str, Any] | None:
        row = self.one(
            "SELECT id,question_id,event,from_status,to_status,note,evidence_json,"
            "created_at FROM question_events WHERE question_id=? AND event='conclude' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (qid,))
        if row is None:
            return None
        row["evidence"] = util.loads(row.get("evidence_json"), {})
        return row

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
                       is_heldout: bool = False, target_key: str | None = None,
                       context: Any = None) -> str:
        """Register a prediction.

        ``context`` (or a value derived from ``target``) becomes the identity
        used by :meth:`match_prediction`; ``target_key`` defaults to a
        canonical JSON encoding of that context.
        """
        pid = util.new_id("P")
        derived_context = derive_prediction_context(target, context)
        key = target_key if target_key is not None else util.dumps(derived_context)
        with self.tx() as c:
            c.execute(
                "INSERT INTO predictions(id,session_id,theory_id,question_id,target_json,"
                "expected_json,target_key,context_json,probability,tolerance,is_heldout,"
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, session_id, theory_id, question_id, util.dumps(target),
                 util.dumps(expected), key, util.dumps(derived_context), probability,
                 tolerance, int(is_heldout), _now()),
            )
        return pid

    # ------------------------------------------------- prediction resolution
    def _load_evidence(self, conn: sqlite3.Connection, kind: str,
                       evidence_id: str) -> dict[str, Any]:
        table = {"observation": "observations",
                 "experiment_run": "experiment_runs"}.get(kind)
        if table is None:
            raise ValueError(f"unsupported evidence kind {kind!r}")
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (evidence_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown {kind} {evidence_id!r}")
        return dict(row)

    def _evidence_timestamp(self, kind: str, evidence: dict[str, Any]) -> Any:
        if kind == "observation":
            return evidence.get("created_at")
        return (evidence.get("ended_at") or evidence.get("started_at")
                or evidence.get("created_at"))

    def _evidence_session_id(self, conn: sqlite3.Connection, kind: str,
                             evidence: dict[str, Any]) -> str | None:
        if kind == "observation":
            return evidence.get("session_id")
        exp = conn.execute(
            "SELECT session_id FROM experiments WHERE id=?",
            (evidence.get("experiment_id"),)).fetchone()
        return exp["session_id"] if exp is not None else None

    def _evidence_context(self, conn: sqlite3.Connection, kind: str,
                          evidence: dict[str, Any],
                          wanted: Iterable[str]) -> dict[str, Any]:
        if kind == "observation":
            context: dict[str, Any] = {
                "world": evidence.get("world"),
                "action": evidence.get("action"),
                "params": util.loads(evidence.get("action_json"), {}),
            }
            features = util.loads(evidence.get("features_json"), {}) or {}
            for name in wanted:
                if name not in context and isinstance(features, dict) and name in features:
                    context[name] = features[name]
            return context
        context = {"experiment_id": evidence.get("experiment_id")}
        if evidence.get("seed") is not None:
            context["seed"] = evidence["seed"]
        if evidence.get("env_hash"):
            context["env_hash"] = evidence["env_hash"]
        metrics = util.loads(evidence.get("metrics_json"), {}) or {}
        if isinstance(metrics, dict):
            for name in wanted:
                if name not in context and name in metrics:
                    context[name] = metrics[name]
        exp = conn.execute("SELECT * FROM experiments WHERE id=?",
                           (evidence.get("experiment_id"),)).fetchone()
        if exp is not None:
            exp = dict(exp)
            for name in wanted:
                if name not in context and exp.get(name) is not None:
                    context[name] = exp[name]
        return context

    def _check_prediction_context(self, conn: sqlite3.Connection,
                                  pred: dict[str, Any], kind: str,
                                  evidence: dict[str, Any]) -> None:
        registered = util.loads(pred.get("context_json"), {})
        if not isinstance(registered, dict) or not registered:
            return
        actual = self._evidence_context(conn, kind, evidence, registered.keys())
        for name, expected in registered.items():
            if name not in actual:
                raise ValueError(
                    f"prediction {pred['id']!r} context mismatch: evidence has no "
                    f"{name!r} (registered {expected!r})")
            if not _context_value_matches(expected, actual[name]):
                raise ValueError(
                    f"prediction {pred['id']!r} context mismatch for {name!r}: "
                    f"registered {expected!r}, evidence {actual[name]!r}")

    def _check_prediction_time(self, pred: dict[str, Any], kind: str,
                               evidence: dict[str, Any]) -> None:
        predicted_at = _parse_iso(pred.get("created_at"))
        evidence_at = _parse_iso(self._evidence_timestamp(kind, evidence))
        if predicted_at is not None and evidence_at is not None:
            if evidence_at < predicted_at:
                raise ValueError(
                    f"prediction {pred['id']!r} was registered at "
                    f"{pred.get('created_at')}; evidence {evidence.get('id')!r} "
                    f"predates it ({self._evidence_timestamp(kind, evidence)})")

    def _evidence_observed(self, pred: dict[str, Any], kind: str,
                           evidence: dict[str, Any]) -> Any:
        target = util.loads(pred.get("target_json"), {})
        if kind == "observation":
            feature = target.get("feature") if isinstance(target, dict) else None
            if not feature:
                raise ValueError(
                    "observation auto-match requires target.feature to select a value")
            features = util.loads(evidence.get("features_json"), {}) or {}
            if not isinstance(features, dict) or feature not in features:
                raise ValueError(
                    f"observation {evidence.get('id')!r} has no feature {feature!r}")
            return features[feature]
        metric = target.get("metric") if isinstance(target, dict) else None
        if not metric:
            raise ValueError(
                "experiment-run auto-match requires target.metric to select a value")
        metrics = util.loads(evidence.get("metrics_json"), {}) or {}
        if not isinstance(metrics, dict) or metric not in metrics:
            raise ValueError(
                f"experiment run {evidence.get('id')!r} has no metric {metric!r}")
        return metrics[metric]

    def _resolve_prediction(self, pid: str, observed: Any, *,
                            observation_id: str | None = None,
                            experiment_run_id: str | None = None,
                            resolved_by_session_id: str | None = None,
                            resolved_at: str | None = None,
                            note: str | None = None) -> dict[str, Any]:
        if observation_id is not None and experiment_run_id is not None:
            raise ValueError("provide at most one of observation_id or experiment_run_id")
        kind: str | None = None
        evidence_id: str | None = None
        if observation_id is not None:
            kind, evidence_id = "observation", str(observation_id)
        elif experiment_run_id is not None:
            kind, evidence_id = "experiment_run", str(experiment_run_id)
        with self.tx() as c:
            row = c.execute("SELECT * FROM predictions WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise KeyError(pid)
            pred = dict(row)
            if pred.get("resolved"):
                raise ValueError(
                    f"prediction {pid!r} is already resolved at "
                    f"{pred.get('resolved_at')}; resolution is immutable")
            evidence: dict[str, Any] | None = None
            if kind is not None and evidence_id is not None:
                evidence = self._load_evidence(c, kind, evidence_id)
                self._check_prediction_time(pred, kind, evidence)
                self._check_prediction_context(c, pred, kind, evidence)
                if resolved_by_session_id is None:
                    resolved_by_session_id = self._evidence_session_id(
                        c, kind, evidence)
                if observed is None:
                    observed = self._evidence_observed(pred, kind, evidence)
            expected = util.loads(pred["expected_json"], {})
            tolerance = pred["tolerance"]
            error_value: float | None
            brier: float | None = None
            error_kind = expected.get("kind", "numeric")
            if error_kind == "numeric":
                try:
                    err = abs(float(expected["value"]) - float(observed))
                except (TypeError, ValueError, KeyError):
                    err = None
                error_value = err
                success = err is not None and (tolerance is None
                                               or err <= float(tolerance))
                error_kind = "mae"
            elif error_kind == "categorical":
                err = 0.0 if str(expected.get("value")) == str(observed) else 1.0
                error_value = err
                success = err == 0.0
                error_kind = "categorical"
            elif error_kind == "probability":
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
            finished_at = resolved_at or _now()
            c.execute(
                "UPDATE predictions SET resolved=1,resolved_at=?,error_kind=?,"
                "error_value=?,brier=?,resolved_by_kind=?,resolved_by_id=?,"
                "resolved_session_id=?,resolution_note=? WHERE id=?",
                (finished_at, error_kind, error_value, brier, kind, evidence_id,
                 resolved_by_session_id, note, pid),
            )
            if not success:
                c.execute(
                    "INSERT INTO surprises(id,session_id,prediction_id,expected_json,"
                    "observed_json,error_value,classification,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (util.new_id("SUP"), pred["session_id"], pid, pred["expected_json"],
                     util.dumps(observed), error_value, "unknown", _now()),
                )
        return {
            "prediction_id": pid,
            "success": success,
            "error_kind": error_kind,
            "error_value": error_value,
            "brier": brier,
            "resolved_at": finished_at,
            "resolved_by_kind": kind,
            "resolved_by_id": evidence_id,
            "resolved_session_id": resolved_by_session_id,
            "resolution_note": note,
        }

    def resolve_prediction(self, pid: str, observed: Any, *,
                           observation_id: str | None = None,
                           experiment_run_id: str | None = None,
                           resolved_by_session_id: str | None = None,
                           resolved_at: str | None = None,
                           note: str | None = None) -> dict[str, Any]:
        """Explicitly resolve a prediction once.

        Supplying ``observation_id`` or ``experiment_run_id`` records the
        evidence that resolved it and enforces temporal ordering and context
        compatibility.  A already-resolved prediction raises ``ValueError``;
        historical rows are never overwritten.
        """
        return self._resolve_prediction(
            pid, observed, observation_id=observation_id,
            experiment_run_id=experiment_run_id,
            resolved_by_session_id=resolved_by_session_id,
            resolved_at=resolved_at, note=note)

    def match_prediction(self, prediction_id: str, *,
                         observation_id: str | None = None,
                         experiment_run_id: str | None = None,
                         resolved_by_session_id: str | None = None,
                         note: str | None = None) -> dict[str, Any]:
        """Resolve a prediction against explicitly identified evidence.

        Exactly one evidence id is required; this keeps matching deterministic
        instead of guessing among several candidates.  Timestamp and context
        checks from :meth:`resolve_prediction` apply.
        """
        if (observation_id is None) == (experiment_run_id is None):
            raise ValueError(
                "match_prediction requires exactly one of observation_id or "
                "experiment_run_id")
        pred = self.one("SELECT * FROM predictions WHERE id=?", (prediction_id,))
        if pred is None:
            raise KeyError(f"unknown prediction {prediction_id!r}")
        target = util.loads(pred.get("target_json"), {})
        target_kind = target.get("kind") if isinstance(target, dict) else None
        if observation_id is not None and target_kind != "observation":
            raise ValueError(
                f"prediction {prediction_id!r} is not an observation prediction")
        if experiment_run_id is not None and target_kind != "experiment":
            raise ValueError(
                f"prediction {prediction_id!r} is not an experiment prediction")
        return self._resolve_prediction(
            prediction_id, None, observation_id=observation_id,
            experiment_run_id=experiment_run_id,
            resolved_by_session_id=resolved_by_session_id, note=note)

    def unresolved_predictions(self, session_id: str | None = None, *,
                               include_mock: bool = False,
                               include_synthetic: bool = False
                               ) -> list[dict[str, Any]]:
        """Return unresolved predictions in research scope by default.

        ``None`` means every research session, so a prediction registered in
        session A can still be discovered and resolved from session B; that
        cross-session discovery applies the research predicate.  An explicit
        ``session_id`` is a deliberate single-session scope (the running
        session needs its own working predictions even when it is a scripted
        harness), so it is returned as-is.  Explicit include flags restore
        mock/legacy-mock or synthetic-mode sessions in the unscoped view.
        """
        if session_id:
            return self.all(
                "SELECT * FROM predictions WHERE resolved=0 AND session_id=? "
                "ORDER BY created_at",
                (session_id,),
            )
        scope = research_session_sql(
            include_mock=include_mock,
            include_synthetic_sessions=include_synthetic)
        return self.all(
            f"SELECT * FROM predictions WHERE resolved=0 AND {scope} "
            "ORDER BY created_at")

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

    def create_confirmatory_experiment(
            self, *, session_id: str | None, title: str, entrypoint: str,
            frozen_dir: str, code_hash: str, target: Any, expected: Any,
            protocol: str | None = None, criteria: Any = None,
            mode: str = "confirmatory", question_id: str | None = None,
            theory_id: str | None = None, probability: float | None = None,
            tolerance: float | None = None, is_heldout: bool = False,
            experiment_id: str | None = None, target_key: str | None = None,
            context: Any = None) -> dict[str, Any]:
        """Freeze a confirmatory experiment and pre-register its prediction.

        The experiment and prediction are inserted in one transaction.  When
        ``target`` is a dict without an ``experiment_id`` the generated id is
        injected before insertion, so the prediction can target metrics that
        only exist after the experiment row is created.  ``context`` (default:
        the injected experiment id) is the identity used by
        :meth:`match_prediction`.  Returns
        ``{"experiment_id": ..., "prediction_id": ...}``.
        """
        eid = experiment_id or util.new_id("EXP")
        pid = util.new_id("P")
        prediction_target = target
        if isinstance(target, dict) and not target.get("experiment_id"):
            prediction_target = {**target, "experiment_id": eid}
        derived_context = derive_prediction_context(prediction_target, context)
        key = target_key if target_key is not None else util.dumps(derived_context)
        with self.tx() as c:
            c.execute(
                "INSERT INTO experiments(id,session_id,question_id,theory_id,prediction_id,"
                "title,mode,protocol,criteria_json,entrypoint,frozen_dir,code_hash,status,"
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid, session_id, question_id, theory_id, pid, title, mode, protocol,
                 util.dumps(criteria or []), entrypoint, frozen_dir, code_hash,
                 "frozen", _now()),
            )
            c.execute(
                "INSERT INTO predictions(id,session_id,theory_id,question_id,target_json,"
                "expected_json,target_key,context_json,probability,tolerance,is_heldout,"
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, session_id, theory_id, question_id,
                 util.dumps(prediction_target), util.dumps(expected), key,
                 util.dumps(derived_context), probability, tolerance,
                 int(is_heldout), _now()),
            )
        return {"experiment_id": eid, "prediction_id": pid}

    def link_prediction_to_experiment(self, prediction_id: str,
                                      experiment_id: str) -> dict[str, Any]:
        """Link an existing prediction and experiment atomically.

        Both rows must exist.  The experiment records the prediction id and the
        prediction target gains ``experiment_id`` (a conflicting prior target
        id is rejected rather than silently overwritten).  The prediction
        context identity is updated in the same transaction.
        """
        with self.tx() as c:
            pred = c.execute(
                "SELECT * FROM predictions WHERE id=?", (prediction_id,)).fetchone()
            if pred is None:
                raise KeyError(f"unknown prediction {prediction_id!r}")
            exp = c.execute(
                "SELECT id FROM experiments WHERE id=?", (experiment_id,)).fetchone()
            if exp is None:
                raise KeyError(f"unknown experiment {experiment_id!r}")
            target = util.loads(pred["target_json"], {})
            if not isinstance(target, dict):
                target = {"target": target}
            existing = target.get("experiment_id")
            if existing is not None and str(existing) != str(experiment_id):
                raise ValueError(
                    f"prediction {prediction_id!r} already targets experiment "
                    f"{existing!r}, not {experiment_id!r}")
            target["experiment_id"] = experiment_id
            context = util.loads(pred["context_json"], {})
            if not isinstance(context, dict):
                context = {}
            previous_context = util.dumps(context)
            context["experiment_id"] = experiment_id
            new_context = util.dumps(context)
            target_key = pred["target_key"]
            if target_key is None or target_key == previous_context:
                target_key = new_context
            c.execute(
                "UPDATE predictions SET target_json=?,context_json=?,target_key=? "
                "WHERE id=?",
                (util.dumps(target), new_context, target_key, prediction_id))
            c.execute("UPDATE experiments SET prediction_id=? WHERE id=?",
                      (prediction_id, experiment_id))
        return {"prediction_id": prediction_id, "experiment_id": experiment_id}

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
                        exclude_mock: bool = False,
                        include_synthetic_sessions: bool = False
                        ) -> list[dict[str, Any]]:
        """Newest episodes, newest first.

        Synthetic-mode sessions are hidden unless
        ``include_synthetic_sessions=True``.  ``exclude_mock=True`` keeps the
        historical journal semantics of hiding only ``trigger='mock'`` runs:
        the loop's scripted test harness uses an explicit non-mock trigger and
        must still be able to restore its own prior episodes.  Research-facing
        lists that need legacy ``model_meta.kind='mock'`` exclusion use
        :func:`research_session_sql` directly.
        """
        limit = max(1, min(100, int(limit)))
        clauses: list[str] = []
        if exclude_mock:
            clauses.append("COALESCE(trigger,'')='mock'")
        if not include_synthetic_sessions:
            clauses.append("COALESCE(mode,'')='synthetic'")
        if clauses:
            pred = ("(e.session_id IS NULL OR e.session_id NOT IN "
                    "(SELECT id FROM sessions WHERE " + " OR ".join(clauses) + "))")
            return self.all(
                "SELECT e.* FROM episodes e WHERE " + pred +
                " ORDER BY e.created_at DESC, e.rowid DESC LIMIT ?", (limit,))
        return self.all(
            "SELECT * FROM episodes ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,))

    # --------------------------------------------------------------- artifacts
    def add_artifact(self, *, session_id: str | None, name: str, path: str, hash: str | None,
                     size: int | None, kind: str = "file", manifest: Any = None,
                     content_type: str | None = None, step_id: int | None = None,
                     source: str | None = None) -> str:
        aid = util.new_id("ART")
        with self.tx() as c:
            c.execute(
                "INSERT INTO artifacts(id,session_id,name,kind,path,hash,size,manifest_json,"
                "content_type,step_id,source,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, session_id, name, kind, path, hash, size,
                 util.dumps(manifest or {}), content_type,
                 None if step_id is None else int(step_id), source, _now()),
            )
        return aid

    def list_artifacts(self, limit: int = 50, *, registered: bool | None = None,
                       exclude_mock: bool = True,
                       session_id: str | None = None,
                       include_synthetic_sessions: bool = False
                       ) -> list[dict[str, Any]]:
        """List artifact rows with their v2 metadata in research scope.

        ``registered`` is accepted for symmetry with the lab-file scanner: the
        database only contains registered artifacts, so ``None``/``True`` return
        rows and ``False`` returns an empty list (used to state that no
        unregistered artifacts can be described from the database alone).
        Mock/legacy-mock and synthetic-mode sessions are hidden by default.
        """
        if registered is False:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("a.session_id=?")
            params.append(session_id)
        if exclude_mock or not include_synthetic_sessions:
            clauses.append(research_session_sql(
                "a.session_id", include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(500, int(limit))))
        return self.all(
            "SELECT a.id,a.session_id,a.name,a.kind,a.path,a.hash,a.size,"
            "a.manifest_json,a.content_type,a.step_id,a.source,a.created_at "
            "FROM artifacts a" + where +
            " ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?", tuple(params))

    def registered_artifact_paths(self, *, session_id: str | None = None,
                                  exclude_mock: bool = True,
                                  include_synthetic_sessions: bool = False
                                  ) -> set[str]:
        """Return the set of paths already registered in the database.

        Tools comparing scanned lab files against this set can surface
        unregistered files without the store needing filesystem access.
        Research scope is the default.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id=?")
            params.append(session_id)
        if exclude_mock or not include_synthetic_sessions:
            clauses.append(research_session_sql(
                include_mock=not exclude_mock,
                include_synthetic_sessions=include_synthetic_sessions))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return {str(row["path"]) for row in
                self.all("SELECT path FROM artifacts" + where, tuple(params))}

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

    def list_notes(self, *, session_mode: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        """List notes, optionally scoped to sessions of one mode.

        A note's mode is derived from its session row, so no schema change is
        needed to keep free-mode memories separate from open-mode research
        notes.  Notes with no session (harness-level rows) are excluded by a
        mode filter.
        """
        limit = max(1, min(500, int(limit)))
        if session_mode is None:
            return self.all(
                "SELECT id,session_id,text,observation_ids,created_at FROM notes "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
        return self.all(
            "SELECT n.id,n.session_id,n.text,n.observation_ids,n.created_at "
            "FROM notes n JOIN sessions s ON s.id=n.session_id "
            "WHERE s.mode=? ORDER BY n.created_at DESC, n.rowid DESC LIMIT ?",
            (session_mode, limit))

    def _note_in_scope(self, c: sqlite3.Connection, note_id: str,
                       session_mode: str | None) -> bool:
        if session_mode is None:
            row = c.execute("SELECT id FROM notes WHERE id=?", (note_id,)).fetchone()
        else:
            row = c.execute(
                "SELECT n.id FROM notes n JOIN sessions s ON s.id=n.session_id "
                "WHERE n.id=? AND s.mode=?", (note_id, session_mode)).fetchone()
        return row is not None

    def update_note(self, note_id: str, text: str, *,
                    session_mode: str | None = None) -> bool:
        """Replace a note's text and keep its FTS entry in sync.

        Returns ``False`` when the note does not exist or belongs to a session
        outside ``session_mode`` (nothing is changed in that case).
        """
        with self.tx() as c:
            if not self._note_in_scope(c, note_id, session_mode):
                return False
            c.execute("UPDATE notes SET text=? WHERE id=?", (text, note_id))
            c.execute("DELETE FROM notes_fts WHERE n_id=?", (note_id,))
            c.execute("INSERT INTO notes_fts(n_id,text) VALUES (?,?)",
                      (note_id, text))
        return True

    def delete_note(self, note_id: str, *, session_mode: str | None = None) -> bool:
        """Remove a note row and its FTS entry (no tombstone is kept)."""
        with self.tx() as c:
            if not self._note_in_scope(c, note_id, session_mode):
                return False
            c.execute("DELETE FROM notes_fts WHERE n_id=?", (note_id,))
            c.execute("DELETE FROM notes WHERE id=?", (note_id,))
        return True

    # --------------------------------------------------------------- retrieval
    def search(self, query: str, kinds: tuple[str, ...] = ("observations", "questions",
                                                          "theories", "episodes", "notes"),
               limit: int = 8, *, include_mock: bool = False,
               include_synthetic: bool = False) -> list[dict[str, Any]]:
        """Full-text memory search in research scope by default.

        Mock/legacy-mock sessions and synthetic-mode sessions (plus
        ``synthetic``-world observations) are filtered before ranking, so a
        scripted or calibration row never displaces a research hit.  Pass the
        include flags for raw recall; nothing is deleted.
        """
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
        scope_sql = research_session_sql(
            "b.session_id", include_mock=include_mock,
            include_synthetic_sessions=include_synthetic)
        for kind in kinds:
            if kind not in tables:
                continue
            fts, idcol, base, base_id = tables[kind]
            conds = [f"{fts} MATCH ?", scope_sql]
            params: list[Any] = [match]
            if kind == "observations" and not include_synthetic:
                marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
                conds.append(f"(b.world IS NULL OR b.world NOT IN ({marks}))")
                params.extend(SYNTHETIC_WORLDS)
            params.append(per)
            try:
                rows = self.all(
                    f"SELECT {fts}.{idcol} AS item_id, bm25({fts}) AS score, "
                    f"snippet({fts},0,'[',']','…',12) AS snip "
                    f"FROM {fts} JOIN {base} b ON b.{base_id}={fts}.{idcol} "
                    "WHERE " + " AND ".join(conds) +
                    " ORDER BY score LIMIT ?",
                    tuple(params),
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
    def stats(self, *, include_mock: bool = False, include_synthetic: bool = False,
              raw: bool = False) -> dict[str, Any]:
        """Counts for the research surface.

        By default mock sessions (including legacy ``model_meta.kind='mock'``
        rows), synthetic-mode sessions and synthetic-world observations are
        omitted from every table count.  ``include_synthetic=True`` restores
        both synthetic worlds and synthetic-mode sessions consistently, and
        ``raw=True`` restores all-inclusive counts.  ``worlds`` and ``excluded``
        are always populated so consumers can see what the filter hid.
        """
        if raw:
            include_mock = True
            include_synthetic = True
        conn = self.connect()
        out: dict[str, Any] = {}
        session_scope = research_session_sql(
            "id", include_mock=include_mock,
            include_synthetic_sessions=include_synthetic)
        out["sessions"] = int(conn.execute(
            f"SELECT COUNT(*) FROM sessions WHERE {session_scope}"
        ).fetchone()[0])
        tables = ("steps", "observations", "questions", "theories", "predictions",
                  "revisions", "actions", "surprises", "experiments", "experiment_runs",
                  "episodes", "artifacts", "notes")
        scope_sql = research_session_sql(
            include_mock=include_mock,
            include_synthetic_sessions=include_synthetic)
        for table in tables:
            if table == "experiment_runs":
                cond = ("1=1" if include_mock and include_synthetic else
                        "experiment_id IN (SELECT id FROM experiments WHERE " +
                        scope_sql + ")")
            else:
                cond = scope_sql
            if table == "observations" and not include_synthetic:
                marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
                cond += f" AND world NOT IN ({marks})"
                params: tuple[Any, ...] = SYNTHETIC_WORLDS
            else:
                params = ()
            out[table] = int(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {cond}", params).fetchone()[0])
        out["unresolved_predictions"] = int(conn.execute(
            "SELECT COUNT(*) FROM predictions WHERE resolved=0 AND " + scope_sql
        ).fetchone()[0])
        out["db_bytes"] = self.path.stat().st_size if self.path.exists() else 0
        out["worlds"] = {
            str(row["world"]): int(row["n"]) for row in conn.execute(
                "SELECT world, COUNT(*) AS n FROM observations "
                "GROUP BY world ORDER BY n DESC, world")
        }
        mock_cond = ("COALESCE(trigger,'')='mock' OR " + _legacy_mock_sql())
        mock_sessions = int(conn.execute(
            f"SELECT COUNT(*) FROM sessions WHERE {mock_cond}"
        ).fetchone()[0])
        mock_observations = int(conn.execute(
            "SELECT COUNT(*) FROM observations WHERE session_id IN "
            f"(SELECT id FROM sessions WHERE {mock_cond})"
        ).fetchone()[0])
        synthetic_sessions = int(conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE COALESCE(mode,'')='synthetic'"
        ).fetchone()[0])
        synthetic_session_observations = int(conn.execute(
            "SELECT COUNT(*) FROM observations WHERE session_id IN "
            "(SELECT id FROM sessions WHERE COALESCE(mode,'')='synthetic')"
        ).fetchone()[0])
        marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
        synthetic_observations = int(conn.execute(
            f"SELECT COUNT(*) FROM observations WHERE world IN ({marks})",
            SYNTHETIC_WORLDS).fetchone()[0])
        out["excluded"] = {
            "mock_sessions": mock_sessions,
            "mock_observations": mock_observations,
            "synthetic_sessions": synthetic_sessions,
            "synthetic_session_observations": synthetic_session_observations,
            "synthetic_observations": synthetic_observations,
        }
        out["filters"] = {
            "include_mock": include_mock,
            "include_synthetic": include_synthetic,
            "raw": bool(raw),
        }
        return out


def open_store(paths: Paths, migrate: bool = True) -> Store:
    store = Store(paths)
    if migrate:
        store.migrate()
    return store
