# Gochujang Observatory API

Read-only HTTP JSON interface to the Gochujang research harness.

This document is the integration contract for the Observatory (a separate
repository, deployed on the LAN k3s cluster). The API is implemented alongside
Gochu but is not a dashboard: it serves the canonical research record, status
exports and registered artifacts. A live OpenAPI document is served at
`/v1/openapi.json` and stored in `docs/openapi.json`.

## Scope and boundaries

- **SQLite is the source of truth.** `state/gochujang.db` is opened with
  `mode=ro`, `PRAGMA query_only=ON` and a 15 s busy timeout. Because Gochu uses
  WAL, the API process must also be able to read `gochujang.db-wal` and
  `gochujang.db-shm` (same user). It never copies the live database. The API never
  writes, migrates, adds tables, or opens a second writer.
- **Independent lifecycle.** `bin/gochujang-api` is a separate process from a
  research session. It stays available while Gochu is idle or stopped. It does
  not start, stop, pause, resume, or signal `llama-server`, and it never calls
  the model.
- **No inference to serve a request.** Every response is a database query, a
  status-file read, a directory listing, or process measurement.
- **Canonical records only.** No discoveries, placeholder research, fabricated
  self-model, or invented graph edges. Derived views (threads, graph) are
  labeled as derived; unavailable capabilities are labeled unavailable.
- **The dashboard is out of scope.** The web UI lives in the Observatory
  repository. This repository keeps the research records, status exports, CLI,
  safe operational mechanisms and this API.
- **Read-only.** Only `GET`, `HEAD` and `OPTIONS` are accepted. `POST`, `PUT`,
  `PATCH` and `DELETE` return `405`.

The implemented schema (v2) is:
`sessions, steps, observations, observation_sources, questions, question_events,
theories, predictions, revisions, actions, surprises, experiments,
experiment_runs, episodes, artifacts, notes, retrieval_log` plus FTS5 indexes.
Schema v2 adds HTTP retrieval provenance on observations, ordered
`observation_sources`, an append-only question lifecycle in `question_events`,
prediction resolution provenance and preregistration linkage, artifact
provenance, and session provenance hashes. There are no thread, graph,
skill-execution or self-model tables. Threads and the graph are derived from
recorded foreign keys and cite lists.

## Quick start

Loopback only, no token (default):

```sh
./bin/gochujang-api --check          # validate config + read the database
./bin/gochujang-api                  # http://127.0.0.1:8091/v1
```

Replica mode (read-only replicated generation, e.g. in k3s):

```sh
./bin/gochujang-api --mode replica --replica-root /data --check
./bin/gochujang-api --mode replica --replica-root /data --host 0.0.0.0 --port 8091
```

LAN access with a token:

```sh
./bin/gochujang-api --init-token     # writes state/api.token (0600), prints it once
./bin/gochujang-api --host 0.0.0.0 --port 8091 \
  --allow-network 192.0.2.0/24
```

The API refuses to bind a non-loopback address without a token. The process
must run as the Gochujang user because `state/` is mode `0700` and contains the
database and token.

Client:

```sh
TOKEN=$(cat state/api.token)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8091/v1/health
curl -H "X-API-Key: $TOKEN" http://127.0.0.1:8091/v1/current
```

## Configuration

The `[api]` section of `config/gochujang.toml` (defaults in `src/gochujang/config.py`):

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address. Non-loopback requires a token. |
| `port` | `8091` | Bind port. |
| `token_file` | `state/api.token` | Bearer token file, mode `0600`; never in source control. |
| `allowed_networks` | `[]` | Optional CIDR allowlist. Empty means any source the socket accepts (token still required on LAN). |
| `cors_origins` | `[]` | Exact browser origins. Empty means no cross-origin browser access. Wildcards are refused. |
| `default_page_size` | `50` | Default `limit`. |
| `max_page_size` | `500` | Maximum `limit`. |
| `status_stale_seconds` | `900` | Age at which a status export is flagged stale (not an error). |
| `mode` | `live` | `live` reads the canonical database; `replica` reads `current.json` plus one immutable generation. |
| `replica_root` | `/data` | Replica data root containing `current.json` and `generations/`. |
| `sync_stale_seconds` | `1800` | Age at which replication itself is flagged stale. |
| `log_requests` | `true` | Per-request access log (path only, no query string). |
| `artifact_roots` | `lab/artifacts, lab/experiments, lab/theories, lab/notes` | Deprecated. Registered artifact bytes are served from the protected content-addressed store; these roots no longer gate content. Kept for configuration compatibility. |

Precedence: CLI flags > environment > `config/gochujang.toml` > code defaults.

Environment variables (secrets stay out of the file):

- `GOCHUJANG_API_HOST`, `GOCHUJANG_API_PORT`
- `GOCHUJANG_API_TOKEN` (preferred for systemd/containers)
- `GOCHUJANG_API_TOKEN_FILE`
- `GOCHUJANG_API_ALLOWED_NETWORKS` (comma-separated CIDRs)
- `GOCHUJANG_API_MODE` (`live` or `replica`)
- `GOCHUJANG_REPLICA_ROOT` (default `/data` in replica mode)
- `GOCHUJANG_SYNC_STALE_SECONDS` (default `1800`)
- `GOCHUJANG_API_STATUS_STALE_SECONDS` (default `900`)

Useful flags:

```text
--host, --port, --token-file, --allow-network CIDR (repeatable),
--cors-origin ORIGIN (repeatable), --no-request-log, --log-level,
--mode live|replica, --replica-root PATH, --sync-stale-seconds N,
--init-token [--force], --check, --print-config, --version
```

`--print-config` never prints the token.

## Authentication

- If a token is configured, every `GET`/`HEAD` request requires it, including
  `/v1/health` and the `/` index. Unsupported write methods are rejected with
  `405` before any handler runs.
- Accepted headers: `Authorization: Bearer <token>` or `X-API-Key: <token>`.
- CORS preflight (`OPTIONS`) is answered without a token when the origin is
  allowed; the actual request still requires one.
- Comparison is constant-time (`hmac.compare_digest`).
- Missing/invalid credentials return `401` with `WWW-Authenticate: Bearer`.
- Tokens are at least 16 characters; generated tokens are 32 random bytes.
- If `state/api.token` is group/world-readable, LAN startup is refused. On
  loopback it starts with a warning.
