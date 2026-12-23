# Observatory integration handoff (receiving side)

This is the concise handoff for the cluster-side ingestion service and the
replicated API deployment. The normative wire contract is `docs/SYNC.md`; this
document records what the Gochujang implementation actually sends and consumes.

## Trust boundary

- The workstation initiates every connection. The cluster never connects into
  the private LAN.
- The workstation SQLite database is canonical and writable. The publisher
  uploads only sanitized, immutable generations.
- The replicated API is read-only. It does not run Gochu, the model, or a
  research daemon and never writes the research volume.

## Publisher credential file

On the workstation, outside the repository:

```text
~/.config/gochujang/publish.env   (mode 0600)
GOCHUJANG_PUBLISH_URL=https://gochujang-ingest.erik-schuetze.dev/v1/ingest
GOCHUJANG_PUBLISH_CONNECT_ADDR=192.0.2.90:443
GOCHUJANG_INGEST_TOKEN=<64-char dedicated ingest token>
```

`GOCHUJANG_PUBLISH_TOKEN` is accepted as an alias for `GOCHUJANG_INGEST_TOKEN`.
`GOCHUJANG_PUBLISH_CONNECT_ADDR` is optional; when set, only the TCP destination
changes. SNI, the HTTP `Host` header and certificate verification still use the
hostname in `GOCHUJANG_PUBLISH_URL`. TLS verification is never disabled.

The read API token (`GOCHUJANG_API_TOKEN`) is separate and is not accepted by the
ingestion endpoint.

## Publisher -> ingestion endpoints

Base URL: `https://gochujang-ingest.erik-schuetze.dev/v1/ingest`.
Every request carries `Authorization: Bearer <ingest-token>`.

| Method | Path | Body | Used for |
|---|---|---|---|
| POST | `/generations` | full manifest JSON | create/resume a pending generation |
| GET | `/generations/{id}` | — | resume: state, present blobs, missing artifacts |
| PUT | `/artifacts/{sha256}` | raw bytes | content-addressed artifact blob |
| PUT | `/generations/{id}/snapshot` | raw SQLite bytes | snapshot |
| PUT | `/generations/{id}/status` | JSON status export | status |
| POST | `/generations/{id}/commit` | empty | validate and activate |
| GET | `/health`, `/status` | — | readiness/introspection |

The publisher relies on these fields in the `POST /generations` and
`GET /generations/{id}` responses:

```json
{
  "generation_id": "g-0000000001-...",
  "state": "pending|receiving|validated|active|failed",
  "sequence": 1,
  "duplicate": false,
  "snapshot_present": false,
  "status_present": false,
  "missing_artifacts": ["<sha256>"],
  "existing_artifacts": ["<sha256>"],
  "last_error": null
}
```

`missing_artifacts` and `existing_artifacts` drive deduplication: an artifact in
`existing_artifacts` is not re-uploaded. Replaying the same manifest is
idempotent and returns the same pending progress.

## Manifest identity (v1 wire format, schema v2)

- Canonical JSON: UTF-8, sorted keys, separators `,`/`:`, no whitespace, no
  trailing newline, `ensure_ascii=false`.
- `manifest_sha256` is SHA-256 over the canonical manifest core (all fields
  except `generation_id` and `manifest_sha256`).
- `generation_id = g-<sequence zero-padded to 10>-<first 16 hex of
  manifest_sha256>`.
- Timestamps are RFC 3339 UTC `YYYY-MM-DDTHH:MM:SSZ`.
- Snapshot is `journal_mode=delete`, `integrity=ok`.
- `schema_version` equals `max(schema_migrations.version)` in the snapshot.

### Receiver identity test vector

Given the core below, a v1 receiver must compute exactly:

```text
manifest_sha256 = 9c75c835201d5c0211e45764ce1f0fb45e21239cf44308e325170c55059339d7
generation_id   = g-0000000007-9c75c835201d5c02
```

