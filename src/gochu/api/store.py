"""Read-only access to the canonical Gochu database.

Every connection is opened with SQLite's ``mode=ro`` URI, ``query_only=ON`` and
a busy timeout.  A fresh connection is used per request, which tolerates the
harness replacing/migrating the database and avoids cross-thread connection
sharing.  The harness remains the only writer.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

from .. import util
from ..db import SCHEMA_VERSION, SYNTHETIC_WORLDS, _domain_of
from .serialize import SINGULAR, normalize_ts, serialize_row, truncate_label

KEY_TABLES = (
    "schema_migrations", "sessions", "steps", "observations", "questions",
    "theories", "predictions", "revisions", "actions", "surprises", "experiments",
    "experiment_runs", "episodes", "artifacts", "notes", "retrieval_log",
    "observation_sources", "question_events",
)

# Tables whose rows are tied to a session and therefore participate in the
# research-facing default that hides scripted (mock) plumbing.
_SESSION_SCOPED_TABLES = {
    "steps", "observations", "questions", "theories", "predictions", "revisions",
    "actions", "surprises", "experiments", "episodes", "artifacts", "notes",
    "retrieval_log",
}
REQUIRED_TABLES = ("sessions", "steps", "questions", "observations")

_SESSION_PROVENANCE = (
    "CASE "
    "WHEN trigger = 'mock' "
    "OR COALESCE(model_meta_json,'') LIKE '%\"kind\":\"mock\"%' "
    "OR COALESCE(model_meta_json,'') LIKE '%\"kind\": \"mock\"%' "
    "THEN 'mock' "
    "WHEN mode = 'synthetic' OR trigger = 'calibration' THEN 'calibration' "
    "WHEN COALESCE(model_meta_json,'') LIKE '%\"kind\":\"llama\"%' "
    "OR COALESCE(model_meta_json,'') LIKE '%\"kind\": \"llama\"%' "
    "THEN 'real' "
    "ELSE 'unknown' END"
)
PROVENANCE_VALUES = ("real", "mock", "calibration", "unknown")

# A session is mock when its trigger is mock or (for older rows) its recorded
# model metadata says kind=mock.  A synthetic/calibration session is recorded
# with mode='synthetic'.  These two dimensions are deliberately separate so
# include_mock and include_synthetic can restore one without the other.
_MOCK_SESSION_SQL = (
    "COALESCE(trigger,'') = 'mock' "
    "OR COALESCE(model_meta_json,'') LIKE '%\"kind\":\"mock\"%' "
    "OR COALESCE(model_meta_json,'') LIKE '%\"kind\": \"mock\"%'"
)
_SYNTHETIC_SESSION_SQL = "COALESCE(mode,'') = 'synthetic'"


def _research_session_sql(column: str = "session_id", *,
                          include_mock: bool = False,
                          include_synthetic: bool = False) -> str:
    """SQL predicate for the default research scope of API reads.

    Rows tied to a mock session (``trigger='mock'`` or legacy
    ``model_meta.kind='mock'``) and to a synthetic/calibration session
    (``mode='synthetic'``) are excluded unless the matching include flag is
    set.  ``column IS NULL`` stays in scope because harness-level rows are
    real records.

    This intentionally duplicates the intent of ``db.real_session_sql`` but
    adds the legacy model-metadata mock marker and synthetic sessions.  It is
    local to the API layer so it does not depend on unlanded db helpers; the
    two predicates should be unified when the db stream lands
    ``research_session_sql``.
    """
    excluded: list[str] = []
    if not include_mock:
        excluded.append(f"({_MOCK_SESSION_SQL})")
    if not include_synthetic:
        excluded.append(f"({_SYNTHETIC_SESSION_SQL})")
    if not excluded:
        return "1=1"
    condition = " OR ".join(excluded)
    return (f"({column} IS NULL OR {column} NOT IN "
            f"(SELECT id FROM sessions WHERE {condition}))")


def _synthetic_world_sql(column: str = "world") -> str:
    marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
    return f"({column} IS NULL OR {column} NOT IN ({marks}))"


class DatabaseUnavailable(RuntimeError):
    """The canonical database cannot be read right now."""


class BadFilter(ValueError):
    """A query parameter has an invalid value."""


@dataclass(frozen=True)
class Page:
    limit: int
    offset: int
    order: str


@dataclass(frozen=True)
class ResourceSpec:
    table: str
    id_column: str
    time_column: str
    filters: tuple[str, ...] = ()
    bool_filters: tuple[str, ...] = ()
    fts: tuple[str, str] | None = None       # (virtual table, id column)
    special: tuple[str, ...] = ()

    @property
    def allowed_params(self) -> set[str]:
        scoped = ({"include_mock", "include_synthetic"}
                  if (self.table in _SESSION_SCOPED_TABLES
                      or self.table == "experiment_runs")
                  else set())
        return ({"limit", "offset", "order", "pretty", "since", "until"}
                | set(self.filters) | set(self.bool_filters) | set(self.special)
                | scoped | ({"q"} if self.fts else set()))


SPECS: dict[str, ResourceSpec] = {
    "sessions": ResourceSpec(
        "sessions", "id", "started_at",
        filters=("id", "status", "mode", "trigger", "pid"),
        special=("provenance",)),
    "steps": ResourceSpec(
        "steps", "id", "created_at",
        filters=("session_id", "phase", "kind", "status", "n")),
    "observations": ResourceSpec(
        "observations", "id", "created_at",
        filters=("session_id", "world", "action", "trust", "source",
                 "final_url", "requested_url"),
        bool_filters=("is_heldout", "heldout"),
        special=("domain", "provenance", "include_synthetic"),
        fts=("observations_fts", "obs_id")),
    "questions": ResourceSpec(
        "questions", "id", "created_at",
        filters=("session_id", "kind", "status", "parent_id", "mission_link"),
        fts=("questions_fts", "q_id")),
    "theories": ResourceSpec(
        "theories", "id", "created_at",
        filters=("session_id", "question_id", "kind", "model_kind", "supersedes"),
        fts=("theories_fts", "t_id")),
    "predictions": ResourceSpec(
        "predictions", "id", "created_at",
        filters=("session_id", "theory_id", "question_id", "error_kind"),
        bool_filters=("resolved", "is_heldout", "heldout")),
    "revisions": ResourceSpec(
        "revisions", "id", "created_at",
        filters=("session_id", "theory_id")),
    "actions": ResourceSpec(
        "actions", "id", "created_at",
        filters=("session_id", "question_id"),
        bool_filters=("chosen",)),
    "surprises": ResourceSpec(
        "surprises", "id", "created_at",
        filters=("session_id", "prediction_id", "classification")),
    "experiments": ResourceSpec(
        "experiments", "id", "created_at",
        filters=("session_id", "question_id", "theory_id", "prediction_id",
                 "mode", "status")),
    "experiment_runs": ResourceSpec(
        "experiment_runs", "id", "created_at",
        filters=("experiment_id", "status", "exit_code", "seed", "intent_key")),
    "episodes": ResourceSpec(
        "episodes", "id", "created_at",
        filters=("session_id", "outcome"),
        special=("tag",),
        fts=("episodes_fts", "e_id")),
    "artifacts": ResourceSpec(
        "artifacts", "id", "created_at",
        filters=("session_id", "kind", "name")),
    "notes": ResourceSpec(
        "notes", "id", "created_at",
        filters=("session_id",),
        fts=("notes_fts", "n_id")),
    "retrieval_log": ResourceSpec(
        "retrieval_log", "id", "created_at",
        filters=("session_id", "query"),
        bool_filters=("used", "helped")),
}


def _fts_query(text: str) -> str:
    terms = re.findall(r"[A-Za-z0-9_]{2,}", (text or "").lower())
    seen: list[str] = []
    for term in terms:
        if term not in seen:
            seen.append(term)
    return " OR ".join(seen[:16])


def _page(params: dict[str, str], default_size: int, max_size: int) -> Page:
    def integer(name: str, default: int, minimum: int, maximum: int) -> int:
        raw = params.get(name)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise BadFilter(f"{name} must be an integer") from exc
        if not (minimum <= value <= maximum):
            raise BadFilter(f"{name} must be between {minimum} and {maximum}")
        return value

    order = (params.get("order") or "desc").lower()
    if order not in ("asc", "desc"):
        raise BadFilter("order must be 'asc' or 'desc'")
    return Page(limit=integer("limit", default_size, 1, max_size),
                offset=integer("offset", 0, 0, 10**9), order=order)


def _bool(value: str, name: str) -> int:
    low = str(value).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return 1
    if low in ("0", "false", "no", "off"):
        return 0
    raise BadFilter(f"{name} must be a boolean (true/false or 1/0)")


def _integer(value: str, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise BadFilter(f"{name} must be an integer") from exc


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _id_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, (str, int))]
    if isinstance(value, str) and value:
        try:
            parsed = util.loads(value, None)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            return [str(v) for v in parsed if isinstance(v, (str, int))]
    return []


def _origin_ids(row: dict[str, Any]) -> list[str]:
    origin = row.get("origin")
    if isinstance(origin, dict):
        return [str(v) for v in origin.get("observation_ids", []) if v]
    if isinstance(origin, list):
        return [str(v) for v in origin if v]
    return []


class ReadStore:
    """One read-only connection and the queries the API needs."""

    def __init__(self, db_path: Path, *, busy_timeout_ms: int = 15000,
                 immutable: bool = False):
        self.db_path = Path(db_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.immutable = bool(immutable)
        self.conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------- lifecycle
    def __enter__(self) -> "ReadStore":
        if not self.db_path.exists():
            raise DatabaseUnavailable(f"database not found: {self.db_path.name}")
        uri = "file:" + quote(str(self.db_path), safe="/") + "?mode=ro"
        if self.immutable:
            uri += "&immutable=1"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=self.busy_timeout_ms / 1000)
        except sqlite3.Error as exc:
            raise DatabaseUnavailable("cannot open database read-only") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            try:
                conn.execute("PRAGMA trusted_schema=OFF")
            except sqlite3.Error:
                pass
            # Host normalization is shared with the harness so the API's
            # domain filter cannot drift from source_breakdown semantics.
            conn.create_function("gochu_domain", 1, _domain_of,
                                 deterministic=True)
            # A deferred transaction gives every multi-query response one
            # consistent WAL snapshot while the harness keeps writing.
            conn.execute("BEGIN")
        except sqlite3.Error as exc:
            conn.close()
            raise DatabaseUnavailable("cannot prepare read-only connection") from exc
        self.conn = conn
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.conn is not None:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None

    # --------------------------------------------------------------- helpers
    def _execute(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        if self.conn is None:
            raise RuntimeError("ReadStore is not open")
        head = sql.lstrip().upper()
        if not (head.startswith("SELECT") or head.startswith("PRAGMA")):
            raise RuntimeError("read-only store rejected a non-SELECT statement")
        try:
            return self.conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "no such table" in message or "no such column" in message:
                raise DatabaseUnavailable(
                    "database schema is incomplete or newer than this API") from exc
            if "locked" in message or "busy" in message:
                raise DatabaseUnavailable("database is busy; retry shortly") from exc
            raise

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self._execute(sql, params)]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self._execute(sql, params)
        return dict(rows[0]) if rows else None

    def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        rows = self._execute(sql, params)
        return rows[0][0] if rows else None

    # --------------------------------------------------------------- schema
    def schema_version(self) -> int:
        return int(self.scalar("PRAGMA user_version") or 0)

    def table_names(self) -> set[str]:
        rows = self.all("SELECT name FROM sqlite_master WHERE type='table'")
        return {str(row["name"]) for row in rows}

    def journal_mode(self) -> str:
        return str(self.scalar("PRAGMA journal_mode") or "unknown")

    @staticmethod
    def file_sizes(db_path: Path) -> dict[str, int]:
        out: dict[str, int] = {}
        for suffix, name in (("", "db_bytes"), ("-wal", "wal_bytes"), ("-shm", "shm_bytes")):
            path = Path(str(db_path) + suffix)
            try:
                out[name] = path.stat().st_size
            except OSError:
                out[name] = 0
        return out

    # --------------------------------------------------------------- listing
    def _where(self, spec: ResourceSpec, params: dict[str, str],
               *, default_page_size: int, max_page_size: int
               ) -> tuple[str, list[Any], Page]:
        unknown = set(params) - spec.allowed_params
        if unknown:
            raise BadFilter("unknown query parameter(s): " + ", ".join(sorted(unknown)))
        page = _page(params, default_page_size, max_page_size)
        clauses: list[str] = []
        values: list[Any] = []

        # Research-facing default: scripted (mock) and synthetic/calibration
        # sessions are plumbing, not evidence.  They stay queryable with the
        # include flags and are always reachable by id through the detail
        # endpoint.
        if spec.table in _SESSION_SCOPED_TABLES:
            include_mock = (bool(_bool(params["include_mock"], "include_mock"))
                            if "include_mock" in params else False)
            include_synthetic = (bool(_bool(params["include_synthetic"],
                                            "include_synthetic"))
                                 if "include_synthetic" in params else False)
            clause = _research_session_sql(include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            if clause != "1=1":
                clauses.append(clause)

        if spec.table == "experiment_runs":
            include_mock = (bool(_bool(params["include_mock"], "include_mock"))
                            if "include_mock" in params else False)
            include_synthetic = (bool(_bool(params["include_synthetic"],
                                            "include_synthetic"))
                                 if "include_synthetic" in params else False)
            clause = _research_session_sql(include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            if clause != "1=1":
                clauses.append(
                    "experiment_id IN (SELECT id FROM experiments WHERE "
                    + clause + ")")

        if spec.table == "observations":
            include_synthetic = (bool(_bool(params["include_synthetic"],
                                            "include_synthetic"))
                                 if "include_synthetic" in params else False)
            if not include_synthetic:
                marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
                clauses.append(f"(world IS NULL OR world NOT IN ({marks}))")
                values.extend(SYNTHETIC_WORLDS)
            if "provenance" in params:
                provenance = params["provenance"]
                if provenance not in PROVENANCE_VALUES:
                    raise BadFilter("provenance must be one of: " +
                                    ", ".join(PROVENANCE_VALUES))
                expression = f"({_SESSION_PROVENANCE})"
                if provenance == "real":
                    clauses.append(
                        f"(session_id IS NULL OR session_id IN "
                        f"(SELECT id FROM sessions WHERE {expression}=?))")
                else:
                    clauses.append(
                        f"session_id IN (SELECT id FROM sessions "
                        f"WHERE {expression}=?)")
                values.append(provenance)
            if "domain" in params:
                domain = params["domain"].strip().lower()
                if "://" in domain:
                    domain = _domain_of(domain)
                if domain.startswith("www."):
                    domain = domain[4:]
                if not domain:
                    raise BadFilter("domain must be a hostname or URL")
                clauses.append("(gochu_domain(source)=? OR "
                               "gochu_domain(requested_url)=? OR "
                               "gochu_domain(final_url)=?)")
                values.extend([domain, domain, domain])

        if spec.table == "sessions" and "provenance" in params:
            prov = params["provenance"]
            if prov not in PROVENANCE_VALUES:
                raise BadFilter("provenance must be one of: " +
                                ", ".join(PROVENANCE_VALUES))
            clauses.append(f"({_SESSION_PROVENANCE}) = ?")
            values.append(prov)

        for name in spec.filters:
            if name not in params:
                continue
            value: Any = params[name]
            if name in ("n", "pid", "exit_code", "seed"):
                value = _integer(value, name)
            clauses.append(f"{name} = ?")
            values.append(value)

        for name in spec.bool_filters:
            if name not in params:
                continue
            column = "is_heldout" if name == "heldout" else name
            clauses.append(f"{column} = ?")
            values.append(_bool(params[name], name))

        if "tag" in params:
            clauses.append("tags LIKE ? ESCAPE '\\'")
            values.append(_like(params["tag"]))

        if "since" in params:
            clauses.append(f"{spec.time_column} >= ?")
            try:
                values.append(normalize_ts(params["since"]))
            except ValueError as exc:
                raise BadFilter(str(exc)) from exc
        if "until" in params:
            clauses.append(f"{spec.time_column} <= ?")
            try:
                values.append(normalize_ts(params["until"]))
            except ValueError as exc:
                raise BadFilter(str(exc)) from exc

        if spec.fts is not None and "q" in params:
            match = _fts_query(params["q"])
            if not match:
                raise BadFilter("q has no searchable terms (2+ alphanumeric characters)")
            fts, id_column = spec.fts
            clauses.append(f"{spec.id_column} IN "
                           f"(SELECT {id_column} FROM {fts} WHERE {fts} MATCH ?)")
            values.append(match)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, values, page

    # ------------------------------------------------- structured attachments
    def observation_sources(self, observation_id: str) -> list[dict[str, Any]]:
        return self.all(
            "SELECT id,observation_id,rank,url,title,snippet,engine,retrieved_at,"
            "created_at FROM observation_sources WHERE observation_id=? "
            "ORDER BY COALESCE(rank, 2147483647), id", (observation_id,))

    def _observation_sources_map(self,
                                 ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        if not ids:
            return out
        marks = ",".join("?" for _ in ids)
        rows = self.all(
            f"SELECT id,observation_id,rank,url,title,snippet,engine,retrieved_at,"
            f"created_at FROM observation_sources WHERE observation_id IN ({marks}) "
            f"ORDER BY observation_id, COALESCE(rank, 2147483647), id", tuple(ids))
        for row in rows:
            out.setdefault(str(row.get("observation_id")), []).append(row)
        return out

    def _attach_observation_sources(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        mapping = self._observation_sources_map(
            [str(item["id"]) for item in items if item.get("id")])
        for item in items:
            item["sources"] = mapping.get(str(item.get("id")), [])

    def _prediction_experiment_map(self, ids: list[str]
                                   ) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        if not ids:
            return out
        marks = ",".join("?" for _ in ids)
        rows = self.all(
            f"SELECT id,prediction_id,mode,status,title,created_at FROM experiments "
            f"WHERE prediction_id IN ({marks}) ORDER BY created_at, id", tuple(ids))
        for row in rows:
            out.setdefault(str(row.get("prediction_id")), []).append(row)
        return out

    def question_events(self, question_id: str) -> list[dict[str, Any]]:
        rows = self.all(
            "SELECT id,question_id,event,from_status,to_status,note,evidence_json,"
            "created_at FROM question_events WHERE question_id=? "
            "ORDER BY created_at, rowid", (question_id,))
        for row in rows:
            row["evidence"] = util.loads(row.get("evidence_json"), {}) or {}
        return rows

    def latest_conclusion(self, question_id: str) -> dict[str, Any] | None:
        rows = self.all(
            "SELECT id,question_id,event,from_status,to_status,note,evidence_json,"
            "created_at FROM question_events WHERE question_id=? AND event='conclude' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (question_id,))
        if not rows:
            return None
        row = rows[0]
        row["evidence"] = util.loads(row.get("evidence_json"), {}) or {}
        return row

    def list_resource(self, resource: str, params: dict[str, str], *,
                      default_page_size: int = 50, max_page_size: int = 500
                      ) -> tuple[list[dict[str, Any]], int, Page]:
        if resource not in SPECS:
            raise KeyError(resource)
        spec = SPECS[resource]
        where, values, page = self._where(spec, params,
                                          default_page_size=default_page_size,
                                          max_page_size=max_page_size)
        direction = page.order.upper()
        extra_select = f", ({_SESSION_PROVENANCE}) AS provenance" if spec.table == "sessions" else ""
        sql = (f"SELECT *{extra_select} FROM {spec.table}{where} "
               f"ORDER BY {spec.time_column} {direction}, {spec.id_column} {direction} "
               f"LIMIT ? OFFSET ?")
        rows = self.all(sql, [*values, page.limit, page.offset])
        total = int(self.scalar(f"SELECT COUNT(*) FROM {spec.table}{where}", values) or 0)
        items = [serialize_row(resource, row) for row in rows]
        if resource == "observations":
            self._attach_observation_sources(items)
        elif resource == "predictions":
            mapping = self._prediction_experiment_map(
                [str(item["id"]) for item in items if item.get("id")])
            for item in items:
                experiments = mapping.get(str(item.get("id")), [])
                item["experiment_ids"] = [exp["id"] for exp in experiments]
                item["preregistered"] = bool(experiments)
        return items, total, page

    def list_activity(self, params: dict[str, str], *, default_page_size: int = 50,
                      max_page_size: int = 500
                      ) -> tuple[list[dict[str, Any]], int, Page]:
        """Lightweight step list: no detail payload, just stable metadata."""
        spec = SPECS["steps"]
        where, values, page = self._where(spec, params,
                                          default_page_size=default_page_size,
                                          max_page_size=max_page_size)
        direction = page.order.upper()
        rows = self.all(
            f"SELECT id,session_id,n,phase,kind,status,created_at FROM steps{where} "
            f"ORDER BY created_at {direction}, id {direction} LIMIT ? OFFSET ?",
            [*values, page.limit, page.offset])
        total = int(self.scalar(f"SELECT COUNT(*) FROM steps{where}", values) or 0)
        items = [serialize_row("steps", row) for row in rows]
        for item in items:
            item["detail_url"] = f"/v1/steps/{item.get('id')}"
        return items, total, page

    def get_resource(self, resource: str, item_id: str) -> dict[str, Any] | None:
        if resource not in SPECS:
            raise KeyError(resource)
        spec = SPECS[resource]
        value: Any = item_id
        if spec.id_column == "id" and resource in ("steps", "retrieval_log"):
            value = _integer(item_id, "id")
        extra_select = f", ({_SESSION_PROVENANCE}) AS provenance" if spec.table == "sessions" else ""
        row = self.one(f"SELECT *{extra_select} FROM {spec.table} "
                       f"WHERE {spec.id_column} = ?", (value,))
        if row is None:
            return None
        item = serialize_row(resource, row)
        if resource == "observations":
            item["sources"] = self.observation_sources(item_id)
        elif resource == "questions":
            events = self.question_events(item_id)
            item["status_history"] = events
            item["lifecycle_events"] = events
            item["conclusions"] = [event for event in events
                                   if event.get("event") == "conclude"]
            item["latest_conclusion"] = (item["conclusions"][-1]
                                         if item["conclusions"] else None)
        elif resource == "predictions":
            experiments = self._prediction_experiment_map([item_id]).get(item_id, [])
            item["experiments"] = experiments
            item["experiment_ids"] = [exp["id"] for exp in experiments]
            item["preregistered"] = bool(experiments)
        elif resource == "experiments":
            prediction = None
            if item.get("prediction_id"):
                row = self.one("SELECT * FROM predictions WHERE id=?",
                               (item["prediction_id"],))
                if row is not None:
                    prediction = serialize_row("predictions", row)
            item["prediction"] = prediction
            item["preregistered"] = prediction is not None
        return item

    # ---------------------------------------------------------------- stats
    def counts(self) -> dict[str, Any]:
        tables = self.table_names()
        out: dict[str, Any] = {}
        for table in ("sessions", "steps", "observations", "questions", "theories",
                      "predictions", "revisions", "actions", "surprises", "experiments",
                      "experiment_runs", "episodes", "artifacts", "notes",
                      "retrieval_log", "observation_sources", "question_events"):
            if table not in tables:
                out[table] = None
                continue
            out[table] = int(self.scalar(f"SELECT COUNT(*) FROM {table}") or 0)
        out["unresolved_predictions"] = (
            int(self.scalar("SELECT COUNT(*) FROM predictions WHERE resolved=0") or 0)
            if "predictions" in tables else None)
        return out

    def sessions_by_provenance(self) -> dict[str, int]:
        rows = self.all(f"SELECT ({_SESSION_PROVENANCE}) AS provenance, COUNT(*) AS n "
                        f"FROM sessions GROUP BY provenance")
        return {str(row["provenance"]): int(row["n"]) for row in rows}

    def sessions_by_status(self) -> dict[str, int]:
        rows = self.all("SELECT status, COUNT(*) AS n FROM sessions GROUP BY status")
        return {str(row["status"]): int(row["n"]) for row in rows}

    def stats(self, *, include_mock: bool = False,
              include_synthetic: bool = False, raw: bool = False) -> dict[str, Any]:
        """Research-facing counts with the same semantics as ``db.Store.stats``.

        Mock sessions and synthetic-world observations are excluded by default;
        pass the include flags (or ``raw=True``) for archival totals.
        """
        if raw:
            include_mock = True
            include_synthetic = True
        tables = self.table_names()
        out: dict[str, Any] = {}
        session_clause = _research_session_sql(
            "id", include_mock=include_mock,
            include_synthetic=include_synthetic)
        session_where = "" if session_clause == "1=1" else f" WHERE {session_clause}"
        out["sessions"] = (int(self.scalar(
            f"SELECT COUNT(*) FROM sessions{session_where}") or 0)
            if "sessions" in tables else None)
        counted = ("steps", "observations", "questions", "theories", "predictions",
                   "revisions", "actions", "surprises", "experiments",
                   "experiment_runs", "episodes", "artifacts", "notes")
        session_scope = _research_session_sql(
            include_mock=include_mock, include_synthetic=include_synthetic)
        for table in counted:
            if table not in tables:
                out[table] = None
                continue
            params: list[Any] = []
            if table == "experiment_runs":
                condition = ("1=1" if session_scope == "1=1" else
                             "experiment_id IN (SELECT id FROM experiments "
                             "WHERE " + session_scope + ")")
            else:
                condition = session_scope
            if table == "observations" and not include_synthetic:
                marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
                condition += f" AND world NOT IN ({marks})"
                params.extend(SYNTHETIC_WORLDS)
            out[table] = int(self.scalar(
                f"SELECT COUNT(*) FROM {table} WHERE {condition}",
                tuple(params)) or 0)
        if "predictions" in tables:
            out["unresolved_predictions"] = int(self.scalar(
                "SELECT COUNT(*) FROM predictions WHERE resolved=0 AND " +
                session_scope) or 0)
        else:
            out["unresolved_predictions"] = None
        if "observation_sources" in tables and "observations" in tables:
            condition = _research_session_sql(
                "o.session_id", include_mock=include_mock,
                include_synthetic=include_synthetic)
            params = []
            if not include_synthetic:
                marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
                condition += f" AND o.world NOT IN ({marks})"
                params.extend(SYNTHETIC_WORLDS)
            out["observation_sources"] = int(self.scalar(
                "SELECT COUNT(*) FROM observation_sources s JOIN observations o "
                f"ON o.id=s.observation_id WHERE {condition}", tuple(params)) or 0)
        elif "observation_sources" in tables:
            out["observation_sources"] = int(self.scalar(
                "SELECT COUNT(*) FROM observation_sources") or 0)
        if "question_events" in tables and "questions" in tables:
            out["question_events"] = int(self.scalar(
                "SELECT COUNT(*) FROM question_events e JOIN questions q "
                "ON q.id=e.question_id WHERE " +
                _research_session_sql("q.session_id",
                                      include_mock=include_mock,
                                      include_synthetic=include_synthetic)) or 0)
        elif "question_events" in tables:
            out["question_events"] = int(self.scalar(
                "SELECT COUNT(*) FROM question_events") or 0)
        if "observations" in tables:
            out["worlds"] = {str(row["world"]): int(row["n"]) for row in self.all(
                "SELECT world, COUNT(*) AS n FROM observations "
                "GROUP BY world ORDER BY n DESC, world")}
            out["excluded"] = {
                "mock_sessions": int(self.scalar(
                    "SELECT COUNT(*) FROM sessions WHERE "
                    + _MOCK_SESSION_SQL) or 0),
                "mock_observations": int(self.scalar(
                    "SELECT COUNT(*) FROM observations WHERE session_id IN "
                    "(SELECT id FROM sessions WHERE " + _MOCK_SESSION_SQL + ")")
                    or 0),
                "synthetic_sessions": int(self.scalar(
                    "SELECT COUNT(*) FROM sessions WHERE "
                    + _SYNTHETIC_SESSION_SQL) or 0),
                "synthetic_observations": int(self.scalar(
                    "SELECT COUNT(*) FROM observations WHERE world IN (" +
                    ",".join("?" for _ in SYNTHETIC_WORLDS) + ")",
                    SYNTHETIC_WORLDS) or 0),
            }
        out["filters"] = {"include_mock": include_mock,
                          "include_synthetic": include_synthetic, "raw": raw}
        return out

    def source_breakdown(self, *, limit: int = 25, include_mock: bool = False,
                         include_synthetic: bool = False) -> dict[str, Any]:
        """Aggregate observation sources by domain and provenance metadata.

        Mirrors ``db.Store.source_breakdown`` for the read-only API.  Domains
        come from ``source``/``requested_url``/``final_url``; engines, cache hits
        and PDFs come from the recorded ``provenance_json``.
        """
        clauses: list[str] = []
        params: list[Any] = []
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        if scope != "1=1":
            clauses.append(scope)
        if not include_synthetic:
            marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
            clauses.append(f"(world IS NULL OR world NOT IN ({marks}))")
            params.extend(SYNTHETIC_WORLDS)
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

        def top(counts: dict[str, int], key: str) -> list[dict[str, Any]]:
            ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            return [{key: name, "count": n}
                    for name, n in ordered[:max(1, int(limit))]]

        return {
            "domains": top(domains, "domain"),
            "sources": top(sources, "source"),
            "engines": top(engines, "engine"),
            "cache_hits": cache_hits,
            "pdf_documents": pdf_documents,
            "observation_count": len(rows),
            "filters": {"include_mock": include_mock,
                        "include_synthetic": include_synthetic},
        }

    # ------------------------------------------------------------ aggregates
    def latest_session(self, *, include_mock: bool = False,
                       include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql("id", include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one(f"SELECT *, ({_SESSION_PROVENANCE}) AS provenance FROM sessions "
                       f"WHERE {clause} ORDER BY started_at DESC, id DESC LIMIT 1")
        return serialize_row("sessions", row) if row else None

    def latest_episode(self, *, include_mock: bool = False,
                       include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM episodes WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("episodes", row) if row else None

    def latest_artifact(self, *, include_mock: bool = False,
                        include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM artifacts WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("artifacts", row) if row else None

    def latest_surprise(self, *, include_mock: bool = False,
                        include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM surprises WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("surprises", row) if row else None

    def latest_step(self, *, include_mock: bool = False,
                    include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM steps WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("steps", row) if row else None

    def open_questions(self, limit: int = 20, *, include_mock: bool = False,
                       include_synthetic: bool = False
                       ) -> list[dict[str, Any]]:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        rows = self.all("SELECT * FROM questions WHERE status IN ('open','parked') "
                        "AND " + clause +
                        " ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
        return [serialize_row("questions", row) for row in rows]

    def unresolved_predictions(self, limit: int = 20, *,
                               include_mock: bool = False,
                               include_synthetic: bool = False
                               ) -> list[dict[str, Any]]:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        rows = self.all("SELECT * FROM predictions WHERE resolved=0 AND " + clause +
                        " ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
        return [serialize_row("predictions", row) for row in rows]

    def active_question(self, *, include_mock: bool = False,
                        include_synthetic: bool = False
                        ) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM questions WHERE status='open' AND kind='formal' "
                       f"AND {clause} ORDER BY created_at DESC, id DESC LIMIT 1")
        if row is None:
            row = self.one("SELECT * FROM questions WHERE status='open' "
                           f"AND {clause} ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("questions", row) if row else None

    def latest_theory(self, *, include_mock: bool = False,
                      include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM theories WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("theories", row) if row else None

    def latest_experiment(self, *, include_mock: bool = False,
                          include_synthetic: bool = False) -> dict[str, Any] | None:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM experiments WHERE " + clause +
                       " ORDER BY created_at DESC, id DESC LIMIT 1")
        return serialize_row("experiments", row) if row else None

    def recent_activity(self, limit: int = 15, *, include_mock: bool = False,
                        include_synthetic: bool = False
                        ) -> list[dict[str, Any]]:
        clause = _research_session_sql(include_mock=include_mock,
                                       include_synthetic=include_synthetic)
        rows = self.all("SELECT id,session_id,n,phase,kind,status,created_at FROM steps "
                        "WHERE " + clause +
                        " ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
        items = [serialize_row("steps", row) for row in rows]
        for item in items:
            item["detail_url"] = f"/v1/steps/{item.get('id')}"
        return items

    def status_derived(self, *, include_mock: bool = False,
                       include_synthetic: bool = False) -> dict[str, Any]:
        """A small read-only fallback when no status export is readable."""
        session = self.latest_session(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        step = self.latest_step(include_mock=include_mock,
                                include_synthetic=include_synthetic)
        last_action = ({key: step.get(key) for key in
                        ("id", "session_id", "n", "phase", "kind", "status",
                         "created_at")} if step else None)
        research = self.stats(include_mock=include_mock,
                              include_synthetic=include_synthetic)
        return {
            "state": session["status"] if session else "unknown",
            "session": session,
            "last_action": last_action,
            "open_questions": self.open_questions(
                8, include_mock=include_mock,
                include_synthetic=include_synthetic),
            "unresolved_predictions": self.unresolved_predictions(
                8, include_mock=include_mock,
                include_synthetic=include_synthetic),
            "last_episode": self.latest_episode(
                include_mock=include_mock,
                include_synthetic=include_synthetic),
            "last_surprise": self.latest_surprise(
                include_mock=include_mock,
                include_synthetic=include_synthetic),
            "last_artifact": self.latest_artifact(
                include_mock=include_mock,
                include_synthetic=include_synthetic),
            "evidence_balance": self.evidence_balance(
                include_mock=include_mock,
                include_synthetic=include_synthetic),
            "counts": research,
            "raw_counts": self.counts(),
        }

    def evidence_balance(self, *, include_mock: bool = False,
                         include_synthetic: bool = False) -> dict[str, int]:
        clauses = [_research_session_sql(include_mock=include_mock,
                                         include_synthetic=include_synthetic)]
        params: list[Any] = []
        if not include_synthetic:
            marks = ",".join("?" for _ in SYNTHETIC_WORLDS)
            clauses.append(f"(world IS NULL OR world NOT IN ({marks}))")
            params.extend(SYNTHETIC_WORLDS)
        rows = self.all(
            "SELECT trust, COUNT(*) AS n FROM observations WHERE " +
            " AND ".join(clauses) + " GROUP BY trust", tuple(params))
        return {str(row["trust"]): int(row["n"]) for row in rows}

    # ------------------------------------------------------------- threads
    def thread(self, question_id: str, *, include_mock: bool = False,
               include_synthetic: bool = False) -> dict[str, Any] | None:
        """One question thread.

        The root question is returned by id (archival), while the linked
        collections below it use the research-scope predicate by default.
        Explicitly cited origin observations stay archival because they are
        the evidence named by the question itself.
        """
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        row = self.one("SELECT * FROM questions WHERE id=?", (question_id,))
        if row is None:
            return None
        question = serialize_row("questions", row)
        events = self.question_events(question_id)
        conclusions = [event for event in events
                       if event.get("event") == "conclude"]
        question["status_history"] = events
        question["lifecycle_events"] = events
        question["conclusions"] = conclusions
        question["latest_conclusion"] = (conclusions[-1] if conclusions else None)

        ancestors: list[dict[str, Any]] = []
        seen = {question_id}
        parent_id = row.get("parent_id")
        while parent_id and parent_id not in seen and len(ancestors) < 50:
            seen.add(parent_id)
            parent = self.one("SELECT * FROM questions WHERE id=?", (parent_id,))
            if parent is None:
                break
            ancestors.append(serialize_row("questions", parent))
            parent_id = parent.get("parent_id")

        def rows(table: str, query: str, values: tuple) -> list[dict[str, Any]]:
            return [serialize_row(table, item)
                    for item in self.all(query, values)]

        scope_sql = "" if scope == "1=1" else " AND " + scope
        children = rows("questions",
                        "SELECT * FROM questions WHERE parent_id=?" + scope_sql +
                        " ORDER BY created_at, id LIMIT 200", (question_id,))
        theories = rows("theories",
                        "SELECT * FROM theories WHERE question_id=?" + scope_sql +
                        " ORDER BY created_at, id LIMIT 200", (question_id,))
        theory_ids = [t["id"] for t in theories if t.get("id")]
        prediction_where = "question_id=?"
        prediction_values: list[Any] = [question_id]
        if theory_ids:
            marks = ",".join("?" for _ in theory_ids)
            prediction_where += f" OR theory_id IN ({marks})"
            prediction_values.extend(theory_ids)
        predictions = rows(
            "predictions",
            f"SELECT * FROM predictions WHERE ({prediction_where})" + scope_sql +
            f" ORDER BY created_at, id LIMIT 200", tuple(prediction_values))
        prediction_ids = [p["id"] for p in predictions if p.get("id")]

        experiment_where = "question_id=?"
        experiment_values: list[Any] = [question_id]
        if theory_ids:
            marks = ",".join("?" for _ in theory_ids)
            experiment_where += f" OR theory_id IN ({marks})"
            experiment_values.extend(theory_ids)
        if prediction_ids:
            marks = ",".join("?" for _ in prediction_ids)
            experiment_where += f" OR prediction_id IN ({marks})"
            experiment_values.extend(prediction_ids)
        experiments = rows(
            "experiments",
            f"SELECT * FROM experiments WHERE ({experiment_where})" + scope_sql +
            f" ORDER BY created_at, id LIMIT 200", tuple(experiment_values))

        revisions: list[dict[str, Any]] = []
        if theory_ids:
            marks = ",".join("?" for _ in theory_ids)
            revisions = rows("revisions",
                             f"SELECT * FROM revisions WHERE theory_id IN ({marks})"
                             + scope_sql +
                             f" ORDER BY created_at, id LIMIT 200", tuple(theory_ids))

        origin_ids = _origin_ids(question)
        origin_observations: list[dict[str, Any]] = []
        missing: list[str] = []
        for oid in origin_ids:
            obs = self.one("SELECT * FROM observations WHERE id=?", (oid,))
            if obs is None:
                missing.append(oid)
            else:
                serialized = serialize_row("observations", obs)
                serialized["sources"] = self.observation_sources(str(oid))
                origin_observations.append(serialized)

        return {
            "object": "thread",
            "question": question,
            "events": events,
            "conclusions": conclusions,
            "latest_conclusion": question["latest_conclusion"],
            "ancestors": ancestors,
            "children": children,
            "theories": theories,
            "predictions": predictions,
            "experiments": experiments,
            "revisions": revisions,
            "origin_observations": origin_observations,
            "missing_origin_observation_ids": missing,
            "counts": {
                "ancestors": len(ancestors),
                "children": len(children),
                "theories": len(theories),
                "predictions": len(predictions),
                "experiments": len(experiments),
                "revisions": len(revisions),
                "origin_observations": len(origin_observations),
                "events": len(events),
                "conclusions": len(conclusions),
            },
        }

    def threads(self, params: dict[str, str], *, default_page_size: int = 50,
                max_page_size: int = 500) -> tuple[list[dict[str, Any]], int, Page]:
        allowed = {"limit", "offset", "order", "pretty", "since", "until",
                   "session_id", "kind", "status", "q", "include_mock",
                   "include_synthetic", "raw"}
        unknown = set(params) - allowed
        if unknown:
            raise BadFilter("unknown query parameter(s): " + ", ".join(sorted(unknown)))
        page = _page(params, default_page_size, max_page_size)
        clauses = ["(q.parent_id IS NULL OR q.parent_id = '' OR NOT EXISTS "
                   "(SELECT 1 FROM questions p WHERE p.id = q.parent_id))"]
        raw = (bool(_bool(params["raw"], "raw")) if "raw" in params else False)
        include_mock = raw or (
            bool(_bool(params["include_mock"], "include_mock"))
            if "include_mock" in params else False)
        include_synthetic = raw or (
            bool(_bool(params["include_synthetic"], "include_synthetic"))
            if "include_synthetic" in params else False)
        scope = _research_session_sql("q.session_id",
                                      include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        if scope != "1=1":
            clauses.append(scope)
        values: list[Any] = []
        for name in ("session_id", "kind", "status"):
            if name in params:
                clauses.append(f"q.{name} = ?")
                values.append(params[name])
        if "since" in params:
            clauses.append("q.created_at >= ?")
            try:
                values.append(normalize_ts(params["since"]))
            except ValueError as exc:
                raise BadFilter(str(exc)) from exc
        if "until" in params:
            clauses.append("q.created_at <= ?")
            try:
                values.append(normalize_ts(params["until"]))
            except ValueError as exc:
                raise BadFilter(str(exc)) from exc
        if "q" in params:
            match = _fts_query(params["q"])
            if not match:
                raise BadFilter("q has no searchable terms (2+ alphanumeric characters)")
            clauses.append("q.id IN (SELECT q_id FROM questions_fts "
                           "WHERE questions_fts MATCH ?)")
            values.append(match)
        where = " WHERE " + " AND ".join(clauses)
        direction = page.order.upper()

        def scope_for(column: str) -> str:
            clause = _research_session_sql(column, include_mock=include_mock,
                                           include_synthetic=include_synthetic)
            return "" if clause == "1=1" else " AND " + clause

        rows = self.all(
            f"SELECT q.*, "
            f"(SELECT COUNT(*) FROM questions c WHERE c.parent_id=q.id"
            f"{scope_for('c.session_id')}) AS child_count, "
            f"(SELECT COUNT(*) FROM theories t WHERE t.question_id=q.id"
            f"{scope_for('t.session_id')}) AS theory_count, "
            f"(SELECT COUNT(*) FROM predictions p WHERE (p.question_id=q.id "
            f" OR p.theory_id IN (SELECT t2.id FROM theories t2 "
            f" WHERE t2.question_id=q.id))"
            f"{scope_for('p.session_id')}) AS prediction_count, "
            f"(SELECT COUNT(*) FROM experiments e WHERE (e.question_id=q.id "
            f" OR e.theory_id IN (SELECT t3.id FROM theories t3 "
            f" WHERE t3.question_id=q.id) "
            f" OR e.prediction_id IN (SELECT p2.id FROM predictions p2 "
            f" WHERE p2.question_id=q.id OR p2.theory_id IN "
            f" (SELECT t4.id FROM theories t4 WHERE t4.question_id=q.id)))"
            f"{scope_for('e.session_id')}) AS experiment_count "
            f"FROM questions q{where} ORDER BY q.created_at {direction}, q.id {direction} "
            f"LIMIT ? OFFSET ?", [*values, page.limit, page.offset])
        total = int(self.scalar(
            f"SELECT COUNT(*) FROM questions q{where}", values) or 0)
        items: list[dict[str, Any]] = []
        for row in rows:
            question = serialize_row("questions", row)
            for key in ("child_count", "theory_count", "prediction_count",
                        "experiment_count"):
                question.pop(key, None)
            counts = {
                "children": int(row.get("child_count") or 0),
                "theories": int(row.get("theory_count") or 0),
                "predictions": int(row.get("prediction_count") or 0),
                "experiments": int(row.get("experiment_count") or 0),
            }
            items.append({
                "object": "thread",
                "question": question,
                "parent_id": question.get("parent_id"),
                "origin_observation_ids": _origin_ids(question),
                "counts": counts,
            })
        return items, total, page

    # --------------------------------------------------------------- graph
    def graph(self, *, session_id: str | None = None, include_observations: bool = True,
              limit: int = 5000, include_mock: bool = False,
              include_synthetic: bool = False) -> dict[str, Any]:
        limit = max(1, min(int(limit), 20000))
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, str]] = []
        edge_keys: set[tuple[str, str, str]] = set()
        truncated = False

        def fetch(table: str, spec: ResourceSpec, *, where: str = "",
                  values: tuple = ()) -> list[dict[str, Any]]:
            rows = self.all(f"SELECT *{_prov_select(table)} FROM {table}{where}", values)
            return [serialize_row(table, row) for row in rows]

        def add_node(resource: str, item: dict[str, Any], label: Any) -> bool:
            nonlocal truncated
            oid = item.get("id")
            if not oid:
                return False
            key = str(oid)
            if key in nodes:
                return True
            if len(nodes) >= limit:
                truncated = True
                return False
            href_resource = {"experiment_runs": "experiment-runs",
                             "retrieval_log": "retrieval-log"}.get(resource, resource)
            nodes[key] = {
                "id": key,
                "type": SINGULAR.get(resource, resource),
                "label": truncate_label(label),
                "session_id": (item.get("session_id")
                               or (item.get("id") if resource == "sessions" else None)),
                "created_at": item.get("created_at") or item.get("started_at"),
                "status": item.get("status"),
                "provenance": item.get("provenance"),
                "href": f"/v1/{href_resource}/{quote(str(oid), safe='')}",
            }
            return True

        def add_edge(source: Any, target: Any, kind: str) -> None:
            if not source or not target:
                return
            s, t = str(source), str(target)
            if s not in nodes or t not in nodes:
                return
            key = (s, t, kind)
            if key in edge_keys:
                return
            edge_keys.add(key)
            edges.append({"source": s, "target": t, "type": kind})

        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        if session_id:
            # An explicit session_id is a deliberate (archival) selection, so
            # it bypasses the session-scope predicate but still honors the
            # synthetic-world observation default.
            where, values = (" WHERE session_id = ?", (session_id,))
            sessions = fetch("sessions", SPECS["sessions"],
                             where=" WHERE id = ?", values=(session_id,))
            observation_where, observation_values = where, values
        else:
            if scope == "1=1":
                where, values = "", ()
                sessions = fetch("sessions", SPECS["sessions"])
            else:
                where, values = " WHERE " + scope, ()
                session_scope = _research_session_sql(
                    "id", include_mock=include_mock,
                    include_synthetic=include_synthetic)
                sessions = fetch("sessions", SPECS["sessions"],
                                 where=" WHERE " + session_scope)
            observation_where, observation_values = where, values
        if include_observations and not include_synthetic:
            world_clause = _synthetic_world_sql()
            if observation_where:
                observation_where += " AND " + world_clause
            else:
                observation_where = " WHERE " + world_clause
            observation_values = (*observation_values, *SYNTHETIC_WORLDS)
        questions = fetch("questions", SPECS["questions"], where=where, values=values)
        theories = fetch("theories", SPECS["theories"], where=where, values=values)
        predictions = fetch("predictions", SPECS["predictions"], where=where, values=values)
        revisions = fetch("revisions", SPECS["revisions"], where=where, values=values)
        experiments = fetch("experiments", SPECS["experiments"], where=where, values=values)
        # experiment_runs has no session_id column; it belongs to an
        # experiment, which does.  Filtering by the experiments already in
        # scope therefore applies the same research predicate.
        experiment_ids = {item.get("id") for item in experiments}
        runs = [item for item in
                fetch("experiment_runs", SPECS["experiment_runs"])
                if item.get("experiment_id") in experiment_ids]
        surprises = fetch("surprises", SPECS["surprises"], where=where, values=values)
        episodes = fetch("episodes", SPECS["episodes"], where=where, values=values)
        artifacts = fetch("artifacts", SPECS["artifacts"], where=where, values=values)
        notes = fetch("notes", SPECS["notes"], where=where, values=values)
        actions = fetch("actions", SPECS["actions"], where=where, values=values)
        observations: list[dict[str, Any]] = []
        if include_observations:
            observations = fetch("observations", SPECS["observations"],
                                 where=observation_where,
                                 values=observation_values)

        for item in sessions:
            add_node("sessions", item, f"session {item.get('mode') or ''} {item.get('status') or ''}")
        for item in questions:
            add_node("questions", item, item.get("text"))
        for item in theories:
            add_node("theories", item, item.get("statement"))
        for item in predictions:
            add_node("predictions", item, f"{item.get('error_kind') or 'pending'} "
                                          f"{item.get('expected')}")
        for item in revisions:
            add_node("revisions", item, item.get("reason"))
        for item in experiments:
            add_node("experiments", item, item.get("title"))
        for item in runs:
            add_node("experiment_runs", item, f"run {item.get('status')} "
                                              f"exit={item.get('exit_code')}")
        for item in surprises:
            add_node("surprises", item, f"{item.get('classification')} "
                                        f"error={item.get('error_value')}")
        for item in episodes:
            add_node("episodes", item, item.get("title"))
        for item in artifacts:
            add_node("artifacts", item, item.get("name"))
        for item in notes:
            add_node("notes", item, item.get("text"))
        for item in actions:
            add_node("actions", item, item.get("rationale"))
        for item in observations:
            add_node("observations", item,
                     f"{item.get('world')}.{item.get('action')}: {item.get('content')}")

        for item in sessions:
            sid = item.get("id")
            for collection in (questions, theories, predictions, revisions, experiments,
                               runs, surprises, episodes, artifacts, notes, actions,
                               observations):
                for child in collection:
                    if child.get("session_id") == sid:
                        add_edge(sid, child.get("id"), "session_contains")
        for item in questions:
            if item.get("parent_id"):
                add_edge(item.get("parent_id"), item.get("id"), "question_parent")
            for oid in _origin_ids(item):
                add_edge(item.get("id"), oid, "question_cites_observation")
        for item in theories:
            add_edge(item.get("question_id"), item.get("id"), "question_has_theory")
            if item.get("supersedes"):
                add_edge(item.get("supersedes"), item.get("id"), "theory_supersedes")
        for item in predictions:
            add_edge(item.get("theory_id"), item.get("id"), "theory_has_prediction")
            add_edge(item.get("question_id"), item.get("id"), "question_has_prediction")
        for item in revisions:
            add_edge(item.get("theory_id"), item.get("id"), "theory_has_revision")
            for pid in _id_list(item.get("prediction_error_ids")):
                add_edge(item.get("id"), pid, "revision_cites_prediction")
        for item in experiments:
            add_edge(item.get("question_id"), item.get("id"), "question_has_experiment")
            add_edge(item.get("theory_id"), item.get("id"), "theory_has_experiment")
            add_edge(item.get("prediction_id"), item.get("id"), "prediction_has_experiment")
        for item in runs:
            add_edge(item.get("experiment_id"), item.get("id"), "experiment_has_run")
        for item in surprises:
            add_edge(item.get("prediction_id"), item.get("id"), "prediction_has_surprise")
        for item in notes:
            for oid in _id_list(item.get("observation_ids")):
                add_edge(item.get("id"), oid, "note_cites_observation")
        for item in actions:
            add_edge(item.get("question_id"), item.get("id"), "question_has_action")
        for item in artifacts:
            manifest = item.get("manifest")
            if isinstance(manifest, dict) and manifest.get("experiment_id"):
                add_edge(manifest.get("experiment_id"), item.get("id"),
                         "experiment_has_artifact")
        for item in episodes:
            for aid in item.get("artifacts") or []:
                if isinstance(aid, str):
                    add_edge(item.get("id"), aid, "episode_references_artifact")
        for item in experiments:
            result = item.get("result")
            if isinstance(result, dict):
                for artifact in result.get("artifacts") or []:
                    if isinstance(artifact, dict) and artifact.get("artifact_id"):
                        add_edge(item.get("id"), artifact.get("artifact_id"),
                                 "experiment_has_artifact")

        by_type: dict[str, int] = {}
        for node in nodes.values():
            by_type[node["type"]] = by_type.get(node["type"], 0) + 1
        return {
            "object": "graph",
            "session_id": session_id,
            "include_observations": include_observations,
            "truncated": truncated,
            "counts": {"nodes": len(nodes), "edges": len(edges),
                       "by_type": dict(sorted(by_type.items()))},
            "nodes": list(nodes.values()),
            "edges": edges,
        }

    # --------------------------------------------------------- memory search
    FTS_TABLES = {
        "observations": ("observations_fts", "obs_id", "observations"),
        "questions": ("questions_fts", "q_id", "questions"),
        "theories": ("theories_fts", "t_id", "theories"),
        "episodes": ("episodes_fts", "e_id", "episodes"),
        "notes": ("notes_fts", "n_id", "notes"),
    }

    def search(self, query: str, kinds: list[str] | None = None,
               limit: int = 20, *, include_mock: bool = False,
               include_synthetic: bool = False) -> dict[str, Any]:
        selected = kinds or list(self.FTS_TABLES)
        unknown = [kind for kind in selected if kind not in self.FTS_TABLES]
        if unknown:
            raise BadFilter("unknown memory kind(s): " + ", ".join(unknown))
        match = _fts_query(query)
        if not match:
            return {"query": query, "terms": [], "items": []}
        per = max(2, min(limit, 100))
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        items: list[dict[str, Any]] = []
        for kind in selected:
            fts, id_column, base = self.FTS_TABLES[kind]
            clauses = [f"{fts} MATCH ?"]
            values: list[Any] = [match]
            if scope != "1=1":
                clauses.append(f"{id_column} IN (SELECT id FROM {base} "
                               f"WHERE {scope})")
            if kind == "observations" and not include_synthetic:
                clauses.append(f"{id_column} IN (SELECT id FROM observations "
                               f"WHERE {_synthetic_world_sql()})")
                values.extend(SYNTHETIC_WORLDS)
            values.append(per)
            try:
                rows = self.all(
                    f"SELECT {id_column} AS item_id, bm25({fts}) AS score, "
                    f"snippet({fts}, -1, '[', ']', '…', 16) AS snippet "
                    f"FROM {fts} WHERE " + " AND ".join(clauses) +
                    " ORDER BY score LIMIT ?", tuple(values))
            except DatabaseUnavailable:
                continue
            for row in rows:
                found = self.one(f"SELECT *{_prov_select(base)} FROM {base} "
                                 f"WHERE id=?", (row["item_id"],))
                if not found:
                    continue
                item = serialize_row(kind, found)
                item["memory_kind"] = kind
                item["score"] = row["score"]
                item["snippet"] = row["snippet"]
                items.append(item)
        items.sort(key=lambda item: item.get("score") or 0)
        return {"query": query, "terms": match.split(" OR "), "items": items[:limit]}

    # --------------------------------------------------------------- metrics
    def step_usage(self, session_id: str) -> dict[str, Any]:
        rows = self.all("SELECT detail_json FROM steps WHERE session_id=? AND phase='model'",
                        (session_id,))
        prompt = completion = total = 0
        latency = 0.0
        calls = 0
        for row in rows:
            detail = util.loads(row.get("detail_json"), {}) or {}
            usage = detail.get("usage") if isinstance(detail, dict) else None
            if isinstance(usage, dict):
                prompt += int(usage.get("prompt_tokens") or 0)
                completion += int(usage.get("completion_tokens") or 0)
                total += int(usage.get("total_tokens") or 0)
            if isinstance(detail, dict) and detail.get("latency") is not None:
                try:
                    latency += float(detail["latency"])
                except (TypeError, ValueError):
                    pass
            calls += 1
        return {"model_calls": calls, "prompt_tokens": prompt,
                "completion_tokens": completion, "total_tokens": total,
                "latency_seconds_total": round(latency, 3),
                "latency_seconds_mean": round(latency / calls, 3) if calls else None}

    def tool_counts(self, session_id: str | None = None, *,
                    include_mock: bool = False,
                    include_synthetic: bool = False) -> dict[str, int]:
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        scope_sql = "" if scope == "1=1" else " AND " + scope
        if session_id:
            rows = self.all("SELECT kind, COUNT(*) AS n FROM steps "
                            "WHERE session_id=? AND phase='action'" + scope_sql +
                            " GROUP BY kind", (session_id,))
        else:
            rows = self.all("SELECT kind, COUNT(*) AS n FROM steps "
                            "WHERE phase='action'" + scope_sql + " GROUP BY kind")
        return {str(row["kind"]): int(row["n"]) for row in rows}

    def experiment_metrics(self, *, include_mock: bool = False,
                           include_synthetic: bool = False) -> dict[str, Any]:
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        where = ("" if scope == "1=1" else
                 " WHERE experiment_id IN (SELECT id FROM experiments WHERE "
                 + scope + ")")
        row = self.one("SELECT COUNT(*) AS runs, COALESCE(SUM(wall_time),0) AS wall, "
                       "COALESCE(SUM(CASE WHEN exit_code=0 THEN 1 ELSE 0 END),0) AS ok "
                       "FROM experiment_runs" + where)
        return {"runs": int(row["runs"] or 0), "wall_time_seconds": round(float(row["wall"] or 0), 3),
                "successful_exit_runs": int(row["ok"] or 0)}

    def memory_overview(self, *, include_mock: bool = False,
                        include_synthetic: bool = False) -> dict[str, Any]:
        scope = _research_session_sql(include_mock=include_mock,
                                      include_synthetic=include_synthetic)
        note_count = int(self.scalar(
            f"SELECT COUNT(*) FROM notes WHERE {scope}") or 0)
        retrieval_count = int(self.scalar(
            f"SELECT COUNT(*) FROM retrieval_log WHERE {scope}") or 0)
        notes = [serialize_row("notes", row) for row in
                 self.all("SELECT * FROM notes WHERE " + scope +
                          " ORDER BY created_at DESC, id DESC LIMIT 10")]
        retrieval = [serialize_row("retrieval_log", row) for row in
                     self.all("SELECT * FROM retrieval_log WHERE " + scope +
                              " ORDER BY created_at DESC, id DESC LIMIT 10")]
        return {
            "counts": {"notes": note_count, "retrieval_log": retrieval_count},
            "recent_notes": notes,
            "recent_retrieval": retrieval,
            "search": {"endpoint": "/v1/memory/search",
                       "kinds": list(self.FTS_TABLES),
                       "note": "SQLite FTS5 over harness-recorded text; lower score is better."},
        }


def _prov_select(table: str) -> str:
    if table == "sessions":
        return f", ({_SESSION_PROVENANCE}) AS provenance"
    if table in _SESSION_SCOPED_TABLES:
        return (f", (SELECT {_SESSION_PROVENANCE} FROM sessions "
                f"WHERE sessions.id = {table}.session_id) AS provenance")
    return ""


def probe_database(db_path: Path, *, busy_timeout_ms: int = 5000,
                   immutable: bool = False) -> dict[str, Any]:
    """Open the database read-only and report availability without raising."""
    sizes = ReadStore.file_sizes(db_path)
    info: dict[str, Any] = {
        "available": False,
        "file": db_path.name,
        **sizes,
    }
    if not db_path.exists():
        info["reason"] = "database file not found"
        return info
    try:
        with ReadStore(db_path, busy_timeout_ms=busy_timeout_ms,
                       immutable=immutable) as store:
            tables = store.table_names()
            version = store.schema_version()
            info.update({
                "available": True,
                "schema_version": version,
                "api_known_schema_version": SCHEMA_VERSION,
                "schema_newer_than_api": version > SCHEMA_VERSION,
                "journal_mode": store.journal_mode(),
                "tables_present": [t for t in KEY_TABLES if t in tables],
                "missing_required_tables": [t for t in REQUIRED_TABLES if t not in tables],
                "table_count": len(tables),
            })
    except DatabaseUnavailable as exc:
        info["reason"] = str(exc)
    except sqlite3.Error as exc:
        info["reason"] = f"sqlite error: {type(exc).__name__}"
    return info


def relative_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name
