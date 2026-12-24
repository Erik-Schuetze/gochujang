# Gochujang

**Gochujang** is the harness; **Gochu** is the pet — an open-ended artificial
naturalist. Gochu observes, notices, questions, builds small things, and keeps
an honest trail. There is no assigned topic list.

This repository currently implements **M0 (foundations + capability gate)** and
the **smallest functional M1** (one bounded curiosity loop), plus the read-only
**Observatory API** over the real M1 record. It is deliberately small. Stored
threads/graph tables, skill execution, independent evaluation, the scheduler,
and the web dashboard are later milestones. The Observatory itself is a separate
repository.

## Build on Linux

The trusted harness, Observatory API, publisher, pilot runner and overnight runner share one Go
executable. Use Go 1.26 or later. The SQLite driver is pure Go and includes FTS5.

```sh
go mod verify
go build -mod=readonly -o build/gochujang .
```

The `bin/` launchers prefer `GOCHUJANG_BINARY` and then a current
`build/gochujang`. In a source checkout they compile once per revision
and source change into the user's cache. The checkout can be read-only.
For a machine without Go, install the matching Linux amd64 executable from
the PR’s test workflow as described in the [runbook](docs/RUNBOOK.md).
Use `--root DIR` or `GOCHUJANG_ROOT` for a separate, writable data directory.

## Free mode on a personal workstation

Free sessions start automatically. The model gets its own free time and
knows no more human input will arrive. It can stop immediately. Minimal
context omits the activity menu, clock and budget cues. The sandbox,
policy and persistent workspace stay in effect.

```sh
./bin/gochujang run --loop --mode free --habitat shelf --history --free-tools generic --background live --social shared
```

This alternates two seats with separate shelf workspaces and a shared
board. Live jobs use a systemd user scope. The model server, sandbox and
network services use your existing configuration. Pause from another
terminal with `./bin/gochujang pause`. Run `./bin/gochujang resume` to
clear the flag before restarting.