```json
{"artifacts":[],"counts":{"artifacts":0,"episodes":0,"experiment_runs":0,"experiments":0,"notes":0,"observation_sources":0,"observations":0,"predictions":0,"question_events":0,"questions":0,"retrieval_log":0,"sessions":0,"steps":0,"theories":0},"created_at":"2026-12-03T00:00:00Z","format":"gochujang-research-snapshot","format_version":1,"protocol_version":1,"sanitization":{"rules":["drop-session-pid","strip-model-host-port","redact-absolute-paths"],"version":1},"schema_version":2,"sequence":7,"snapshot":{"integrity":"ok","journal_mode":"delete","path":"snapshot/gochujang.db","sha256":"0000000000000000000000000000000000000000000000000000000000000000","size":0},"source_id":"src-0123456789abcdef0123456789abcdef","source_version":"0.1.0","status":{"generated_at":"2026-12-03T00:00:00Z","path":"status/status.json","sha256":"1111111111111111111111111111111111111111111111111111111111111111","size":0,"stale_after_seconds":900,"state":"idle"},"validation":{"foreign_key_tables":["observation_sources","question_events"],"foreign_keys":"ok","integrity":"ok"}}
```

This vector pins the canonical algorithm, not a particular database. Counts and
`validation` are part of the sealed core, so a receiver must include them when
recomputing the identity.

## Error codes and retry safety

| Code | Publisher behavior |
|---|---|
| 400 malformed request/manifest | report, keep pending for inspection |
| 401 invalid token | report, keep pending |
| 404 unknown generation | recreate via `POST /generations` |
| 409 `stale_generation` | reconcile local sequence, abandon pending, next trigger starts higher |
| 409 `source_mismatch` | stop; a human must resolve; pending kept |
| 409 `sequence_conflict` | reconcile sequence, abandon pending |
| 413 too large | report, keep pending |
| 422 checksum/schema/integrity/count/foreign-key | report, keep pending; never activates |
| 429 / 503 | retried with bounded exponential backoff and jitter |
| redirect (3xx) | error; redirects are never followed |

Every request is idempotent by `(generation_id, sha256)`; replay after an
ambiguous timeout is safe. Uploads are whole-file; a partial file is never valid.

## Atomic activation expectations

On `commit`, in order:

1. Verify the manifest envelope and identity.
2. Verify snapshot/status sizes and SHA-256 and every non-missing artifact blob.
3. Open the staged SQLite read-only: `integrity_check = ok`, required tables
   (including `observation_sources` and `question_events`),
   `max(schema_migrations.version) = schema_version`, row counts match,
   `PRAGMA foreign_key_check` returns no rows.
4. Reject symlinks, non-regular files, or paths escaping the staging directory.
5. Atomically `rename` the validated staging directory to
   `generations/<generation_id>/`, then write `current.json` with
   `temp -> fsync -> rename -> fsync directory`.
6. Apply retention (active + 4 predecessors). A failed commit never modifies
   `current.json` or the active generation.

## Replica data root

The replicated API reads `/data` (configurable) in this layout:

```text
/data/current.json
/data/generations/<generation_id>/manifest.json
/data/generations/<generation_id>/snapshot/gochujang.db
/data/generations/<generation_id>/status/status.json
/data/artifacts/<sha256>
```

`current.json` is receiver-written and must be replaced atomically. The replica
API consumes these fields (extra fields are ignored):

```json
{
  "generation_id": "g-0000000001-...",
  "sequence": 1,
  "source_id": "src-...",
  "schema_version": 2,
  "snapshot_created_at": "2026-12-03T18:30:00Z",
  "received_at": "2026-12-03T18:31:02Z",
  "activated_at": "2026-12-03T18:31:02Z",
  "artifact_count": 0
}
```

- `received_at` (or `activated_at`) drives `sync.age_seconds` and
  `sync.stale` (default threshold 1800 s).
- `manifest.json` is preferred for `source_id`, `sequence`, `schema_version`,
  `created_at` and `counts.artifacts`; `current.json` is the fallback.
