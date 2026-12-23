# Gochujang research synchronization protocol

Status: **draft v1 — canonical bridge contract**. The Gochujang implementation owns
this document and the publisher; the observatory implementation owns the
cluster-side receiver. Changes that affect the wire format require a protocol
version bump and a coordinated change on both sides.

This document is the contract between:

- the **publisher** on the Gochujang workstation (`../gochujang`, Python), and
- the **ingestion service** in the k3s DMZ (`../gochujang-observatory`, Go).

It also defines the additive API metadata that lets the observatory distinguish
current, stale and last-known data.

## 1. Roles and trust boundary

```text
workstation (private LAN)                     k3s cluster (DMZ)
┌──────────────────────────┐   HTTPS/443     ┌─────────────────────────────┐
│ Gochujang + SQLite (writer)  │ ──────────────► │ Caddy → ingestion service   │
│ snapshot publisher       │  upload only    │   → durable research volume │
│ local API (systemd)      │                 │ portable API (read-only)    │
└──────────────────────────┘                 │   → observatory frontend    │
        canonical source                      └─────────────────────────────┘
```

- The workstation **initiates** every connection. The cluster never connects
  into the private LAN. There is no SSH and no shared writable filesystem.
- Gochujang's SQLite database remains the only writable database and the canonical
  source. The publisher reads it with the SQLite backup API; it never copies
  live `-wal`/`-shm` files independently.
- The cluster stores immutable, validated generations. The replicated API
  serves them read-only. Nothing in the cluster writes research records.
- Publication failure must never interrupt, delay or invalidate research. The
  publisher is a separate process from the research loop.

## 2. Publication unit: a generation

A generation is a self-contained, content-addressed research snapshot:

```text
generation
├── manifest.json            canonical JSON, describes and checksums everything
├── snapshot/gochujang.db        sanitized SQLite backup, journal_mode=DELETE
└── status/status.json       sanitized status export used by /v1/status
artifacts/<sha256>           content-addressed blobs, stored once, shared by
                             all generations that reference them
```

Generation directories are immutable once activated. A new publication writes a
new directory; it never edits an active one. Artifact blobs are global and
deduplicated across generations.

### Identity and ordering

- `source_id`: stable random identifier generated once per Gochujang installation,
  `src-` followed by 32 lowercase hex characters. It is not a hostname and must
  not encode host or user information.
- `sequence`: positive integer, strictly increasing per source, persisted by the
  publisher. Ordered activation uses `sequence`, never wall-clock time.
- `manifest_sha256`: SHA-256 of the canonical manifest core (all fields except
  `generation_id` and `manifest_sha256`), hex lowercase.
- `generation_id`: `g-<sequence zero-padded to 10>-<first 16 hex of
  manifest_sha256>`, e.g. `g-0000000042-3f9a1c0b77de54aa`.

Canonical JSON means UTF-8, keys sorted, separators `,` and `:` with no extra
whitespace, no trailing newline. All timestamps are RFC 3339 UTC
(`2026-12-03T18:30:00Z`).

## 3. Manifest v1

```json
{
  "format": "gochujang-research-snapshot",
  "format_version": 1,
  "protocol_version": 1,
  "generation_id": "g-0000000042-3f9a1c0b77de54aa",
  "manifest_sha256": "<64 hex>",
  "sequence": 42,
  "source_id": "src-<32 hex>",
  "source_version": "0.1.0",
  "schema_version": 2,
  "created_at": "2026-12-03T18:30:00Z",
  "snapshot": {
    "path": "snapshot/gochujang.db",
    "sha256": "<64 hex>",
    "size": 409600,
    "integrity": "ok",
    "journal_mode": "delete"
  },
  "status": {
    "path": "status/status.json",
    "sha256": "<64 hex>",
    "size": 1536,
    "generated_at": "2026-12-03T18:29:41Z",
    "state": "thinking",
    "stale_after_seconds": 900
  },
  "artifacts": [
    {
      "id": "ART-0123456789abcdef",
      "sha256": "<64 hex>",
      "size": 173,
      "name": "result.json",
      "kind": "experiment_output",
      "recorded_path": "lab/artifacts/EXP-.../result.json"
    }
  ],
  "counts": {
    "sessions": 3, "steps": 66, "observations": 39, "observation_sources": 12,
    "questions": 1, "question_events": 3,
    "theories": 0, "predictions": 0, "experiments": 0, "experiment_runs": 0,
    "episodes": 2, "artifacts": 0, "notes": 2, "retrieval_log": 1
  },
  "counts_scope": {
    "research": {
      "sessions": 1, "steps": 60, "observations": 12, "observation_sources": 5,
      "questions": 1, "question_events": 3, "theories": 0, "predictions": 0,
      "experiments": 0, "experiment_runs": 0, "episodes": 2, "artifacts": 0,
      "notes": 2, "retrieval_log": 1
    },
    "excluded": {
      "sessions": 2, "steps": 6, "observations": 27,
      "observation_sources": 7, "questions": 0, "question_events": 0,
      "theories": 0, "predictions": 0, "experiments": 0,
      "experiment_runs": 0, "episodes": 0, "artifacts": 0, "notes": 0,
      "retrieval_log": 0
    },
    "excludes": [
      "sessions.trigger=mock",
      "sessions.model_meta.kind=mock",
      "sessions.mode=synthetic",
      "observations.world=synthetic"
    ]
  },
  "validation": {
    "integrity": "ok",
    "foreign_keys": "ok",
    "foreign_key_tables": ["observation_sources", "question_events"]
  },
  "sanitization": {
    "version": 2,
    "rules": [
      "drop-session-pid",
      "strip-model-host-port",
      "redact-absolute-paths",
      "sanitize-traversal-paths",
      "scan-all-database-text",
      "scan-manifest",
      "decode-percent-and-base64-secrets",
      "research-scoped-status"
    ]
  }
}
```