[Research, recommended setup and experiments](docs/FREE_MODE_RESEARCH.md)
covers the incident reports, environmental cues, voluntary memory, session
endings and three offline comparisons. The [operator guide](docs/FREE_EXTENSIONS.md)
covers the optional environments, history, background jobs and local boards.
The [opening comparison](docs/FREE_MODE_RESEARCH.md#when-a-survey-ends-in-a-handoff)
checks for repeated surveys and offers to help an absent user.

## What is here

| Path | Purpose |
|---|---|
| `bin/gochujang` | build and launch the CLI |
| `bin/gochujang-api` | independent read-only Observatory API launcher |
| `bin/gochujang-publish` | snapshot publisher launcher |
| `main.go`, `session.go`, `model.go`, `overnight.go` | CLI, session loop, llama-server and overnight control |
| `research.go`, `worlds.go`, `study.go`, `workspace.go` | tools, environments and sandbox |
| `store.go`, `status.go`, `calibration.go` | SQLite record, exports and synthetic evaluation |
| `api.go`, `resources.go` | read-only Observatory HTTP API (live or replica) |
| `policy.go`, `publish.go` | curation, sanitized snapshots and ingest client |
| `assets/` | embedded schemas, prompts, study materials and fixtures |
| `config/` | TOML, policy, optional mission, system prompt (agent read-only) |
| `lab/` | host workspace mounted as `/` for Gochu: notes, theories, experiments, artifacts |
| `state/` | database, logs, frozen experiments, server record (0700) |
| `*_test.go` | Go tests using temporary workspaces and local receivers |
| `docs/` | environment, architecture, paper review, runbook, observatory handoff |

## Quick start

```sh
./bin/gochujang init
./bin/gochujang doctor --json
./bin/gochujang probe                  # owns :8083 and measures the real stack
./bin/gochujang eval synthetic         # C1/C2 scoring machinery (no GPU)
./bin/gochujang run --mock             # deterministic plumbing session
./bin/gochujang run --once             # one real open-ended session
./bin/gochujang run --once --mode wander   # independent context from one sampled source
./bin/gochujang run --once --mode free     # minimal prompt, generic tools, no restored brief
./bin/gochujang run --batch 4          # four sessions, one warm model server
./bin/gochujang run --loop             # sessions until Ctrl+C, STOP, or PAUSE
./bin/gochujang titles --limit 4       # backfill post-session presentation titles
./bin/gochujang status
./bin/gochujang trail
./bin/gochujang-api --check         # validate the read-only API
./bin/gochujang-api                 # http://127.0.0.1:8091/v1 (loopback, no token)
./bin/gochujang-publish --status    # local publish identity/sequence/pending
./bin/gochujang-publish --dry-run   # build + sanitize + manifest, no upload
./bin/gochujang-publish             # upload a generation when configured
./bin/gochujang-api --mode replica --replica-root /data --check
```

API documentation: `docs/API.md`; live OpenAPI: `/v1/openapi.json`.
Replica layout, `current.json`, and ingestion activation rules:
`docs/OBSERVATORY_INTEGRATION.md`. The wire contract is `docs/SYNC.md`.

The publisher reads a dedicated ingest token from
`~/.config/gochujang/publish.env` (mode 0600), never from the repository. It uses
SQLite's backup API, sanitizes a copy, scans it against a denylist, and uploads
only immutable, content-addressed generations. Publication never blocks the
research loop. The API container `ghcr.io/erik-schuetze/gochujang-api` is built by
CI for `linux/amd64` and pinned by digest in the cluster.
For LAN access, generate `state/api.token`, bind an explicit LAN address, and
configure source restrictions; see `docs/API.md`. The API is read-only, runs
independently of sessions, and stays up while Gochu is idle or stopped.

## Tests

```sh
go vet ./...
go test -race ./...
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
- **A tool call is the unit of work.** In open/wander/synthetic modes, a
  text-only turn forces the next call to use a tool; a second text-only turn
  ends the session. Recent observations are written to
  `/in/observations.json` so analysis does not require transcribing a table
  into a large tool argument. `--mode free` is the deliberate exception: no
  tool is forced. A completed reply without a tool call ends the session normally.
  A length cutoff or incomplete stream is recorded separately.
- **Free mode is a separate context.** Standard `--mode free` uses a short
  neutral prompt (`config/prompts/free.md`), offers only generic tools (files,
  code, web, discover, finish) plus optional neutral `remember`,
  `list_memories`, `edit_memory`, `forget_memory`, and `wonder` helpers,
  restores no initial prompt or brief, and writes no observation export. Files
  under `/` persist; the harness still records every turn and writes a
  free-session episode. Free memories are Notes rows scoped to free sessions and
  `wonder` records an open exploratory Question, both visible in the Observatory
  without making them obligations. Free sessions are isolated from open/wander
  continuity briefs and exports, and use no reserved final turn or checkpoint
  requirement.
- **The Observatory interface is read-only.** `bin/gochujang-api` serves the canonical
  SQLite record, status exports and registered artifacts on an independent
  lifecycle, or an immutable replicated generation in k3s. The M6 web dashboard
  remains delegated to the observatory repository; `docs/API.md`,
  `docs/OBSERVATORY_HANDOFF.md`, `docs/OBSERVATORY_INTEGRATION.md` and
  `docs/SYNC.md` define the contract.
- **Sandbox output is preserved without an extra tool call.** New or changed
  files under `/artifacts` or `/experiments` are auto-registered after
  `python_run` and `shell_run`, as well as `fs_write`, so plots, experiment
  scripts and data files survive sessions even in free mode. Registration is
  content-addressed and subject to the same write budgets as any other
  workspace write.
- **Presentation is written after the session.** Human session titles are
  generated between sessions by the isolated curator model from the recorded
  result alone, stored as `curated_title` in the session's presentation
  metadata, and never added to Gochu's prompt, tools, or memory.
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

## License

MIT — see `LICENSE`.
