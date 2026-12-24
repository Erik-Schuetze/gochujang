# Observatory handoff (M6 delegated)

The localhost dashboard and static visual portfolio are delegated to a separate
Claude Code session. This document is the contract. The Gochujang harness session
retains ownership of the canonical database, status exports, research records,
and operational controls.

## Implemented read-only API (preferred integration)

The harness now ships a separate, versioned HTTP JSON API:

```sh
./bin/gochujang-api --check
./bin/gochujang-api                 # loopback: http://127.0.0.1:8091/v1
```

- Contract and examples: `docs/API.md`; OpenAPI: `docs/openapi.json` and
  `/v1/openapi.json`.
- Schema v2 provenance is exposed through the read API: observations carry
  `requested_url`, `final_url`, `retrieved_at`, `http_status`, `content_type`,
  `raw_sha256`, parsed `provenance`, and structured `sources`; questions carry
  `latest_conclusion` and lifecycle events (also in `/v1/questions/{id}/thread`);
  predictions carry resolution provenance and experiment/preregistration
  linkage; artifacts carry `content_type`/`step_id`/`source`; sessions carry
  sanitized provenance. `GET /v1/sources` aggregates domains, sources, engines,
  cache hits and PDF counts.
- Read-only: `state/gochujang.db` is opened `mode=ro` / `query_only=ON`; the API
  never writes, migrates, starts/stops Gochu, or calls the model.
- Independent lifecycle: it stays available while Gochu is idle or stopped.
- Default loopback with no token. LAN binding requires a bearer token from
  `GOCHUJANG_API_TOKEN` or `state/api.token`, supports source CIDR restrictions, and
  disables CORS by default.
- Artifacts are id-addressed; bytes resolve by recorded SHA-256 from the
  protected content-addressed store (`state/artifact-store/blobs/` in live
  mode, the pinned generation in replica mode). The recorded working path is
  metadata and is never used for filesystem access. Only artifacts that pass
  the deterministic publication policy and a hash-bound curator decision appear
  in a published generation; symlinks and escapes are rejected.
- Unavailable capabilities are explicit: no stored thread/graph tables (views
  are derived), no self-model, no skill execution, no control endpoints, no
  model polling, no web dashboard.

The file-level ownership rules below remain valid. An Observatory that prefers
direct reads may still use them, but it should not expect absolute host paths or
credentials in API responses. Use the API for new integration work; record any
missing field here or in an issue rather than inventing a write path.

The "bind loopback only" rule below applies to the Observatory's own dashboard
process. The API's explicit LAN bind is configured on the Gochujang host, requires a
token, and is the intended remote path for the k3s Observatory.


## Ownership boundary

**The observatory may:**

- read `state/gochujang.db` through a read-only SQLite connection;
- read `state/status.json`, `state/status.md`, `state/feed.md`, and
  `state/journal.md` (the latter contains bounded assistant text and truncated
  reasoning excerpts from `steps`; it is for human inspection, not a harness
  fact or a research record);
- read `lab/artifacts/`, `lab/theories/`, `lab/experiments/`, `lab/notes/`;
- write only under `lab/portfolio/` and its own dashboard source directory
  (e.g. `observatory/`), plus read-only tests;
- bind an HTTP server to `127.0.0.1` only.

**The observatory must not:**

- write the database, add tables, or open a second writer;
- modify the Go sources, `assets/`, `config/`, `governance/`, `eval/`, `state/`, or the
  harness-owned fields of `lab/`;
- start, stop, or signal `llama-server`;
- create a scheduler, daemon, or anything that changes research behavior;
- present model claims as harness facts;
- publish, upload, or bind to a non-loopback address.

If a page needs a field that does not exist, record the request here and in an
issue; do not invent a write path. The harness owns schema migrations.

## Canonical database

Path: `state/gochujang.db` (SQLite, WAL). It is `chmod 0700` via its directory.
Read-only connection:

```python
import sqlite3
conn = sqlite3.connect("file:/abs/path/state/gochujang.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA query_only=ON")
conn.execute("PRAGMA busy_timeout=15000")
```

Because WAL is enabled, a reader also needs read access to `gochujang.db-wal` and
`gochujang.db-shm`. Do not copy a live DB without using SQLite's backup API or
`VACUUM INTO`; a plain file copy can miss WAL frames.

### Tables the dashboard needs (M1)