- `--init-token` refuses to overwrite unless `--force` is given. Delete and
  regenerate a leaked token; there is no token-recovery endpoint. Configuration
  and token changes are read at startup; restart the API to apply them.

## Network exposure

- Default: loopback only, unauthenticated. This is the development and
  same-host Observatory path.
- LAN: set `host`/`--host` to a LAN address and configure a token. This is
  mandatory, not advisory.
- Optional source restriction: `api.allowed_networks` or repeated
  `--allow-network`. An IPv4 client on a dual-stack socket is matched through
  its IPv4-mapped form. Non-matching clients get `403` before authentication.
- CORS is disabled by default. If enabled, only exact configured origins are
  echoed; credentials are not allowed. Prefer a server-side Observatory proxy;
  do not embed the API token in browser JavaScript.
- Bind `127.0.0.1` and reverse-proxy from the k3s cluster if you do not need a
  directly reachable LAN socket.
- Restrict the port at the host firewall to the Observatory's node/pod CIDR.
  `allowed_networks` is defense in depth, not a replacement for a firewall.

## Service lifecycle and deployment

The API has no daemon, scheduler, or timers. It starts an HTTP server, serves
until `SIGTERM`/`SIGINT`, then closes the listener. A `SIGTERM` is handled
gracefully; the current request is allowed to finish.

### systemd (host service)

`deploy/gochujang-api.service` is a template. Copy it to
`/etc/systemd/system/`, replace the placeholders, then:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now gochujang-api
sudo systemctl status gochujang-api
journalctl -u gochujang-api -f
```

For LAN access, change `ExecStart` to `--host 0.0.0.0 --port 8091`, provide the
token through `EnvironmentFile=` (mode `0600`) or `state/api.token`, and set
`api.allowed_networks`. The service runs as the Gochujang user; do not run it as a
different user unless that user can read `state/` (mode `0700`).

### k3s Observatory access

The Observatory pod calls the host/LAN address, for example:

```text
http://192.0.2.20:8091/v1
```

- Put the token in a Kubernetes `Secret`, not in a ConfigMap or image.
- Restrict pod egress to the API host/port with a `NetworkPolicy`.
- Restrict the host firewall to the k3s node/pod CIDR.
- Prefer HTTPS termination at an ingress/reverse proxy if traffic leaves a
  trusted LAN. The API itself serves plain HTTP; it does not manage TLS.
- If the API is unavailable, Gochu is unaffected. The Observatory should poll
  with backoff and treat `503` as "database/status unavailable", not as a
  research result.

### Container (replica mode)

`Dockerfile` builds a small stdlib-only image: `python:3.14-slim`, non-root,
read-only root filesystem, `/data` mounted read-only, `/tmp` writable, and
`PYTHONDONTWRITEBYTECODE=1`. The default command is:

```text
--mode replica --replica-root /data --host 0.0.0.0 --port 8091
```

The read token must come from a Kubernetes `Secret` as `GOCHUJANG_API_TOKEN`
(a non-loopback bind requires authentication). CI publishes
`ghcr.io/erik-schuetze/gochujang-api` for `linux/amd64` on `main` with a
`sha-<short>` tag; the cluster pins the reported digest. Current build:
`sha-6aec80d1e3db`, digest
`sha256:5aa2bbbf10c78940acf29dcdede14292f9c1f8f9b3a4357379680c3e452df725`.
Use `/v1/health` for readiness and liveness (with the bearer token).

### Shutdown behavior

`SIGTERM` or `SIGINT` stops accepting connections and exits. No state is
written. Restarting the API is always safe; it reopens the database read-only
on the next request.

## Base URL and versioning

- Base: `http://<host>:<port>/v1`
- `GET /v1` (or `/`) returns an endpoint index.
- Every API JSON response includes `api_version: "v1"` (the OpenAPI document
  itself is the exception). Breaking changes will use a new path version.
  Additive fields may appear in `v1`; clients should ignore unknown fields.
- Release version: `0.1.0`.
- OpenAPI: `GET /v1/openapi.json` (also `docs/openapi.json`). The document uses
  server URL `http://127.0.0.1:8091` with paths beginning `/v1/...`.

## Response conventions

- JSON is UTF-8. `?pretty=1` (or `true`) pretty-prints.
- Every object has `"object"` naming its type; lists have `"object": "list"`
  and a `"resource"` field.
- Database columns ending in `_json` are parsed into their base name:
  `features_json` → `features`, `expected_json` → `expected`, etc.
  `detail_json` → `detail`, `action_json` → `action` (except observations,
  where the action name stays `action` and parameters are `params`).
  Schema-v2 payloads follow the same rule: `provenance_json` → `provenance`,
  `context_json` → `context`, `server_json` → `server`, `overrides_json` →
  `overrides`, `evidence_json` → `evidence`.
- Observations include an ordered `sources` array from `observation_sources`
  (rank, url, title, snippet, engine, retrieved_at, created_at). The original
  `source`, `trust` and `content_hash` fields are unchanged.
- Questions expose append-only lifecycle data: `status_history`,
  `lifecycle_events`, `conclusions` and `latest_conclusion` on the detail and
  thread endpoints.
- Predictions expose `context`, `target_key`, `resolved_by_kind`,
  `resolved_by_id`, `resolved_session_id`, `resolved_at`, `resolution_note`,
  and `experiment_ids`/`preregistered` where an experiment cites the prediction.
- Artifacts expose the recorded `content_type`, `step_id` and `source` columns
  alongside the existing hash, size and path metadata.
- Integer booleans become real booleans: `is_heldout`, `resolved`, `chosen`,
  `used`, `helped`.
- `episodes.tags` (CSV) becomes an array. `observation_ids`,
  `prediction_error_ids` and `result_ids` become arrays.
- Sessions and experiment runs include `duration_seconds` when both endpoints
  exist.
- Timestamps are the harness's stored ISO-8601 UTC strings
  (`YYYY-MM-DDTHH:MM:SS+00:00`). `since`/`until` accept ISO-8601 with or without
  a timezone; they are normalized to UTC.
- `detail` on model-phase steps contains visible assistant text and a truncated
  reasoning excerpt. That is **model output**, not a harness fact. The API adds
  `detail_is_model_text: true`; the Observatory must label it accordingly.
- No API metadata response contains absolute host filesystem paths.
  Status/model metadata is sanitized: absolute paths are reduced to basenames;
  secret-like keys are removed. Artifact `path` values are repository-relative
  and do not grant filesystem access. Artifact file bodies are returned verbatim
  and may contain whatever text the research process wrote.

