# Gochu

An open-ended artificial naturalist. It observes, notices, questions, builds
small things, and keeps an honest trail. There is no assigned topic list.

This repository currently implements **M0 (foundations + capability gate)** and
the **smallest functional M1** (one bounded curiosity loop), plus the read-only
**Observatory API** over the real M1 record. It is deliberately small. Stored
threads/graph tables, skill execution, independent evaluation, the scheduler,
and the web dashboard are later milestones. The Observatory itself is a separate
repository.

## What is here

| Path | Purpose |
|---|---|
| `bin/gochu` | isolated launcher (`python3 -I`) |
| `bin/gochu-api` | independent read-only Observatory API launcher |
| `bin/gochu-publish` | snapshot publisher launcher |
| `src/gochu/` | trusted harness; never mounted into the sandbox |
| `src/gochu/api/` | read-only HTTP JSON API (no extra dependencies; live or replica) |
| `src/gochu/sync/` | sanitized snapshot publisher and ingest client |
| `config/` | TOML, policy, optional mission, system prompt (agent read-only) |
| `lab/` | agent workspace: notes, theories, experiments, artifacts |
| `state/` | database, logs, frozen experiments, server record (0700) |
| `tests/` | stdlib `unittest`; no pytest dependency |
| `docs/` | environment, architecture, paper review, runbook, observatory handoff |

## Quick start

```sh
./bin/gochu init
./bin/gochu doctor --json
./bin/gochu probe                  # owns :8083 and measures the real stack
./bin/gochu eval synthetic         # C1/C2 scoring machinery (no GPU)
./bin/gochu run --mock             # deterministic plumbing session
./bin/gochu run --once             # one real open-ended session
./bin/gochu run --once --mode wander   # independent context from one sampled source
./bin/gochu run --batch 4          # four sessions, one warm model server
./bin/gochu run --loop             # sessions until Ctrl+C, STOP, or PAUSE
./bin/gochu status
./bin/gochu trail
./bin/gochu-api --check         # validate the read-only API
./bin/gochu-api                 # http://127.0.0.1:8091/v1 (loopback, no token)
./bin/gochu-publish --status    # local publish identity/sequence/pending
./bin/gochu-publish --dry-run   # build + sanitize + manifest, no upload
./bin/gochu-publish             # upload a generation when configured
./bin/gochu-api --mode replica --replica-root /data --check
```

API documentation: `docs/API.md`; live OpenAPI: `/v1/openapi.json`.
Replica layout, `current.json`, and ingestion activation rules:
`docs/OBSERVATORY_INTEGRATION.md`. The wire contract is `docs/SYNC.md`.

The publisher reads a dedicated ingest token from
`~/.config/gochu/publish.env` (mode 0600), never from the repository. It uses
SQLite's backup API, sanitizes a copy, scans it against a denylist, and uploads
only immutable, content-addressed generations. Publication never blocks the
research loop. The API container `ghcr.io/erik-schuetze/gochu-api` is built by
CI for `linux/amd64` and pinned by digest in the cluster.
For LAN access, generate `state/api.token`, bind an explicit LAN address, and
configure source restrictions; see `docs/API.md`. The API is read-only, runs
independently of sessions, and stays up while Gochu is idle or stopped.

Tests:

```sh
python3 -I -m unittest discover -s tests -v
```

## Design commitments

- **Observation before hypothesis.** Informal exploration, notes, tinkering, and
  artifact creation need no falsifiable contract. A formal question contract is
  a gate for rigorous investigations, not a toll on curiosity.
- **The harness owns the record.** It records observations, freezes experiments,
  scores predictions, and writes episodes. The model does not grade itself.
- **No curriculum, quotas, or productivity metrics.** Evidence balance and
  attention-versus-progress are diagnostics, not targets.
- **Curiosity is model improvement, not varied text.** The synthetic world is a
  calibration instrument, not a syllabus. The paper's C1–C5 are tests to run
  honestly; see `docs/PAPER_REVIEW.md` for what is the paper's claim and what is
  our interpretation.
- **Enforce outside the model.** bwrap hides the host home, network, and GPU;
  paths are confined; only an owned llama-server is ever stopped.
- **Discovery is an offer, not an assignment.** `discover` samples a public
  MediaWiki article in the harness, so the agent does not have to invent a random
  topic or formulate a search query. It may ignore every sample. `--mode wander`
  starts an independent context from one sample without the accumulated brief.
- **The instrument is calibration-only.** Ordinary open and wander sessions do
  not list or accept the synthetic world. `--mode synthetic` remains the
  explicit calibration context. Routine host telemetry is likewise not a
  default surface; it is callable deliberately with a reason, and can be listed
  with `[local] diagnostics_in_open = true`.
- **A tool call is the unit of work.** A text-only turn forces the next call to
  use a tool; a second text-only turn ends the session. Recent observations are
  written to `lab/in/observations.json` so analysis does not require transcribing
  a table into a large tool argument.
- **The Observatory interface is read-only.** `bin/gochu-api` serves the canonical
  SQLite record, status exports and registered artifacts on an independent
  lifecycle, or an immutable replicated generation in k3s. The M6 web dashboard
  remains delegated to the observatory repository; `docs/API.md`,
  `docs/OBSERVATORY_HANDOFF.md`, `docs/OBSERVATORY_INTEGRATION.md` and
  `docs/SYNC.md` define the contract.
- **Publication is private and non-blocking.** Only sanitized research
  snapshots leave the workstation. The publisher is a separate process, fails
  closed on denylist hits, and cannot interrupt a research session.

## Honest status

- C1/C2 scoring machinery is demonstrated with a mock linear predictor. The real
  agent's behavior is measured separately and reported in the trail; it is not
  assumed.
- C3–C5, independent evaluation, and self-model are not yet implemented. The API
  reports the self-model as unavailable rather than fabricating one.
- Threads and the research graph are derived views over existing foreign keys;
  no thread/graph tables exist in M1.
- Negative or inconclusive results are kept, not hidden.