| Table | Use |
|---|---|
| `sessions` | timeline, states, mode, summary, started/ended, prompt/config hashes, git commit, sanitized server/overrides |
| `steps` | per-step trail (`phase`, `kind`, `status`, `detail_json`) |
| `observations` | world, action, features, trust, noise, held-out flag, hash, `requested_url`, `final_url`, `retrieved_at`, `http_status`, `content_type`, `raw_sha256`, `provenance_json` |
| `observation_sources` | ranked web sources per observation: url, title, snippet, engine, retrieved_at |
| `questions` | text, kind (exploratory/formal), status, origin_json, latest conclusion via `question_events` |
| `question_events` | question lifecycle transitions and conclusion evidence |
| `theories` | versions, statement, mechanism, confidence, supersedes |
| `predictions` | target/expected, resolved, error_kind/value, Brier, resolution provenance, preregistration context |
| `revisions` | theory update history |
| `experiments` | frozen dir, code hash, mode, criteria, result, conclusion, prediction link |
| `experiment_runs` | stdout paths, exit code, metrics, artifacts |
| `surprises` | prediction violations and classification |
| `episodes` | durable session summaries and next steps |
| `artifacts` | path, hash, size, manifest, content_type, step_id, source |
| `notes` | free-form research notes |
| `retrieval_log` | query/result history |

FTS tables (`observations_fts`, `questions_fts`, `theories_fts`,
`episodes_fts`, `notes_fts`) may be queried read-only.

Useful invariants for the UI:

- A prediction is unresolved while `resolved=0`; error fields are null.
- A theory with `supersedes` is a new version; show the chain, never delete old.
- `experiments.mode=confirmatory` implies a pre-registered prediction;
  exploratory experiments are tinkering and must not be shown as confirmations.
- `observations.trust` is `harness`, `local`, `compute`, or `external`.
  Evidence balance is a diagnostic, not a score.
- `steps.status` is harness-recorded. Do not derive activity counts from model
  text in `detail_json`.
- `observation_sources` is retrieval provenance, not endorsement. A high-ranked
  or frequently fetched domain is not therefore editorially important.
- Last-write question state is derived from `question_events`; render
  `latest_conclusion` as the current conclusion and keep earlier events as
  history. Never delete or overwrite prior conclusions.
- A resolved prediction names what resolved it (`resolved_by_kind`,
  `resolved_by_id`, `resolved_session_id`) and why (`resolution_note`); show
  that provenance instead of presenting resolution as self-evident.
- Mock (`sessions.trigger='mock'`) and synthetic-world observations are
  archival. The API excludes them from ordinary lists and aggregates by
  default; explicit `include_mock`, `include_synthetic` or `raw=true` exposes
  them. Detail reads by id remain available. Do not silently promote archival
  data into the main research narrative.
- Replication freshness (`sync`/`freshness`) and research activity
  (`agent_activity`) are different questions. A fresh snapshot does not mean
  the agent is running; a stale snapshot does not mean it stopped.
- Fetch volume, source counts and retrieval frequency are operational
  measurements. The observatory must not infer editorial importance, quality or
  scientific priority from them.

## Status files

- `state/status.json` is the canonical status export, regenerated atomically
  after steps and at session end. Fields: `generated_at`, `state`,
  `session`, `last_action`, `open_questions`, `unresolved_predictions`,
  `last_surprise`, `last_artifact`, `evidence_balance`, `counts`, `model`,
  `budgets`, `last_tool`.
- `state/status.md` is a human-readable rendering of the same record.
- `state/feed.md` is an append-only, bounded event feed written from real
  harness steps (session start/end, tool name, error marker). It is not a model
  diary.
- Status exports and the operator feed live in harness-owned `state/`, not in
  the model-visible `lab/out` workspace. Legacy `lab/out/status.*` or
  `lab/out/feed.md` files from older sessions may remain on disk, but that
  directory is model-writable and those files are not authoritative.

## Safe operational interfaces

- Read status files; do not poll the model server.
- Pause/resume/stop are user CLI actions (`gochujang pause|resume|stop`). A
  dashboard may expose them only as explicit buttons that invoke those commands,
  never automatically.
- Do not add a token-authenticated control server in M6; the first dashboard is
  read-only. Controls are a later, separately reviewed feature.
- Bind `127.0.0.1:8090` only.
- No external fonts, CDNs, telemetry, or network calls from the dashboard.

## Suggested M6 pages (trail first, no vanity metrics)

1. **Overview** — current state, active question, last action, model health.
2. **Trail** — episodes in time order, with linked questions/theories/experiments.
3. **Threads** — questions grouped by origin; parked and open.
4. **Timeline** — steps and model calls; errors visible.
5. **Surprises** — failed predictions with expected/observed/error.
6. **Artifacts** — files with hashes and reproduction commands.
7. **Memory search** — FTS over observations, questions, theories, notes.
8. **Self-model** — only when harness-owned data exists; until then show
   “not yet measured,” not a fabricated summary.
9. **Static portfolio** — render the above to `lab/portfolio/index.html` after a
   session, without a running server.

## Acceptance for the delegated session

- Works against a fixture copy of the DB; all writes are confined to
  `lab/portfolio/` and the dashboard source tree.
- The canonical DB is opened read-only (`mode=ro`, `query_only=ON`).
- Nothing in `gochujang/`, `config/`, `governance/`, `eval/`, `state/` is modified.
- The UI distinguishes exploratory from confirmatory work, resolved from
  unresolved predictions, and harness records from model narrative.
- A static portfolio can be browsed without the daemon.