### Pagination and filtering

All list endpoints accept:

| Parameter | Meaning |
|---|---|
| `limit` | Page size, default 50, maximum 500 (some endpoints lower). |
| `offset` | Offset, default 0. |
| `order` | `asc` or `desc` (default `desc`), applied to the resource timestamp then id. |
| `since`, `until` | Inclusive ISO-8601 bounds on the resource timestamp. |
| `pretty` | Pretty-print JSON. |

Response:

```json
{
  "object": "list",
  "api_version": "v1",
  "resource": "sessions",
  "generated_at": "2026-12-03T16:32:34+00:00",
  "items": [],
  "pagination": {
    "limit": 50, "offset": 0, "total": 2,
    "returned": 2, "has_more": false, "order": "desc"
  }
}
```

Offset pagination can shift while Gochu writes. For polling, prefer
`since=<last seen timestamp>` and deduplicate by stable id. Ids are stable
prefixed values (`S-`, `OBS-`, `Q-`, `T-`, `P-`, `REV-`, `EXP-`, `RUN-`,
`SUP-`, `EP-`, `ART-`, `N-`, `A-`). Steps and retrieval entries use integer ids.

Filters are resource-specific:

| Resource | Filters |
|---|---|
| sessions | `status`, `mode`, `trigger`, `provenance`, `id` |
| activity/steps | `session_id`, `phase` (model/action), `kind`, `status`, `n` |
| observations | `session_id`, `world`, `action`, `trust`, `source`, `requested_url`, `final_url`, `domain`, `provenance`, `include_synthetic`, `include_mock`, `is_heldout`, `heldout`, `q` |
| questions | `session_id`, `kind`, `status`, `parent_id`, `mission_link`, `q` |
| theories | `session_id`, `question_id`, `kind`, `model_kind`, `supersedes`, `q` |
| predictions | `session_id`, `theory_id`, `question_id`, `error_kind`, `resolved`, `is_heldout`, `heldout` |
| revisions | `session_id`, `theory_id` |
| actions | `session_id`, `question_id`, `chosen` |
| surprises | `session_id`, `prediction_id`, `classification` |
| experiments | `session_id`, `question_id`, `theory_id`, `prediction_id`, `mode`, `status` |
| experiment-runs | `experiment_id`, `status`, `exit_code`, `seed`, `intent_key` |
| episodes | `session_id`, `outcome`, `tag`, `q` |
| artifacts | `session_id`, `kind`, `name` |
| notes | `session_id`, `q` |
| retrieval-log | `session_id`, `query`, `used`, `helped` |

`domain` accepts a hostname or any URL-like value and matches the normalized
host of `source`, `requested_url` or `final_url`. It composes with the existing
`source` filter; neither replaces the other. Session-scoped resources also
accept `include_mock` and `include_synthetic` as described below. Aggregates
(`/v1/current`, `/v1/metrics`, `/v1/graph`, `/v1/memory`, `/v1/memory/search`,
`/v1/threads`, `/v1/sources` and a question thread) additionally accept
`raw=true`.

`q` is a lexical FTS5 filter for observations, questions, theories, episodes and
notes. It is not semantic search and does not call an LLM. A `q` with no terms of
two or more alphanumeric characters returns `400`. Unknown query parameters
return `400` rather than being silently ignored.

### Research scope: mock and synthetic data

Ordinary lists and aggregates default to research scope:

- Rows whose session is scripted (`sessions.trigger = 'mock'`, or legacy
  `model_meta.kind = 'mock'`) are omitted from session-scoped resources:
  activity/steps, observations, questions, theories, predictions, revisions,
  actions, surprises, experiments, episodes, artifacts, notes, retrieval-log
  and threads.
- Rows recorded by a synthetic-mode session (`sessions.mode = 'synthetic'`)
  are omitted from those same session-scoped resources and aggregates, even
  when their observations use an ordinary world.
- Observations in `SYNTHETIC_WORLDS` (`synthetic`) are omitted from
  `/v1/observations`, `/v1/sources`, `/v1/current.evidence_balance`,
  `/v1/metrics` counts and derived status.
- `include_mock=true` restores mock and legacy-mock sessions.
  `include_synthetic=true` restores both synthetic dimensions: synthetic-world
  observations and synthetic-mode sessions. `raw=true` on aggregates implies
  both include flags and restores every row. Session-scoped lists accept the
  two include flags; aggregates accept all three.
- Detail endpoints (`/v1/observations/{id}`, `/v1/sessions/{id}`, …) are
  archival: a row is always returned by id when it exists, regardless of the
  default scope. This keeps raw and archival access possible without changing
  the meaning of ordinary research views.
- `/v1/sessions` remains the provenance ledger and lists mock and calibration
  sessions with their derived `provenance`; filter with `?provenance=mock` to
  inspect plumbing deliberately.
- `counts.excluded` and `counts.worlds` report what the default filter hid, so
  the observatory can say "N mock observations not shown" instead of silently
  presenting a smaller record.

The Observatory must not treat fetch volume, source frequency or step counts as
editorial importance. These are activity diagnostics, not a ranking of research
questions.

### Run provenance

Every session includes a derived `provenance` value. The rule uses only
harness-recorded metadata, never research prose:

```text
mock         trigger == "mock" OR model_meta.kind == "mock"
calibration  mode == "synthetic" OR trigger == "calibration"
real         model_meta.kind == "llama" (and neither of the above)
unknown      otherwise
```

`gochujang run --mock` now records `trigger=mock`. Older scripted sessions whose
`model_meta.kind` is `mock` are still classified as `mock`. Sessions run with
`--mode synthetic` are calibration runs even when the backend is the real model.
`gochujang eval synthetic` is a standalone C1/C2 scoring check and creates no
_session_, so it does not appear as a calibration session. Use
`?provenance=real` to exclude mock/calibration plumbing and targets.