`manifest_core` is this object with `generation_id` and `manifest_sha256`
removed. The receiver recomputes `manifest_sha256` and `generation_id` and
rejects a mismatch with `422 manifest_checksum_mismatch`.

`counts` is the raw total of every row in the snapshot database. It exists for
the receiver's integrity check (`COUNT(*)` per table must match) and for
archival completeness. It is not a research-activity total. `counts_scope`
records the research view: `research` omits scripted (`sessions.trigger=mock`),
mock-provenance (`sessions.model_meta.kind=mock`), synthetic-mode
(`sessions.mode=synthetic`) sessions and synthetic-world observations, and
`excluded` is the per-table difference. Consumers that render research activity
must use `counts_scope.research`; `counts_scope.excludes` lists the exact
predicates so the subtraction is auditable. Both blocks are additive v1
fields; a v1 receiver that only verifies `counts` remains compatible.

`artifacts` lists only registered `artifacts` rows that are eligible for public
publication. Registration copies the exact bytes into
`state/artifact-store/blobs/<sha256>`; publication reads that immutable blob,
never the mutable recorded path. The recorded `id`, `hash`, `size` and `name`
are preserved exactly. A path containing `..` or `~`, a Windows drive path, or
control characters is rewritten to a safe repo-relative/basename form in the
published copy; content never depends on that path.

Eligibility has two layers. `publication_policy` deterministically admits only
ordinary source code, plain text, Markdown, numeric data and safe raster images
under the size limit, and withholds active documents, executables, archives,
malformed text, denylist hits and oversized files. The autonomous curator (the
existing local model in an isolated context) may further withhold material but
cannot override the policy. Decisions are bound to the content hash and stored
outside the research database. Absent, uncertain, malformed or failed
classifications withhold. Uncertified rows are omitted from the published
database entirely; their bytes remain local. `counts_scope.withheld_artifacts`
reports only the count, never the withheld identities.

A released artifact whose protected blob is missing or corrupt is withheld at
publication and reported in the publisher's local `artifact_recovery` detail.
Verified recovery copies an original only when it still matches the recorded
SHA-256 and size; a modified original is reported, never substituted.

Withholding also applies across publication surfaces. If a step, episode,
note, theory, observation, question or other published text reproduces a
distinctive verbatim window from a withheld artifact, the snapshot copy
replaces that field with an explicit withheld marker and rebuilds the matching
FTS indexes. The canonical research record is untouched; the local
`artifact_recovery.publication` detail counts the redacted fields. A final scan
of the built database fails closed if any such content survives.

Schema v2 adds provenance and lifecycle data to the snapshot: observation
columns `requested_url`, `final_url`, `retrieved_at`, `http_status`,
`content_type`, `raw_sha256` and `provenance_json`; the `observation_sources`
table; the `question_events` table; prediction resolution columns
(`target_key`, `context_json`, `resolved_by_kind`, `resolved_by_id`,
`resolved_session_id`, `resolved_at`, `resolution_note`); artifact
`content_type`/`step_id`/`source`; and session `prompt_sha256`,
`config_sha256`, `server_json`, `git_commit` and `overrides_json`. Historical
rows are copied unchanged; columns that did not exist when a row was created
remain `NULL` and are serialized as `null`, never backfilled with invented
values.

`validation.foreign_keys` is `ok` only when `PRAGMA foreign_key_check` returns
no rows for the sanitized snapshot. A dangling `observation_sources` or
`question_events` edge aborts the snapshot before publication; the publisher
does not upload a generation whose counts are internally inconsistent. The
receiver repeats both the count and foreign-key checks at commit.

## 4. Authentication and transport

