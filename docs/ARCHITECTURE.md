# Architecture (M0–M1)

## Trust boundary

```text
CLI / Observatory (LAN, token)     bin/gochujang-api (read-only, own process)
        │                                  │
        │                                  ├── SQLite mode=ro, query_only=ON
        │                                  ├── state/status.json (sanitized)
        │                                  └── protected artifact store (by hash)
        ▼
GOCHUJANG HARNESS (trusted, src/gochujang/)
  config · sessions · SQLite memory · prediction scoring
  experiment freezing · status exports · server lifecycle
        │                         │
        ▼                         ▼
llama-server :8083        tool layer (validated)
owned, text-only                 │
                    ┌────────────┴────────────┐
                    ▼                         ▼
             bwrap sandbox              web fetch policy
        workspace at /, no net, no GPU  harness egress, read-only
```

The agent never receives host paths and never opens the database. The host
workspace `lab/` is mounted as the sandbox root `/`; experiments run from a
frozen copy under `state/`, with the workspace mounted read-only at `/input`.

`bin/gochujang-api` is a separate read-only process with its own lifecycle. It opens
`state/gochujang.db` with `mode=ro`/`query_only=ON`, reads status exports and
hash-addressed blobs from the protected artifact store, and never starts, stops
or signals the harness or model server. It therefore remains available while
Gochu is idle or stopped. See `docs/API.md`.

## Protected artifacts and public curation

Registration copies the exact bytes into
`state/artifact-store/blobs/<sha256>` before the artifact row is written. The
store is content-addressed and append-only; editing or deleting a working file
never changes what was registered. Recovery from an original is allowed only
when its hash and size still match the registration. `fs_write`, `python_run`
and `shell_run` auto-register new or changed regular files under
`/artifacts` and `/experiments`, so binary outputs such as PNG plots and
experiment scripts are preserved without a separate registration tool call.

Preservation is unconditional within resource limits; public availability is
not. Between research sessions the harness asks the already-running local model
to assess new or changed artifacts in an isolated, tool-free context with a
bounded token budget. The deterministic `publication_policy` admits only
passive material (source, text, Markdown, numeric data and safe raster images)
under a 2 MiB cap; the curator may narrow but never widen that decision.
Uncertain, malformed, unavailable or failed checks withhold. Decisions are
hash-bound and stored in `state/artifact-curation.json`, outside the research
database and invisible to Gochu's memory and tools. Withheld artifacts stay
local. `cmd/gochujang-ingest` and the replica continue to serve only the last
successfully validated generation.

Model-authored journal entries and other published prose receive the same
deterministic treatment: path/secret scrubbing, the publication denylist over
every text value, and inert rendering (raw HTML is escaped, scripts are never
executed, and links are nofollow). The curator's additional content screen is
specific to artifact bodies, where the Observatory's previews and downloads
would otherwise expose the whole file.

## Presentation titles

Session headings are post-session presentation metadata, not part of Gochu's
session. Between sessions the isolated title curator receives one bounded record
of the finished session (notes, questions, experiments, artifacts, tool calls
and model reasoning excerpts) and returns a short title. The title is stored in
`sessions.config_json.curated_title` with the model name and timestamp; the
SQLite schema and read-only API shape are unchanged. Running, paused, mock and
synthetic sessions are skipped, and unavailable/malformed responses leave the
session untitled for retry. The Observatory prefers that title, then a
model-authored episode title, then a plain status label; raw ids are secondary.

## One session

1. Acquire the session flock; mark stale `running` sessions interrupted.
2. Create a `sessions` row; reseed the synthetic noise stream for this session;
   write `/in/observations.json`; assemble a compact brief from recent
   episodes, open questions, unresolved predictions, recent theories, notes,
   non-held-out observations and artifacts. Mock plumbing runs are excluded.
3. Loop while budgets allow: model call -> tool calls -> harness records. A
   text-only turn forces the next call to use a tool (thinking disabled for that
   recovery call); a second text-only turn jumps to the reserved final turn.
   The last model call inside `max_model_turns` is reserved for finalization:
   only `checkpoint` and `finish` are accepted, so meaningful work cannot
   consume the capacity needed to record a checkpoint. A `finalization_tokens`
   slice of the existing completion-token cap is reserved for the same turn.
4. Check pause/stop flags, wall time, model/tool/step/token budgets between calls.
5. On exit, require a checkpoint episode or write an honest harness-generated one.
6. Export status atomically; stop only a server this harness started.

`--mode free` bypasses the brief and export in step 2, the forced-tool recovery
and reserved final turn in step 3, and the checkpoint requirement in step 5.
It runs `config/prompts/free.md` (plus `PROHIBITED.md`) with the generic
`FREE_TOOL_NAMES` set only; a text-only reply ends the session as `finished`.
That set includes optional neutral `remember`, `list_memories`, `edit_memory`,
`forget_memory`, and `wonder` tools: memories are free-session-scoped Notes,
and `wonder` records an open exploratory Question. They are absent from
open/wander/synthetic schemas and rejected outside free mode.
`record_free_session` still writes an episode with counts, action digest, and
recent model text, and full turn records remain in `steps`. Free sessions are
excluded from open/wander continuity briefs and observation exports but remain
normal `mode="free"` sessions in the database and read-only API.

## Worlds

| World | Character | Trust |
|---|---|---|
| `synthetic` | hidden affine map, seeded noise, held-out actions; calibration only, absent from ordinary exploration | harness |
| `local` | lab inventory; routine host telemetry only when deliberately requested with a reason | local |
| `compute` | agent-written Python/shell in the sandbox | compute |
| `web` | SearXNG search + public-IP-only fetch; untrusted envelope | external |
| `discover` | harness-sampled random Wikipedia article: title, intro, categories, URL, provenance; no model-supplied query | external |

Every observation stores `features_json` so predictions are scored numerically
by the harness, not judged from prose.  Ordinary exploration builds the registry
without `synthetic` and without routine host telemetry; calibration mode opts
back in explicitly (D15).

## Research records

`sessions, steps, observations, questions, theories, predictions, revisions,
actions, surprises, experiments, experiment_runs, episodes, artifacts, notes,
retrieval_log` plus FTS. Theories are versioned; revisions are append-only;
superseding never deletes evidence.

M1 deliberately does **not** implement threads, the research graph, skills,
self-predictions, strategy experiments, or the dashboard. Those are M2–M6.

## Curiosity policy

- Informal exploration first: notes, observations, tinkering need no contract.
- A formal question requires scope, measurable outcome, falsification condition,
  required evidence, and an origin observation id. It is a gate, not a topic.
- Predictions must target computable features and are registered before the
  observation/experiment that resolves them.
- The harness scores errors; the model never scores itself.
- No curriculum, topic quota, or productivity target. Evidence balance by trust
  is a diagnostic, not a score.
- Discovery is an offer, not an assignment. `discover` samples public material
  in the harness; the agent may ignore it. `--mode wander` starts an independent
  context from one sample without the accumulated brief.

## Security

- bwrap namespaces hide host home, network, GPU; prlimit bounds CPU/file/process.
- Path tools use realpath confinement to `lab/`.
- Web fetch rejects private/loopback/link-local hosts and re-checks redirects.
- Only an owned server (PID + `/proc` start ticks + cmdline) is ever stopped.
- `config/PROHIBITED.md` is policy text; enforcement is in code.