- A pinned generation directory must remain readable for the lifetime of an
  in-flight request. Retention must retain enough predecessors.

The replica API opens the snapshot with `mode=ro&immutable=1` and
`PRAGMA query_only=ON`. It never writes `/data`.

Artifacts are resolved by content hash only:
`artifacts.id -> database hash -> /data/artifacts/<sha256>`. The recorded
`path` is metadata and is never used for filesystem access. Blob names must
match `^[a-f0-9]{64}$`. Only artifacts that passed the deterministic publication
policy and an eligible, hash-bound curator decision appear in the snapshot;
withheld artifacts remain on the workstation. Manifest entries may carry
`status` and `reason` when an admitted artifact's bytes are missing or corrupt,
and the replica API forwards them as `file.status`/`file.reason` so the
Observatory can explain a metadata-only record.

## Replicated API additions

Existing endpoints and fields are unchanged. In replica mode:

- `/v1/health`, `/v1/status`, `/v1/current` include `"mode": "replica"` and a
  `sync` object; `/v1/sync` returns it standalone.
- `gochujang.reachability` is `"unknown"`; the replica never claims Gochu is
  currently running.
- A stale status export or an active-state export sets `gochujang.state` to
  `"unknown"` and exposes `last_reported_state`/`last_reported_at`.
- `session.current` is `false`.
- `sync.stale` is about replication age; `status_export.stale` keeps its
  existing meaning.
- `/v1/status` and `/v1/current` expose `freshness` (data age/generation) and
  `agent_activity` (`determinable: false`, `session_current: false` in replica)
  as separate signals. A fresh generation must not be presented as a live agent.

Live mode keeps its original behavior; `/v1/sync` there returns
`"mode": "live"` and `"available": false`.

## Schema v2 data served by the replica

The sanitized snapshot carries the new provenance and lifecycle tables and
columns verbatim, so the replicated API returns the same shapes as live mode:

- observation `requested_url`/`final_url`/`retrieved_at`/`http_status`/
  `content_type`/`raw_sha256`/`provenance` and structured `sources`;
- question `latest_conclusion`, `conclusions`, `status_history` and
  `lifecycle_events`, including in `/v1/questions/{id}/thread`;
- prediction resolution provenance and experiment/preregistration linkage;
- artifact `content_type`, `step_id`, `source`;
- session `prompt_sha256`, `config_sha256`, `git_commit`, and sanitized
  `server`/`overrides`;
- `GET /v1/sources` aggregation of domains, sources, engines, cache hits and
  PDF counts.

Research defaults also apply to the replica: mock sessions and synthetic-world
observations are excluded from ordinary lists and aggregates unless
`include_mock`, `include_synthetic` or `raw=true` is passed. Detail endpoints by
id remain archival. Source and fetch counts describe retrieval activity and
must not be presented as editorial importance. Filtering happens at query time;
the sanitized snapshot itself keeps historical rows unchanged.

## Container

- Image: `ghcr.io/erik-schuetze/gochujang-api` (private, linux/amd64), pinned by
  digest in the cluster manifests. The digest is reported by CI on every main
  push. Current build (commit `6aec80d1e3db`):
  `ghcr.io/erik-schuetze/gochujang-api:sha-6aec80d1e3db`
  digest `sha256:5aa2bbbf10c78940acf29dcdede14292f9c1f8f9b3a4357379680c3e452df725`.
- Non-root, stdlib only, read-only root filesystem, `/data` read-only,
  `/tmp` writable.
- Default command:
  `--mode replica --replica-root /data --host 0.0.0.0 --port 8091`.
- Required secret: `GOCHUJANG_API_TOKEN` (the observatory read token) because the
  pod binds a non-loopback address. Optional:
  `GOCHUJANG_SYNC_STALE_SECONDS`, `GOCHUJANG_API_STATUS_STALE_SECONDS`.
- Readiness/liveness: `GET /v1/health` with the bearer token. A missing
  `current.json` returns 503 with a complete health body, which keeps the pod
  not-ready but alive.