- Base URL: `https://gochujang-ingest.erik-schuetze.dev/v1/ingest`.
- Every request carries `Authorization: Bearer <ingest-token>`. The token is a
  dedicated, random 32-byte value, distinct from the observatory read token.
- TLS certificates are verified against the system trust store. Redirects are
  not followed; a redirect is an error. Proxy environment variables are ignored
  by the publisher.
- The ingestion endpoint is the only public write surface. It is not linked
  from the observatory and is not useful without the token. Caddy terminates
  TLS and forwards over the cluster network.
- The token lives on the workstation at `~/.config/gochujang/publish.env`
  (mode 0600), outside the repository, `state/` and the agent-accessible `lab/`.
  In the cluster it is a Secret, never in Git. Rotation requires a restart of
  the ingestion Deployment and an update to the workstation env file. The
  Gochujang implementation accepts `GOCHUJANG_INGEST_TOKEN` or
  `GOCHUJANG_PUBLISH_TOKEN` as the token variable name.
- The read API token (`GOCHUJANG_API_TOKEN`) is separate and used only between the
  observatory and the in-cluster API. Neither token is accepted in the other
  role.
- **Direct ingress address (DMZ topology).** The tested workstation can reach
  the cluster Caddy LoadBalancer at `192.0.2.90:443`, while public-DNS
  hairpin from the private LAN does not complete TLS. The publisher therefore
  supports an optional `GOCHUJANG_PUBLISH_CONNECT_ADDR=host:port` (or `--connect-addr`):
  the TCP connection goes to that address, while SNI, the HTTP `Host` header and
  certificate verification still use the hostname in `GOCHUJANG_PUBLISH_URL`. This
  is not TLS verification bypass; the presented certificate must be valid for
  the configured hostname. If a firewall rule is needed at all, the minimum is
  workstation `192.0.2.76` → Caddy `192.0.2.90:443/TCP`; no DMZ→LAN rule
  is required or permitted.

## 5. HTTP protocol

All bodies are JSON unless stated otherwise. Errors have the shape:

```json
{"error": "code", "message": "human readable", "request_id": "..."}
```

| Code | Meaning |
|---|---|
| 400 | malformed request / manifest |
| 401 | missing or invalid token |
| 404 | unknown generation |
| 409 | stale sequence, source mismatch, or state conflict |
| 413 | declared or actual body exceeds a limit |
| 422 | validation failed (checksum, schema, integrity) |
| 429 | rate limited; honour `Retry-After` |
| 503 | storage unavailable; safe to retry |

### 5.1 Begin a generation

`POST /v1/ingest/generations` — body: the full manifest.

The receiver validates the manifest envelope, computes the identity, and creates
a `pending` generation. Response `200`:

```json
{
  "generation_id": "g-0000000042-3f9a1c0b77de54aa",
  "state": "pending",
  "sequence": 42,
  "missing_artifacts": ["<sha256>", "..."],
  "existing_artifacts": ["<sha256>", "..."],
  "snapshot_present": false,
  "status_present": false,
  "limits": {"artifact_bytes": 104857600, "generation_bytes": 1073741824}
}
```

- Replaying the same `generation_id` and manifest is idempotent: the same
  response is returned and pending progress is preserved.
- If the generation is already active, respond `200` with `"state": "active"`
  and `"duplicate": true`; the publisher stops.
- If `sequence` is lower than the source's current sequence, respond `409`
  `stale_generation` with `current_sequence` and `current_generation_id`. The
  publisher must not retry blindly; it reconciles its local sequence and logs.
- If `source_id` differs from the active source, respond `409`
  `source_mismatch`. A human must resolve this; the receiver never silently
  replaces another source's history.
- Same `sequence` with a different `manifest_sha256` → `409` `sequence_conflict`.

### 5.2 Upload artifacts

`PUT /v1/ingest/artifacts/{sha256}` — body: raw bytes,
`Content-Type: application/octet-stream`, exact `Content-Length`; optional
`X-Gochujang-Size` must match.

- The receiver streams to a staging file, hashes it, and only then moves it into
  the content-addressed store. A hash or size mismatch returns `422` and leaves
  no partial blob.
- If the blob already exists, respond `200` with `"deduplicated": true` and do
  not read or replace the body (the receiver may still drain it).
- Retrying is always safe. Artifacts are never modified in place.

### 5.3 Upload snapshot and status

- `PUT /v1/ingest/generations/{generation_id}/snapshot` — raw SQLite bytes.
- `PUT /v1/ingest/generations/{generation_id}/status` — JSON status export.

Both are staged, hashed and verified against the manifest. A repeated upload
replaces only the staging file for that generation; it never touches an active
generation. Uploading to an active generation is idempotent (`duplicate: true`)
and does not modify it.

The publisher uploads the snapshot first, then status, then artifacts. Any
order is acceptable to the receiver; `commit` is the barrier.