Sessions run with `--mode free` are ordinary real-provenance sessions when the
local model backend is used; the harness records `mode="free"` and writes a
harness-generated episode tagged `free-session` rather than a model checkpoint.
They are visible through the same endpoints and filters (for example
`/v1/sessions?mode=free`). No schema or wire change was introduced; free-mode
rows are simply excluded from the workstation's open/wander continuity briefs
and observation export.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1` | Endpoint index |
| GET | `/v1/health` | Uptime, DB availability, schema, status-export freshness, replication freshness, operational flags |
| GET | `/v1/sync` | Replication state for the pinned generation (additive; live mode reports `mode: live`) |
| GET | `/v1/capabilities` | Implemented/unavailable capabilities and limitations |
| GET | `/v1/openapi.json` | OpenAPI document |
| GET | `/v1/status` | Harness status export (or clearly labeled DB fallback) |
| GET | `/v1/current` | Current activity, session, questions, predictions, recent steps, research counts |
| GET | `/v1/sources` | Derived source/domain/engine aggregation with research defaults |
| GET | `/v1/sessions` | Historical sessions |
| GET | `/v1/sessions/{id}` | One session |
| GET | `/v1/activity` | Chronological step metadata |
| GET | `/v1/steps` | Alias for `/v1/activity` |
| GET | `/v1/steps/{id}` | Full recorded step (including model text) |
| GET | `/v1/observations` | Observations |
| GET | `/v1/observations/{id}` | One observation |
| GET | `/v1/questions` | Questions |
| GET | `/v1/questions/{id}` | One question |
| GET | `/v1/questions/{id}/thread` | Derived thread view |
| GET | `/v1/threads` | Root questions with child/theory/prediction/experiment counts |
| GET | `/v1/theories` | Theories/hypotheses |
| GET | `/v1/theories/{id}` | One theory |
| GET | `/v1/predictions` | Predictions and scored errors |
| GET | `/v1/predictions/{id}` | One prediction |
| GET | `/v1/revisions` | Theory revision history |
| GET | `/v1/revisions/{id}` | One revision |
| GET | `/v1/actions` | Recorded actions |
| GET | `/v1/actions/{id}` | One action |
| GET | `/v1/experiments` | Frozen experiments, criteria, result, conclusion |
| GET | `/v1/experiments/{id}` | One experiment |
| GET | `/v1/experiment-runs` | Run records, metrics, artifacts, exit codes |
| GET | `/v1/experiment-runs/{id}` | One run |
| GET | `/v1/surprises` | Prediction violations |
| GET | `/v1/surprises/{id}` | One surprise |
| GET | `/v1/episodes` | Durable checkpoints/session summaries |
| GET | `/v1/episodes/{id}` | One episode |
| GET | `/v1/notes` | Notes (persistent memory) |
| GET | `/v1/notes/{id}` | One note |
| GET | `/v1/retrieval-log` | Memory retrieval history |
| GET | `/v1/retrieval-log/{id}` | One retrieval entry |
| GET | `/v1/artifacts` | Registered artifacts and availability |
| GET | `/v1/artifacts/{id}` | Artifact metadata |
| GET | `/v1/artifacts/{id}/content` | Confined artifact bytes |
| GET | `/v1/graph` | Derived research graph |
| GET | `/v1/memory` | Memory overview, skills and self-model availability |
| GET | `/v1/memory/search` | FTS5 search |
| GET | `/v1/skills` | `lab/skills` listing (no execution) |
| GET | `/v1/self-model` | Always `available: false` in M1 |
| GET | `/v1/metrics` | Runtime, model, resource and usage metrics |

## Health, status and current activity

### `GET /v1/health`

Returns `200` when the canonical database is readable. Returns `503` when the
database is missing, unreadable, or missing required tables; the JSON body is
still complete. A newer schema than the API knows is reported as degraded, not
as fabricated data. No model server is polled.

```json
{
  "object": "health",
  "api_version": "v1",
  "status": "ok",
  "uptime_seconds": 11.471,
  "api": {
    "bind": {"host": "127.0.0.1", "port": 8091, "loopback": true},
    "auth_required": true,
    "read_only": true
  },
  "database": {
    "available": true,
    "file": "gochujang.db",
    "schema_version": 2,
    "api_known_schema_version": 2,
    "journal_mode": "wal",
    "db_bytes": 409600,
    "missing_required_tables": []
  },
  "gochujang": {
    "state": "token_budget",
    "session": {"id": "S-a298f648b0abef77", "status": "token_budget"},
    "pause_requested": false,
    "stop_requested": false,
    "status_export": {
      "available": true, "source": "state/status.json",
      "age_seconds": 246.067, "stale": false
    }
  },
  "checks": [
    {"name": "api", "ok": true},
    {"name": "database", "ok": true},
    {"name": "required_tables", "ok": true},
    {"name": "status_export", "ok": true},
    {"name": "schema_compatible", "ok": true},
    {"name": "authentication", "ok": true}
  ]
}
```

### `GET /v1/status`

Reads `state/status.json` and `lab/out/status.json` and serves the freshest
valid export. Absolute paths and secret-like fields are removed. If neither file is readable, the response has
`available: false` and a `derived` object built from the database, clearly
labeled as a fallback. `stale` means older than `api.status_stale_seconds`; a
stopped Gochu is not an error. The response also separates the two clocks:

- `freshness.kind` is `live_export` or `replica_snapshot`; it carries the
  export `generated_at`/`age_seconds`/`stale`, and in replica mode the
  generation id and `received_at`.
- `agent_activity.determinable` is `true` only in live mode. In replica mode it
  is `false`: the replica can report freshness, but it cannot claim the agent
  is currently running.

`/v1/current` adds the same `freshness` and `agent_activity` blocks so a client
does not have to infer "the publication is fresh" as "the agent is active".

### `GET /v1/current`

A real-data aggregation, not a new record. Counts and evidence use research
scope by default; pass `include_mock=true`, `include_synthetic=true` or
`raw=true` for the archival view.

```json
{
  "object": "current",
  "api_version": "v1",
  "status_export": {"available": true, "source": "state/status.json",
                    "age_seconds": 4.2, "stale": false},
  "status": {"state": "token_budget", "...": "status export"},
  "session": {"id": "S-a298f648b0abef77", "provenance": "real",
              "server": {"model": "qwen", "stream": true},
              "overrides": {}, "git_commit": "abc1234", "...": "..."},
  "active_question": {"id": "Q-34b113faab99b166", "kind": "formal",
                      "status": "open", "...": "..."},
  "open_questions": [{"id": "Q-34b113faab99b166", "kind": "formal",
                      "status": "open", "...": "..."}],
  "unresolved_predictions": [],
  "recent_activity": [{"id": 66, "n": 33, "phase": "model", "...": "..."}],
  "latest_episode": {"id": "EP-31011d1d7774442a", "...": "..."},
  "latest_theory": null,
  "latest_experiment": null,
  "last_surprise": null,
  "last_artifact": null,
  "evidence_balance": {"harness": 35, "local": 4},
  "counts": {"sessions": 2, "steps": 66, "observations": 34,
             "observation_sources": 12, "questions": 1, "question_events": 0,
             "theories": 0, "predictions": 0, "experiments": 0,
             "artifacts": 0, "notes": 2, "episodes": 2,
             "retrieval_log": 1, "unresolved_predictions": 0,
             "worlds": {"local": 18, "synthetic": 5},
             "excluded": {"mock_sessions": 0, "mock_observations": 0,
                          "synthetic_observations": 5},
             "filters": {"include_mock": false, "include_synthetic": false,
                         "raw": false}},
  "raw_counts": {"sessions": 2, "steps": 66, "observations": 39, "...": "..."},
  "scope": {"include_mock": false, "include_synthetic": false, "raw": false},
  "freshness": {"kind": "live_export", "generated_at": "...",
                "age_seconds": 4.2, "stale": false},
  "agent_activity": {"determinable": true, "session_current": true,
                     "reason": "live API reads the canonical database"}
}
```

## Live and replica modes

The same API binary serves either mode. Defaults and all existing responses are
unchanged in `live` mode:

- **live** reads `state/gochujang.db` (`mode=ro`, `query_only=ON`) and the local
  status exports. This is the systemd service on the workstation.
- **replica** reads `<replica_root>/current.json` once per request, pins that
  generation, and serves
  `generations/<id>/snapshot/gochujang.db` with
  `mode=ro&immutable=1` plus `PRAGMA query_only=ON`. The status export and
  artifacts come from the same pinned generation. It never writes the volume
  and needs no model, GPU or research daemon.

In replica mode, `/v1/health`, `/v1/status`, `/v1/current` and the standalone
`/v1/sync` include:

```json
"sync": {
  "mode": "replica",
  "available": true,
  "source_id": "src-...",
  "generation_id": "g-0000000042-3f9a1c0b77de54aa",
  "sequence": 42,
  "schema_version": 2,
  "snapshot_created_at": "2026-12-03T18:30:00Z",
  "received_at": "2026-12-03T18:31:02Z",
  "age_seconds": 63.4,
  "stale": false,
  "stale_after_seconds": 1800,
  "artifact_count": 0
}
```

Honesty rules:

- A replica never reports that Gochu is currently running. Health adds
  `gochujang.reachability: "unknown"`; the platform is not polled.
- If the status export is older than `api.status_stale_seconds`, or if it
  reports an active harness state, `gochujang.state` is `"unknown"` and the last
  recorded value is exposed as `gochujang.last_reported_state` plus
  `gochujang.last_reported_at`.
- `session.current` is `false` in replica mode. The observatory renders "last
  reported", not "running now".
- `sync.stale` concerns replication age (`received_at` versus
  `sync_stale_seconds`). `status_export.stale` keeps its existing meaning.
- `/v1/status` and `/v1/current` add `freshness` (which clock: live export or
  replica snapshot, with `generated_at`/`received_at`/`age_seconds`/`stale`) and
  `agent_activity.determinable`, which is `false` in replica mode. Replica
  freshness must never be rendered as proof that the agent is running.
- If `current.json` is missing or invalid, health returns `503` with a complete
  body and `sync.available: false`; data endpoints return
  `503 replica_unavailable`.

### Research counts in replication manifests

The publisher's manifest (see `docs/SYNC.md`) carries raw `counts` for receiver
integrity and a separate `counts_scope.research` block. `counts` is the archival
per-table `COUNT(*)` and is never a research-activity total. Consumers that
render research activity, including the Observatory, must use
`counts_scope.research`; `counts_scope.excluded` and `counts_scope.excludes`
explain the subtraction (`trigger=mock`, `model_meta.kind=mock`,
`mode=synthetic`, `world=synthetic`). The `/v1/metrics` block follows the same
rule: `counts` (with `counts_scope`) is research-scoped and `raw_counts` is
archival only.

A concurrent activation affects only later requests: each request uses one
generation for its database, status and artifacts. Superseded generations must
be retained long enough for in-flight requests.

### Replica artifacts

Artifact resolution is by content hash:
`artifacts.id -> database hash -> <replica_root>/artifacts/<sha256>`. The
recorded `path` is metadata only and is never used for filesystem access. Blob
names must match `^[a-f0-9]{64}$`; anything else is forbidden. This means the
publisher must store the actual content hash in the snapshot database, which it
does.

See `docs/OBSERVATORY_INTEGRATION.md` for the receiver-side `current.json`
schema, root layout, atomic activation expectations, error codes and identity
test vector.

## Sessions and activity

### `GET /v1/sessions`

Real example from the first genuine open-ended run:

```json
{
  "object": "session",
  "id": "S-8d98db3edf1ba5ba",
  "started_at": "2026-12-03T16:13:41+00:00",
  "ended_at": "2026-12-03T16:16:50+00:00",
  "status": "budget_exhausted",
  "trigger": "cli",
  "mode": "open",
  "model_meta": {"host": "127.0.0.1", "kind": "llama",
                 "model": "qwen3.8-27b", "port": 8083, "stream": true},
  "summary": "state=budget_exhausted; model_calls=10; tool_calls=23; obs=17 q=1 experiments=0 artifacts=0",
  "last_step": 33,
  "provenance": "real",
  "duration_seconds": 189.0,
  "config": {"mode": "open", "budgets": {"...": "..."}},
  "prompt_sha256": "...",
  "config_sha256": "...",
  "git_commit": "...",
  "server": {"model": "qwen", "stream": true},
  "overrides": {"budgets": {"...": "..."}}
}
```

`sessions` new in v2: `prompt_sha256`, `config_sha256`, `server`, `git_commit`
and `overrides` record the exact prompt/config/server context. `server` and
`overrides` are sanitized with the same denylist as `config`/`model_meta`:
secret-like keys are removed and absolute host paths reduced to basenames.

`GET /v1/sessions/{id}` returns one record. `GET /v1/activity` returns
lightweight steps across sessions, newest first:

```json
{
  "object": "list", "resource": "steps",
  "items": [
    {"object": "step", "id": 66, "session_id": "S-a298f648b0abef77",
     "n": 33, "phase": "model", "kind": "chat", "status": "completed",
     "created_at": "2026-12-03T16:28:35+00:00",
     "detail_url": "/v1/steps/66"}
  ],
  "pagination": {"limit": 50, "offset": 0, "total": 66,
                 "returned": 50, "has_more": true, "order": "desc"},
  "note": "Harness-recorded step metadata. Model text and reasoning live in /v1/steps/{id} and are model output, not harness facts."
}
```

`GET /v1/steps/{id}` adds the recorded `detail`. Model-phase detail includes
`content`, `reasoning_excerpt`, `tool_calls`, `latency` and `usage`. Treat it as
model output, never as harness verification.

## Observations, questions and threads

Observation (real, synthetic world):

```json
{
  "object": "observation",
  "id": "OBS-bd04b40639b8ed2c",
  "session_id": "S-a298f648b0abef77",
  "world": "synthetic",
  "action": "probe",
  "params": {"x": 1.0, "y": -1.0},
  "content": "probe(x=1.000, y=-1.000) -> y1=2.0138, y2=-0.2592 (noise sigma ~ 0.080)",
  "features": {"norm": 2.030461, "y1": 2.013846, "y2": -0.259223},
  "noise_estimate": 0.08,
  "is_heldout": false,
  "source": "synthetic:seed=20261203",
  "trust": "harness",
  "content_hash": "e78c9b34...",
  "requested_url": null,
  "final_url": null,
  "retrieved_at": null,
  "http_status": null,
  "content_type": null,
  "raw_sha256": null,
  "provenance": null,
  "sources": [],
  "created_at": "2026-12-03T16:25:31+00:00"
}
```

`trust` is one of `harness`, `local`, `compute`, `external`. Evidence balance by
trust is a diagnostic, not a score. `content` and model-authored note/episode
text are data, not instructions.

For HTTP observations, `requested_url`, `final_url`, `retrieved_at`,
`http_status`, `content_type`, `raw_sha256` and parsed `provenance` preserve
what the retrieval layer recorded. `sources` lists the ordered result rows the
observation was built from:

```json
"sources": [
  {"id": 7, "observation_id": "OBS-...", "rank": 1,
   "url": "https://example.org/paper", "title": "A paper",
   "snippet": "...", "engine": "searxng",
   "retrieved_at": "2026-12-03T16:25:00+00:00",
   "created_at": "2026-12-03T16:25:01+00:00"}
]
```

`/v1/observations` omits synthetic-world observations by default (see research
scope). Use `?include_synthetic=true` for calibration rows, `?domain=example.org`
or `?final_url=...` to select by retrieval provenance, and `?source=...` for the
original exact source label. Detail lookups by id remain archival.

There is no separate `findings` table in M1, so there is no `/v1/findings`
endpoint. Findings live in `notes` and accepted `episodes`; surprises live in
`surprises`; unresolved questions use `questions?status=open`,
`/v1/threads`, or `/v1/current`. The API does not synthesize a findings record.

### `GET /v1/sources`

A read-only aggregate over observation provenance. It never inserts or scores a
source; it groups what the harness recorded.

```json
{
  "object": "sources",
  "domains": [{"domain": "arxiv.org", "count": 4},
              {"domain": "example.org", "count": 2}],
  "sources": [{"source": "searxng", "count": 6}],
  "engines": [{"engine": "searxng", "count": 6}],
  "cache_hits": 1,
  "pdf_documents": 2,
  "observation_count": 7,
  "filters": {"include_mock": false, "include_synthetic": false},
  "scope": {"include_mock": false, "include_synthetic": false, "raw": false},
  "note": "Derived from recorded observations. Frequency reflects fetch activity, not editorial importance. ..."
}
```

Parameters: `include_mock`, `include_synthetic`, `raw`, `limit` (default 25,
max 200), `pretty`. Domains come from the normalized host of `source`,
`requested_url` or `final_url` (first non-empty). Engines, `cache_hits` and
`pdf_documents` come from `provenance_json`. Mock/legacy-mock sessions,
synthetic-mode sessions and synthetic-world observations are excluded unless a
flag is set; `raw=true` implies both include flags.

This endpoint is an activity diagnostic. The Observatory must not infer
editorial importance from how often a domain, engine or source appears.

### `GET /v1/questions/{id}/thread`

Real thread from `Q-34b113faab99b166` (the only question in the verified data):

```json
{
  "object": "thread",
  "question": {
    "id": "Q-34b113faab99b166",
    "kind": "formal",
    "status": "open",
    "text": "Is the synthetic probe output truly linear in (x,y) ...?",
    "scope": "synthetic world, (x,y) in [-1,1]^2",
    "measurable_outcome": "Fit a linear model ... report residual std ...",
    "falsification": "The linear model is falsified ...",
    "origin": {"observation_ids": ["OBS-b7bbfb9050afcc51", "..."]}
  },
  "ancestors": [],
  "children": [],
  "theories": [],
  "predictions": [],
  "experiments": [],
  "revisions": [],
  "origin_observations": [{"id": "OBS-b7bbfb9050afcc51", "sources": [],
                           "...": "..."}],
  "missing_origin_observation_ids": [],
  "events": [
    {"id": "QEV-...", "question_id": "Q-...", "event": "conclude",
     "from_status": "open", "to_status": "concluded",
     "note": "residual stayed below threshold", "evidence": {},
     "created_at": "2026-12-03T17:00:00+00:00"}
  ],
  "conclusions": [{"event": "conclude", "...": "..."}],
  "latest_conclusion": {"event": "conclude", "...": "..."},
  "counts": {"ancestors": 0, "children": 0, "theories": 0,
             "predictions": 0, "experiments": 0, "revisions": 0,
             "origin_observations": 5, "events": 1, "conclusions": 1}
}
```

The zero counts are the honest state of the research record, not an API error.
`GET /v1/threads` lists root questions with aggregate counts. Threads are
derived from `questions.parent_id`; there is no thread table. Question lifecycle
is not derived: `question_events` is an append-only table. Reopening a question
and concluding it again appends another event; prior conclusions are retained,
and `latest_conclusion` is the newest `conclude` event. `/v1/questions/{id}`
returns the same `status_history`/`lifecycle_events`/`conclusions`/
`latest_conclusion` fields.

`/v1/threads` and `/v1/questions/{id}/thread` accept `include_mock`,
`include_synthetic` and `raw`, and default to research scope. The root question
of a thread is always returned by id (archival); its linked collections use the
selected scope.

## Theories, predictions, revisions, experiments

- `theories` are versioned. The recorded `kind` is `theory` or `hypothesis`;
  filter with `?kind=hypothesis`. `supersedes` points at the prior theory; older
  versions remain queryable. `version` and `confidence` are harness-recorded.
  There is no separate hypotheses endpoint.
- `predictions` include `target`, `expected`, `target_key`, parsed `context`,
  `probability`, `tolerance`, `resolved`, `error_kind`, `error_value`, and
  `brier`. Unresolved predictions have null error fields. Resolution
  provenance is exposed as `resolved_by_kind`, `resolved_by_id`,
  `resolved_session_id`, `resolved_at` and `resolution_note`; historical rows
  are never rewritten. `experiment_ids` and `preregistered` show experiments
  that cite the prediction, so an exploratory claim and a preregistered test
  are distinguishable without guessing.
- `revisions` are append-only; `prediction_error_ids` is an array.
- `experiments` are frozen records with `mode`, `criteria`, `code_hash`,
  `frozen_dir` (repository-relative), `status`, `result` and `conclusion`.
  `result` contains metrics and per-criterion verdicts computed by the harness
  when the run executes; this is not an independent evaluator (not implemented
  in M1). `mode=exploratory` experiments are not confirmations.
- `experiment_runs` carry exit code, stdout path/hash, metrics, artifacts, seed,
  wall time and status. A completed identical run is returned from the record;
  there is no API endpoint to start a run.

## Artifacts

Artifacts are addressed by database id, never by caller-supplied path.

`GET /v1/artifacts` returns metadata and an availability block:

```json
{
  "object": "artifact",
  "id": "ART-...",
  "session_id": "S-...",
  "name": "result.json",
  "kind": "experiment_output",
  "path": "lab/artifacts/EXP-.../result.json",
  "hash": "sha256...",
  "size": 173,
  "content_type": "application/json",
  "step_id": 42,
  "source": "experiment_output",
  "manifest": {"experiment_id": "EXP-..."},
  "retrievable": true,
  "content_url": "/v1/artifacts/ART-.../content",
  "file": {
    "content_type": "application/json; charset=utf-8",
    "inline": true,
    "retrievable": true,
    "size_on_disk": 173,
    "modified_at": "2026-12-03T16:20:00+00:00"
  }
}
```

`GET /v1/artifacts/{id}/content` streams bytes with `Content-Length`, `ETag`,
`Last-Modified` and `Content-Disposition`. `If-None-Match` returns `304`. `HEAD`
returns headers only. No `Range` support. The `ETag` is a weak size/mtime change
detector over the stored blob.

Live mode resolves `artifacts.hash` to
`state/artifact-store/blobs/<sha256>`. The recorded `path` is metadata only.
Replica mode resolves the same hash under `<replica_root>/artifacts/<sha256>`.
Neither mode re-reads a mutable working file.

Security rules:

- The recorded hash must be a lowercase SHA-256 hex digest; the blob must be a
  regular, non-symlink file inside the protected store.
- After `open(O_RDONLY|O_NOFOLLOW)`, the descriptor is checked through
  `/proc/self/fd` to confirm the opened object is still inside the store.
- HTML, XHTML, SVG, JavaScript, XML and WebAssembly are served as
  `application/octet-stream` attachments. Text, JSON, CSV, Markdown and safe
  raster images may be inline. Agent-served content also carries
  `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src
  'none'; sandbox`.
- Missing blobs produce `404 artifact_not_found`; an absent/invalid hash or a
  blob outside the store produces `403 artifact_forbidden`. Metadata remains
  available with `retrievable: false`, and replica mode forwards the manifest
  `status`/`reason` (for example `missing`, `corrupt`, `unsafe`).

Only artifacts admitted by the autonomous publication policy and an
eligible, hash-bound curator decision appear in a published generation at all.
Uncertified artifacts are therefore absent from the public replica rather than
present as metadata-only records; their bytes remain in the local protected
store.

## Graph, memory, skills, self-model

### `GET /v1/graph`

Derived nodes/edges from recorded relationships:

- `session_contains`
- `question_parent`, `question_cites_observation`
- `question_has_theory`, `theory_supersedes`
- `theory_has_prediction`, `question_has_prediction`
- `theory_has_revision`, `revision_cites_prediction`
- `question_has_experiment`, `theory_has_experiment`,
  `prediction_has_experiment`, `experiment_has_run`
- `prediction_has_surprise`
- `note_cites_observation`, `question_has_action`
- `experiment_has_artifact`, `episode_references_artifact`

Parameters: `session_id`, `include_observations` (default true), `limit`
(default 5000, max 20000), `include_mock`, `include_synthetic`, `raw`, and
`pretty`. Edges are emitted only between retained nodes; `truncated: true`
reports the cut. Dangling cited ids produce no fabricated node or edge. The
graph defaults to research scope; `raw=true` implies both include flags.

Real example (`session_id=S-8d98db3edf1ba5ba&include_observations=false`):

```json
{
  "object": "graph",
  "session_id": "S-8d98db3edf1ba5ba",
  "include_observations": false,
  "truncated": false,
  "counts": {"nodes": 5, "edges": 4,
             "by_type": {"episode": 1, "note": 2, "question": 1, "session": 1}},
  "nodes": [
    {"id": "S-8d98db3edf1ba5ba", "type": "session",
     "label": "session open budget_exhausted",
     "session_id": "S-8d98db3edf1ba5ba",
     "href": "/v1/sessions/S-8d98db3edf1ba5ba"},
    {"id": "Q-34b113faab99b166", "type": "question",
     "label": "Is the synthetic probe output truly linear in (x,y)...?",
     "href": "/v1/questions/Q-34b113faab99b166"}
  ],
  "edges": [
    {"source": "S-8d98db3edf1ba5ba", "target": "Q-34b113faab99b166",
     "type": "session_contains"}
  ]
}
```

### `GET /v1/memory` and `GET /v1/memory/search`

`/v1/memory` returns counts, recent notes, recent retrieval log, the available
search kinds, skills availability, and `self_model.available: false`.
`/v1/memory/search?q=linearity&kinds=notes,theories` uses SQLite FTS5:
`score` is bm25 (lower is better), `snippet` is a bounded excerpt. It never
calls an LLM. `kinds` is a comma-separated subset of
`observations,questions,theories,episodes,notes`.

Both endpoints default to research scope and accept `include_mock`,
`include_synthetic` and `raw`; the response echoes the effective flags under
`scope`. Search filters mock/legacy-mock and synthetic-mode sessions before
ranking, so scripted or calibration rows cannot displace research hits.

### `GET /v1/skills`

Lists files under `lab/skills` (name, size, modified time, executable bit).
Symlinks are skipped. This is a directory listing, not a skill executor. At
verification time the directory was empty, so `items` was `[]`.

### `GET /v1/self-model`

Always:

```json
{
  "object": "self_model",
  "api_version": "v1",
  "available": false,
  "implemented": false,
  "reason": "Gochujang M1 does not implement a harness-owned operational self-model. The API returns no fabricated summary.",
  "expected_sources": []
}
```

An Observatory should render "not yet measured", not a generated summary.

## Metrics

`GET /v1/metrics` returns:

- `api`: uptime, start time, max RSS and CPU time of the API process.
- `database`: schema version, database/WAL/SHM bytes, and two count sets:
  `counts` uses research scope (default), `raw_counts` is all-inclusive, and
  `counts_scope` reports the flags. Both include v2 tables
  `observation_sources` and `question_events`.
- `gochujang`: latest session, token usage aggregated from model-step `usage`,
  model-call latency, all-time and latest-session tool-call counts, experiment
  run totals, evidence balance, budgets from the status export, and sessions by
  provenance/status.
- `model`: sanitized status-export model metadata (owned, port, context,
  cache type, hashes, sizes); absolute paths are reduced to basenames.
- `resources`: host load average.

Real excerpt:

```json
{
  "gochujang": {
    "state": "token_budget",
    "sessions_by_provenance": {"real": 2},
    "sessions_by_status": {"budget_exhausted": 1, "token_budget": 1},
    "latest_session_usage": {
      "model_calls": 6, "prompt_tokens": 51951,
      "completion_tokens": 22845, "total_tokens": 74796,
      "latency_seconds_total": 357.454, "latency_seconds_mean": 59.576
    },
    "tool_calls": {"world_observe": 42, "world_list": 2, "research_note": 2,
                   "checkpoint": 1, "memory_search": 1, "python_run": 1,
                   "research_question": 1},
    "latest_session_tool_calls": {"world_observe": 25, "world_list": 1,
                                  "memory_search": 1}
  },
  "model": {"owned": true, "port": 8083,
            "provenance": {"binary": "llama-server", "context": 32768,
                           "kv_cache": "q8_0", "...": "..."}},
  "resources": {"load_average": [0.4, 0.3, 0.2]}
}
```

Usage is computed from recorded step details; missing/invalid usage is skipped
rather than fabricated. `/v1/metrics` accepts `include_mock`,
`include_synthetic` and `raw` to switch the count and evidence scope.

## Error handling

All errors are JSON:

```json
{
  "object": "error",
  "api_version": "v1",
  "error": {
    "code": "invalid_query",
    "message": "since must be a valid ISO-8601 timestamp",
    "status": 400
  }
}
```

| Status | Code examples | Meaning |
|---|---|---|
| 400 | `invalid_query`, `unknown_query_parameter`, `duplicate_query_parameter`, `missing_query` | Bad parameter/value. |
| 401 | `unauthorized` | Missing/invalid token. `WWW-Authenticate: Bearer`. |
| 403 | `client_forbidden`, `artifact_forbidden` | Source not in allowlist, or artifact path not permitted. |
| 404 | `not_found`, `artifact_not_found` | Unknown endpoint/record/file. |
| 405 | `method_not_allowed` | Write method attempted; `Allow: GET, HEAD, OPTIONS`. |
| 503 | `database_unavailable`, `database_error`, `openapi_unavailable` | Database/schema/dependent file not usable; retry with backoff. |
| 500 | `internal_error` | Unexpected server fault; details stay in the log. |

JSON and artifact responses carry `X-Request-Id`; CORS preflight responses do
not. The access log records the method, path (no query string), status and
duration. Credentials are never logged.

### Unavailable capabilities

`GET /v1/capabilities` is authoritative. At M1:

- No write/control/scheduler endpoints. Use `gochujang pause|resume|stop` for
  operational control.
- No self-model; no fabricated summary.
- No independent evaluator; experiment criteria verdicts are harness-run.
- No skill execution; skills are listed as files.
- No model server polling or inference.
- Threads and the graph are derived views, not stored tables.
- No web dashboard in this repository.
- No placeholder discoveries are inserted to make pages look populated.

## Verification against real research data

Verified on 2026-12-03 against the genuine local-model sessions in
`state/gochujang.db`:

| Session | Mode | Model | Status | Provenance | Observations |
|---|---|---|---|---|---|
| `S-8d98db3edf1ba5ba` | open | qwen3.8-27b (llama) | budget_exhausted | real | 17 |
| `S-a298f648b0abef77` | open | qwen3.8-27b (llama) | token_budget | real | 22 |

Checked against actual rows:

- Health, status, current, sessions, activity, observations, questions, threads,
  notes, episodes, graph, memory search, skills, self-model, metrics.
- `Q-34b113faab99b166` returns five real origin observations and zero
  theories/predictions/experiments (the honest record).
- `provenance=real` returns both genuine sessions. The canonical database
  contained no mock or calibration sessions at verification time; those labels
  are exercised by `tests/test_api.py` with a temporary fixture database, never
  by inserting fake runs into the canonical record.
- `/v1/artifacts` returned an empty list because neither genuine session produced
  an artifact. Artifact confinement, traversal, symlink, missing-file, ETag and
  HEAD behavior are covered by the test suite on a fixture.
- `/v1/self-model` returned `available: false`; `/v1/skills` returned an empty
  list from the real `lab/skills` directory.
- No metadata response contained an absolute host path, token, environment
  dump, or arbitrary filesystem access.

The second run was still in progress when implementation began and completed
during verification. A read-only database check made during that run succeeded
while the harness writer was active. Concurrent-read behavior is also covered by
a test that holds an uncommitted `BEGIN IMMEDIATE` writer transaction while the
API serves `/v1/sessions`; the WAL reader sees the pre-transaction snapshot and
then the committed row.

## Tests and specification

```sh
python3 -I -m unittest discover -s tests -p 'test_api.py' -v
python3 -I -m unittest discover -s tests -v        # full suite
python3 -m json.tool docs/openapi.json > /dev/null # validate OpenAPI JSON
```

The API tests cover authentication, allowlists, pagination/filters, all
resources, derived threads/graph, artifact confinement and traversal/symlink
defenses, missing database, token-file permissions, sanitization, and
read-only enforcement.