### 5.4 Commit and activate

`POST /v1/ingest/generations/{generation_id}/commit` — empty body.

The receiver, in order:

1. Confirms the manifest identity and version.
2. Confirms the snapshot and status blobs are present with matching size and
   SHA-256, and every non-missing artifact blob is present with matching size
   and hash.
3. Opens the staged database read-only and runs `PRAGMA integrity_check`
   (must be `ok`), checks required tables exist, reads `schema_migrations`
   (`max(version)` must equal `schema_version`), confirms raw `COUNT(*)` per
   table matches `manifest.counts` (the research view is `counts_scope` and is
   not the receiver's consistency check), and runs `PRAGMA
   foreign_key_check` (no dangling `observation_sources` or `question_events`
   edges). Unknown/higher schema versions are rejected.
4. Rejects any staged path that is not a regular file, is a symlink, or escapes
   the generation's staging directory.
5. Atomically activates: `rename` the fully validated staging directory to
   `generations/<generation_id>/`, then atomically replace `current.json`
   (`write temp → fsync → rename → fsync directory`).
6. Applies retention (below).

Response `200`:

```json
{
  "state": "active",
  "generation_id": "g-0000000042-3f9a1c0b77de54aa",
  "sequence": 42,
  "activated_at": "2026-12-03T18:31:02Z",
  "previous_generation_id": "g-0000000041-...",
  "retained": ["g-0000000042-...", "g-0000000041-..."]
}
```

A failed validation returns `422` with a code such as
`integrity_check_failed`, `schema_mismatch`, `count_mismatch` or
`missing_blob`; `current.json` is untouched. The last known valid generation
remains active.

### 5.5 Status and introspection

- `GET /v1/ingest/generations/{generation_id}` → state
  (`pending|receiving|validated|active|failed|superseded`), which blobs are
  present, last error, and timestamps. Used by the publisher to resume.
- `GET /v1/ingest/status` → the active generation, the recent generations,
  storage usage, retention settings, protocol version and server time.
- `GET /v1/ingest/health` → `200` when the research volume is readable and
  writable, independent of the active generation.

## 6. Idempotency, retries and incomplete publications

- Every request is idempotent by `(generation_id, sha256)`; there are no
  one-shot identifiers. Replaying a request after an ambiguous timeout is safe.
- The publisher persists the pending generation (manifest + upload progress) in
  `state/publish/pending.json`. On the next trigger it calls
  `GET /v1/ingest/generations/{id}` and resumes only what is missing.
- Retries use bounded exponential backoff with jitter: roughly 1s, 2s, 4s, 8s,
  16s, 32s, 60s, capped at 5 minutes, with a configurable attempt budget per
  run. State is persisted, so a new process continues where the old one
  stopped. Transient network errors, `429` and `503` are retried; `4xx`
  validation errors are not (they are reported and the generation stays
  pending for inspection).
- Uploads are whole-file. An interrupted upload is discarded and restarted; the
  receiver never treats a partial file as valid.
- Staging directories older than 24 hours are garbage-collected. A failed or
  abandoned generation never becomes active and never affects `current.json`.
- Receiver retention: keep the active generation plus the 4 most recent valid
  predecessors (5 total, configurable). Delete older generations and
  unreferenced artifact blobs. Never delete the active generation or any blob it
  references. Retention runs only after a successful activation.

## 7. Replicated API contract additions

The API keeps every existing endpoint and response field. In replica mode it
adds:

- `GET /v1/health`: `"mode": "replica"` and a `sync` object.
- `GET /v1/status`, `/v1/current`, `/v1/health`: a `sync` object.
- `GET /v1/sync`: the same object as a standalone resource (new, additive).

```json
"sync": {
  "mode": "replica",
  "available": true,
  "source_id": "src-...",
  "generation_id": "g-0000000042-...",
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

- In replica mode the platform is never reported as currently running. Health
  adds `"reachability": "unknown"` and `gochujang.state` is `"unknown"` when the
  status export is older than `status_stale_seconds`; the previous value is
  exposed as `gochujang.last_reported_state` with `last_reported_at`.
- `status_export.stale` keeps its existing meaning (the export itself is old).
  `sync.stale` means the cluster has not received a successful publication for
  longer than `sync_stale_seconds` (default 1800).
- `current.session` retains the last recorded session but adds
  `"current": false` when it comes from a stale export or a session whose status
  is `running` but whose export is stale. The observatory renders “last reported”
  rather than “running now”.
- Live mode keeps current behavior and omits `sync` (or reports
  `"mode": "live"`); consumers must tolerate both.

`/v1/status` and `/v1/current` also expose two separate clocks so replication
freshness is never confused with research activity:

```json
"freshness": {
  "kind": "replica_snapshot",
  "generated_at": "2026-12-03T18:30:00Z",
  "received_at": "2026-12-03T18:31:02Z",
  "age_seconds": 63.4,
  "stale": false,
  "stale_after_seconds": 1800,
  "generation_id": "g-0000000042-3f9a1c0b77de54aa"
},
"agent_activity": {
  "determinable": false,
  "session_current": false,
  "reason": "replica serves an immutable generation; it cannot observe live agent activity"
}
```

`freshness` describes the data being served. `agent_activity` describes whether
the API can actually observe the agent; in replica mode it is always
`determinable: false`. A fresh generation is not evidence that the agent is
running, and an old generation is not evidence that it stopped.

### 7.1 Schema v2 data through the replicated API

Replication copies the new tables and columns verbatim after sanitization, so
the replica API serves the same provenance and lifecycle fields as live mode:

- Observations include `requested_url`, `final_url`, `retrieved_at`,
  `http_status`, `content_type`, `raw_sha256`, parsed `provenance`, and
  structured `sources` from `observation_sources`.
- Questions include `latest_conclusion`, `conclusions`, `status_history` and
  `lifecycle_events`; `/v1/questions/{id}/thread` includes the events and
  conclusions alongside the question tree.
- Predictions include resolution provenance (`resolved_by_kind`,
  `resolved_by_id`, `resolved_session_id`, `resolved_at`, `resolution_note`)
  and experiment/preregistration linkage (`experiments`, `experiment_ids`,
  `preregistered`).
- Artifacts include `content_type`, `step_id`, `source`; content addressing is
  unchanged (see section 8).
- Sessions include sanitized `server`/`overrides`, `prompt_sha256`,
  `config_sha256` and `git_commit`.

`GET /v1/sources` aggregates recorded retrieval activity into domains, source
labels, search engines, cache hits and PDF counts. Both live and replica modes
apply the same research defaults: scripted (mock) sessions and synthetic
calibration observations are excluded unless `include_mock`,
`include_synthetic` or `raw=true` is passed. Detail endpoints by id remain
archival, so a record excluded from ordinary lists is still reachable when its
id is known. These counts describe fetching, not editorial importance; the
observatory must not rank or promote material because it was fetched often.

A request reads `current.json` once and pins that generation for its whole
lifetime (database and artifacts from the same directory). A concurrent
activation affects only later requests. Superseded generations are retained long
enough that an in-flight request cannot observe a mix.

## 8. API configuration (both environments)

| Variable / flag | Default | Meaning |
|---|---|---|
| `GOCHUJANG_API_MODE` / `--mode` | `live` | `live` reads `state/gochujang.db`; `replica` reads `current.json` + generation |
| `GOCHUJANG_REPLICA_ROOT` / `--replica-root` | `/data` | Replica data root containing `current.json` |
| `GOCHUJANG_API_HOST`, `GOCHUJANG_API_PORT` | `127.0.0.1`, `8091` | Bind address |
| `GOCHUJANG_API_TOKEN`, `GOCHUJANG_API_TOKEN_FILE` | — | Read token; required for non-loopback |
| `GOCHUJANG_SYNC_STALE_SECONDS` | `1800` | Age at which replication is flagged stale |
| `GOCHUJANG_API_STATUS_STALE_SECONDS` | `900` | Existing status-export stale threshold |

In replica mode the API opens `generations/<id>/snapshot/gochujang.db` with
`mode=ro&immutable=1` and `PRAGMA query_only=ON`; it opens the status file and
artifacts from the same generation directory. It never writes to the volume and
requires no inference backend, GPU, model or research daemon.

Artifact resolution in replica mode is by content hash: `artifacts.id` →
database `hash` → `<replica_root>/artifacts/<sha256>`. The recorded `path` is
metadata only and is never used for filesystem access. Blob names must match
`^[a-f0-9]{64}$`.

Container: a small Python image (stdlib only), non-root, read-only root
filesystem, `/data` mounted read-only, `/tmp` an emptyDir, `/v1/health` used for
readiness/liveness. The image is built and published by Gochujang's CI and pinned by
digest in the cluster manifests. The existing local systemd service continues to
run in `live` mode with no change to its configuration.

## 9. Sanitization requirements

The publisher exports only research data:

- `sessions.pid` is removed; `sessions.model_meta_json` keeps `kind`, `model`
  and `stream` but drops `host` and `port`. `sessions.server_json` and
  `sessions.overrides_json` are sanitized before export: secret-like keys
  (`token`, `api_key`/`apikey`, `access_token`, `refresh_token`, `id_token`,
  `private_key`, `authorization`, `password`, `secret`, credentials,
  environment/argv fields and variants containing those tokens) are dropped,
  and absolute host paths are reduced to repository-relative or basename form.
- The same JSON scrubbing applies to `observations.provenance_json`,
  `question_events.evidence_json` and `predictions.context_json`. URLs,
  titles, snippets, engine names, hashes, timestamps and status transitions
  are preserved because they are the research provenance being replicated.
- Absolute filesystem paths in host-metadata fields (`model`, `config`,
  `provenance`, experiment paths, artifact `path`) are redacted or made
  repository-relative. The host prefixes recognised by the scrubber and by the
  denylist include `/home/`, `/Users/`, `/root/`, `/etc/`, `/usr/`, `/proc/`,
  `/run/`, `/var/`, `/opt/`, `/srv/`, `/mnt/`, `/data/`, `/tmp/`, `/sbin/`,
  `/bin/` and Windows drive paths. A Windows drive path is recognised only
  when the drive letter and separator are followed by a real path segment (at
  least three ordinary filename bytes), so serialized JSON text such as
  `d:\n`, `a:\u1234` and `t:\"` and LaTeX-like prose such as `x:\y` are kept
  as ordinary research text rather than being mistaken for a host path.
  Standard read-only `/proc` introspection files that carry no host/path
  identity (`cpuinfo`, `meminfo`, `loadavg`, `stat`, `uptime`, `version`,
  `mounts`, `mountinfo`, `vmstat`, `diskstats`, `filesystems`, `cgroups`,
  `partitions`, `devices`, `swaps`, and the `self/` equivalents `smaps`,
  `smaps_rollup`, `status`, `stat`, `statm`, `maps`, `mountinfo`, `mounts`,
  `limits`, `io`, `oom_score`, `oom_score_adj`, `comm`, `wchan`, `sched` and
  `schedstat`) are likewise ordinary research text: a note may cite
  `/proc/cpuinfo` or `/proc/self/smaps` without aborting publication.
  Numeric pids and process-state entries that expose arguments, environment or
  file descriptors (`/proc/1234/status`, `/proc/self/cmdline`,
  `/proc/self/environ`, `/proc/self/fd`, `/proc/self/root`, `/proc/self/cwd`,
  `/proc/self/exe`) remain high-confidence hits.
  Relative paths containing `..` or `~` are reduced to their basename. Model
  reasoning and ordinary research text are preserved.
- `status.json` drops process ids, host paths, model binary/model/template
  paths, `owned`, and argv details; it keeps the honest research state,
  timestamps, counts and evidence balance. If no readable status export exists,
  the publisher derives the status from the snapshot and applies the same
  research default as the API: the newest non-mock, non-synthetic session is
  reported and `counts`/`evidence_balance` exclude mock sessions and
  synthetic-world observations. The derived document records the exclusion
  predicates and per-table excluded totals under `counts_scope`. The
  `include_mock`/`include_synthetic` query flags on `/v1/status` (and the
  equivalent live flags) select the research scope used by the derived
  fallback only; when a readable status export exists it is served as written,
  so those flags do not rewrite already-recorded export counts.
- Only deliberately registered artifacts that pass the deterministic policy
  and the hash-bound curator decision are included. Bytes come from the
  protected content-addressed store; the mutable working file is never read for
  publication. Logs, `state/server/`, tokens, journal files, config, input
  drop-boxes, unregistered files and withheld artifacts are never exported.
  A forbidden artifact path is replaced by its basename in the snapshot rather
  than written back verbatim.
- Before upload, the publisher scans every text value in the sanitized
  database (including observation content, step `detail_json`, URLs,
  provenance and redirect fields), the canonical manifest, the status document,
  and each artifact body. A value is scanned raw, percent-decoded (up to two
  levels), after bounded base64 decoding, and after expanding JSON backslash
  escapes (`\n`, `\r`, `\t`, `\b`, `\f`, `\"`, `\\`, `\/` and bounded
  `\uXXXX`, including surrogate pairs). Escape expansion runs to a bounded
  fixpoint of 16 passes: canonical JSON serialization adds one escape level, so
  a value nested up to 12 levels is fully decoded, and the bound is high enough
  to keep every intermediate form cheap to scan. If escapes remain after the
  bound (deeply nested input, or non-JSON `\xNN` sequences), a normalized scan
  copy replaces each residual escape with whitespace so its trailing letter
  cannot act as a word byte and hide a following host path. Raw and every
  decoded/normalized form are scanned. High-signal denylist patterns cover
  private-key markers, common credential prefixes (`sk-`, `sk-proj-`,
  `sk-ant-`, `gsk_`, `hf_`, AWS `AKIA`, GitHub, Slack, Google, GitLab, npm,
  PyPI), `Authorization: Basic`/`Bearer` headers, bearer tokens, URL userinfo,
  query-string tokens, and
  `api_key`/`token`/`password`/`secret`/`private_key` assignments.
  The always-on high-confidence patterns are also applied to a POSIX-normalized
  scan copy of every decoded form. Each absolute-path token has repeated
  slashes collapsed, `.` segments removed, `..` segments resolved lexically
  (never above the root), a trailing slash dropped and a trailing `-` backup
  suffix stripped, and an NFC copy is scanned so canonically equivalent Unicode
  usernames match. Thus `/etc//passwd`, `/etc/./passwd` and
  `/etc/foo/../passwd` are equivalent to `/etc/passwd`, `/home//álice` is
  equivalent to `/home/álice`, and `/etc/passwd-` is equivalent to
  `/etc/passwd`. Broad URL-scoped prefix patterns are deliberately not applied
  to the normalized copy, because normalizing a URL's host and path could turn
  ordinary search-result text into a false positive.
  Broad absolute host-path patterns are not applied inside the contents of an
  `http(s)` URL (path or query): a search-result URL such as `?file=/tmp/x` is
  normal URL text, not a host-path leak. A high-confidence set aborts
  even inside URL path/query text, because a real publication has no reason to
  carry these locations and the policy prefers flagging over publishing:
  `/etc/passwd` and `passwd-`, `/etc/shadow` and `shadow-`, `/etc/group` and
  `group-`, `/etc/gshadow` and `gshadow-`, `/etc/sudoers`, `/etc/ssh/` and
  `/etc/hosts`; `/home/<user>` and `/Users/<user>` (any non-slash,
  non-whitespace user segment, including Unicode usernames; a user segment is
  required, so `?next=/home` and `https://example.com/home/` still publish);
  `/root/`; `/proc/<pid>` (numeric pids and process-state entries; the benign
  introspection files listed in section 9 are exempt); `/run/`; `/var/lib/`;
  and `/var/log/`. The user segment must contain at least
  one non-delimiter character, so bare directory references and URL
  punctuation do not match. This deliberately flags an ambiguous URL such as
  `https://example.com/home/alice`; ordinary search results (Wikipedia
  `Foo_(bar)` paths, `?file=/tmp/x`, `/data/paper.pdf`, `/opt/lookalike`,
  `?next=/home`, `/etc/passwords`, `/etc/hostname`, `/procurement/`,
  `/runway/`, `/variable/lib`) still publish.
  A URL span ends at every Unicode separator, format and control code point:
  categories `Zs`/`Zl`/`Zp` (including U+1680, U+2028/U+2029, U+202F, U+205F,
  U+3000), `Cf` (including U+00AD, U+061C, U+180E, U+200E/U+200F,
  U+202A-U+202E, U+2060-U+2064, U+2066-U+2069, U+200B/U+200C/U+200D, U+FEFF)
  and `Cc` (C0/C1 controls and 0x7F), plus the default-ignorable and
  invisible-modifier ranges U+00AD, U+034F, U+061C, U+115F-U+1160,
  U+17B4-U+17B5, U+180B-U+180F, U+200B-U+200F, U+202A-U+202E,
  U+2060-U+206F, U+3164, U+FE00-U+FE0F, U+FEFF, U+FFA0, U+FFF0-U+FFF8,
  U+1BCA0-U+1BCA3, U+1D173-U+1D17A and U+E0000-U+E0FFF. The explicit ranges
  cover invisible code points that fall in categories the category test would
  otherwise treat as URL text (combining marks, Hangul fillers, variation
  selectors, tag characters and unassigned specials). The check decodes UTF-8
  code points and classifies them by Unicode category instead of enumerating
  bytes, so a newly added invisible code point cannot bypass it, while visible
  letters, numbers, punctuation, symbols, ordinary combining marks (for example
  a decomposed `café`) and emoji inside a non-ASCII URL path are never mistaken
  for terminators.
  `,`, `;` and `|` are valid URL bytes: they end a span only when a
  host-path-looking value follows before the next token boundary and no query
  or fragment marker precedes it. Thus `...x,/home/alice` still aborts while an
  ordinary search-result URL such as `?q=alpha,beta&file=/tmp/x` publishes.
  A balanced `)`, `]` or `}` stays in the URL (for example Wikipedia's
  `Foo_(bar)`), but the span ends immediately after the closer so a path that
  merely follows the bracket is still scanned
  (`Foo_(bar)/etc/passwd` aborts). A direct `?`/`#` continuation, or a bracket
  already inside a query/fragment (`?q=Foo_(bar)&x=1`), remains URL-scoped.
  An unmatched closing or opening bracket ends the span so the following text
  is scanned (conservatively preferring an aborted publication over a leaked
  host path). Credential patterns still apply everywhere, including URL query
  strings. A hit aborts publication and reports the pattern and field; nothing
  is uploaded. Row-level scanning always runs even when a whole-file scan is
  clean.

The replica API applies its existing status sanitizer again at serve time as
defense in depth.

## 10. Versioning and compatibility

- `protocol_version` covers the wire format; `format_version` covers the
  manifest shape; `schema_version` covers Gochujang's SQLite schema.
- The receiver accepts protocol/format version 1 and schema version ≤ the
  version it was built for. Higher versions are rejected with
  `unsupported_version`; the active generation is untouched.
- Additive manifest fields are ignored by a v1 receiver only if the core
  identity and checksums still validate; unknown required semantics require a
  version bump.
- The HTTP API contract is versioned at `/v1` independently; additive response
  fields are allowed, removals are not.

## 11. Implementation notes (Gochujang publisher, v1)

These notes describe the shipped implementation; they do not change the wire
format.

- Launchers: `bin/gochujang-publish` and `gochujang publish` (same surface). Useful
  flags: `--status`, `--dry-run`, `--force`, `--url`, `--token-file`,
  `--connect-addr`, `--attempts`, `--timeout`.
- Local state under `state/publish/` (0700, never published):
  `state.json` (source identity/sequence), `pending.json` plus
  `pending/<generation_id>/` (safe resume), `uploaded.json` (artifact hash
  cache), `abandoned/` (conflict inspection), and `publish.lock` (one
  publisher at a time).
- Snapshot creation uses `sqlite3.Connection.backup()` on a read-only source
  connection. The copy is sanitized, vacuumed with `secure_delete=ON`, forced to
  `journal_mode=delete`, and checked with `PRAGMA integrity_check`.
- The status export is sanitized before it enters the generation. When no
  readable export exists, the derived fallback reports only a research-scoped
  session and research-scoped counts/evidence, with `counts_scope.excluded`
  recording what was hidden. The replica API applies the existing status
  sanitizer again at serve time.
- Artifact bytes are hashed and scanned at snapshot time from the immutable
  protected blob, opened with `O_NOFOLLOW` and `fstat`-checked as a regular
  file. The public policy is re-evaluated at publication time, so a stale or
  tampered curator decision cannot widen it. Public artifacts are capped at
  2 MiB; the publisher's 100 MiB per-artifact and 1 GiB aggregate wire budgets
  remain as backstops. Hashing and denylist scanning are streamed in bounded
  chunks with overlap. The recorded `artifacts.hash`/`size` are never rewritten
  from a working file. Missing/corrupt blobs are withheld and reported locally;
  verified recovery is the only path from an original file into the store.
- Harness-owned exports are written with symlink-safe helpers: every path
  component is lstat-ed and opened with `O_NOFOLLOW`, new files use
  `O_CREAT|O_EXCL`, and atomic renames never follow a planted link. Reads also
  open non-blocking and re-check the descriptor, so a stat-to-open swap to a
  FIFO cannot hang the harness. The status export and operator feed live in
  harness-owned `state/`, not the model-visible `lab/out` workspace.
  `state/feed.md` history is read with an 8 MiB cap; an oversized feed is
  discarded on the next append instead of being read into memory. A model that
  replaces `lab/out`, `lab/in`, or `lab/in/observations.json` with a symlink
  makes the harness write fail closed instead of reading or overwriting a host
  file; symlinked harness-owned status/feed targets fail closed as well.
- The denylist is applied row by row to every published database text value,
  then to the status document, each artifact body and the canonical manifest
  (the raw database bytes are a final backstop). Matching considers the raw
  value, percent-decoded values and bounded base64 decodings. A hit aborts the
  whole publication with a precise location; nothing is uploaded. Row-level
  scanning is not skipped just because a whole-file scan is clean.
- Triggers: manual, the `gochujang-publish.timer` systemd unit (~5 minutes), and a
  best-effort detached process after a completed or interrupted `gochujang run`.
  The research loop never waits for the publisher and makes no network call on
  its hot path.
- The replicated API is the same code as the live API. Per request it reads
  `current.json` once, pins `generations/<id>`, opens the snapshot with
  `mode=ro&immutable=1`/`query_only=ON`, and reads status and artifact blobs
  from the same generation. `sync` metadata and the honesty rules in section 7
  are implemented; live mode omits `sync` and reports `mode: live`.
- Receiver-side layout, the atomically replaced `current.json` fields, error
  handling and an identity test vector are documented in
  `docs/OBSERVATORY_INTEGRATION.md`.
- Container: `Dockerfile` (python:3.14-slim, non-root, stdlib only, `/data`
  read-only). CI publishes `ghcr.io/erik-schuetze/gochujang-api` for `linux/amd64`
  on `main` with a `sha-<short>` tag; the cluster pins the reported digest.
  Current build (commit `6aec80d1e3db`):
  `ghcr.io/erik-schuetze/gochujang-api:sha-6aec80d1e3db`
  digest `sha256:5aa2bbbf10c78940acf29dcdede14292f9c1f8f9b3a4357379680c3e452df725`.
