# Decisions taken in M0/M1

Short ADR-style notes. Revisit when evidence contradicts them.

## D1: Informal exploration is first-class

`research_question` defaults to `kind=exploratory` and needs only text. The full
contract (scope, measurable outcome, falsification, required evidence, origin
observation) applies only to `kind=formal`. `experiment_propose` distinguishes
`exploratory` tinkering from `confirmatory` experiments; only the latter require
a pre-registered prediction. This implements the instruction not to demand a
falsifiable hypothesis for every interesting activity.

## D2: Simple prioritization first

M1 does not implement the full curiosity formula. There is no automatic question
ranker yet; the model chooses, and the harness records question origins and
outcomes. When ranking is added, start with expected-learning-progress / cost and
log every component. Do not add multiplicative terms until observed behavior
justifies them.

## D3: Predictions target computable features

Predictions are JSON targets over `observation.features` or `experiment.metrics`,
so the harness computes MAE/Brier/categorical error deterministically. Free-text
predictions are not scored. The model may still write prose in a theory; only the
declared prediction is evidence.

## D4: The synthetic world is an instrument

It uses a hidden affine map, seeded noise, and held-out actions. `gochujang eval
synthetic` demonstrates the scoring machinery with a linear predictor. This is
not evidence that the 27B agent satisfies C1/C2. The real calibration must be
reported separately, including failure.

## D5: One bounded session, not one endless transcript

Each session gets a compact restored brief (episodes, open questions, unresolved
predictions, recent theories/notes), 10 model calls hard, 24 tool calls, 30
minutes, 20K completion tokens. Reasoning traces are not resent
(`preserve_thinking=false`). The DB, not the transcript, is the memory.

## D6: Harness-generated episode when the model does not checkpoint

If a session ends without `checkpoint`, the harness writes an episode stating
that, with real counts and the end state. Omission becomes visible rather than
silently repaired.

## D7: No RLIMIT_NPROC in the sandbox prototype

RLIMIT_NPROC is per-UID system-wide; a small value breaks user-namespace creation
on a normal desktop. The prototype applies CPU-time and file-size limits. Process
count, memory, and CPU quota belong in the cgroup layer (M5).

## D8: M6 dashboard delegated, read-only

The canonical DB, schema, status exports, and operational controls stay with the
harness session. The observatory opens the DB read-only (`mode=ro`,
`query_only=ON`), reads status/feed/artifact files, and writes only its own
portfolio/source tree. See `docs/OBSERVATORY_HANDOFF.md`.

## D9: The paper is a position paper

See `docs/PAPER_REVIEW.md`. C1–C5 are the paper's commitments; the mapping to our
tables, the scoring formula, the noise classification, and the C5 origin audit
are our interpretations. The learning-progress-versus-prediction-error remark is
secondhand and unquantified; Gochu may investigate it, not assume it.

## D10: Synthetic noise is session-scoped

`SyntheticWorld` keeps its hidden truth seeded and deterministic for calibration
and tests, but `SessionRunner` reseeds the observation-noise stream from the
session id. Without this, the k-th probe of every session received the k-th
noise pair, so cross-session synthetic observations were not independent by
ordinal (observed in sessions 1–3). The noise salt is recorded in the
observation `source`.

## D11: Discovery is sampled by the harness

`discover` samples a public MediaWiki article outside the model, so the agent
does not have to invent a random topic or formulate a search query first. The
sample carries title, extract, categories, URL, license/attribution and a
provenance line. It is recorded as an external observation and may be ignored.
Sampling is on demand and never rotates topics or interrupts work. `--mode
wander` uses one sample in an independent context with no restored agenda.

## D12: A tool call is the unit of work

A text-only model turn spends budget and leaves no record. After one, the harness
forces the next call to use a tool (`tool_choice=required`) with thinking
disabled and a smaller token cap; a second text-only turn ends the session. The
fallback episode preserves the model's last few text/reasoning excerpts as
claims, so unrecorded analysis is not lost. Recent observations are also written
to `/lab/in/observations.json` so the agent does not transcribe tables into large
tool arguments.

## D13: Qwen4-35B-A3B replaces Qwen3.8-27B

**Status (2026-12-05): adopted; integration and evaluation closed.**  No further
LLM or hardware benchmark is required, and no Qwen3.8 comparison was run.  The
remaining notes are implementation and rollback detail.

The harness owns a Qwen4-35B-A3B server: Unsloth dynamic `UD-Q8_K_XL` split over
two shards (62.3 GB on disk), its separate `mtp-Qwen4-35B-A3B-Q8_0.gguf` head,
and llama.cpp b12977 (commit `1579b0254`, Vulkan on the RX 7900 XTX). Q6_K was
the initial choice; the owner selected UD-Q8_K_XL for accuracy after the
download pivot. The mmproj is not loaded: Gochu is text-only and has no image
path.

- **MTP needs the sidecar.** Qwen4's MTP head is not embedded in the target
  GGUF. `--spec-type draft-mtp` without `-md` has nothing to draft from, so
  `draft_model` is first-class config and its absence is an error when a path is
  configured.
- **MoE offload is explicit.** `--n-cpu-moe 24` keeps the first 24 of 40
  layers' expert weights in host RAM; `-ngl 99` sends everything else to the
  GPU. This is the tuning knob, not a constant: raise it on allocation failure,
  lower it while keeping 1.5-3 GiB of VRAM headroom. At 22 layers the measured
  probe headroom was only 187 MiB; 24 layers restore ~1.75 GiB headroom at 32K
  context with f16 KV.
- **Lazy embeddings.** `--load-mode mmap --lazy-mode auto` keeps the 21.8 GB
  per-layer n-gram embedding table on disk. `--no-mlock` is implicit; desktop
  RAM and gaming matter more than pinning pages.
- **Context stays 32K.** Sessions trim history to 20K tokens; 32K leaves room
  for the system prompt, tool schemas and a 4096-token completion without
  pushing experts to the CPU. Raise it only with a measured reason.
- **Effort vocabulary.** Qwen4 accepts `off|low|high|xhigh`; `medium` is
  invalid. The default is `high`, and probe efforts are config so a Qwen3.8
  rollback need not edit code.
- **Sampling differs by mode.** Thinking uses the model card's 1.0/0.95/20;
  the forced-tool recovery turn runs with thinking off and uses
  0.7/0.80/20/presence 1.5. `preserve_thinking=false` keeps older assistant
  turns from resending reasoning.
- **Fail before spawn.** Configured optional paths must exist, and model shard
  sizes are checked (`model_size_bytes` has one entry per shard). A partial
  download is a startup error, not a llama.cpp crash. A blank path means
  "unset", never `Path(".")`.

Rollback is a TOML-only change: b11856, the Qwen3.8 GGUF and size, no
`draft_model`, the Qwen3.8 Jinja template, `cache_type="q8_0"`,
`n_cpu_moe=0`, empty load/lazy modes, `reasoning_effort="medium"`,
`probe_efforts=["low","medium","xhigh"]`, sampling 0.6/0.95/20 with plain
0.6/0.95/0.0, and `start_timeout_s=180`.

## D14: One process can run a batch or loop of sessions

`gochujang run --batch N` runs N bounded sessions in one process and `--loop` runs
until Ctrl+C, `state/STOP`, or `state/PAUSE`.  The owned model server starts
once and stays warm across sessions; it is restarted if it dies between
sessions, and stopped once at the end unless `--keep-server`.  Each session is
still a fresh `SessionRunner` with its own session row, budgets, and synthetic
noise reseed, so batching changes process lifetime, not the record.

`--interval SECONDS` is optional spacing (default 0) and is checked for
STOP/PAUSE every few seconds.  The overnight shell runner keeps its own
supervision, but its old 30-minute default was spacing, not a requirement; it
can now be set to 0, and `--batch`/`--loop` are the direct way to avoid a cold
model load per session.

## D15: The calibration instrument is absent from ordinary exploration

`--mode open` and `--mode wander` now build a world registry without
`synthetic`; `world_list` does not show it and `world_observe` returns an
unknown-world error.  `--mode synthetic`, `gochujang eval synthetic` and explicit
tests retain the instrument.  Historical synthetic observations, notes,
episodes and artifacts remain in the record and remain retrievable with
`memory_search`; nothing is deleted.  What changes is that ordinary exploration
cannot stumble into a live probe surface.  This follows session
`S-b631bf683e31a444`, whose `config_json.context.synthetic_visible` was already
`false` while `world_list` still returned `synthetic` first; the model read its
old "thread closed" note and then re-probed the closed thread.

Routine host telemetry (`cpu_freq`, `loadavg`, `meminfo`, `gpu`, `processes`,
`disk`, `entropy`, `time_probe`) is also absent from the default `local`
surface.  It remains callable deliberately with a brief `params.reason`, and
`[local] diagnostics_in_open = true` restores the full listing for an
operational or genuine-investigation session.  `lab_tree` stays available:
it is lab inventory, not host telemetry.  This is an environmental change, not
a topic ban; the prompt now also treats reading, construction, mathematics,
history and qualitative questions as equally legitimate.

## D16: Non-thinking requests must send the model's explicit effort level

Session `S-04206a882143dc85` failed with HTTP 500:
`Conflicting thinking settings: enable_thinking=false with reasoning_effort=high`.
A server launched with `--reasoning-effort high` keeps that default in the
Qwen4 template even when a request sets `enable_thinking=false`.  The forced
tool-recovery turn does exactly that.  `[model] non_thinking_effort = "off"`
is now sent whenever thinking is disabled for Qwen4; Qwen3.8 sets it blank
because its template has no `off` level and ignores effort when thinking is
off.  The value is model configuration, not a code constant, so a rollback
does not require a code edit.

## D17: Evaluation is closed; check scope should match the change

Qwen4 selection is settled.  Follow-up work should not rerun model or hardware
benchmarks, and should not run the full `unittest discover` suite merely as a
ritual.  A docs-only or narrowly scoped follow-up may run its targeted tests (or
none); the full suite is for changes with broad code-path blast radius.  This is
a delivery preference, not a claim that tests or measurements are unimportant:
when a change can break a tested path, test that path.

## D18: Free mode is a separate minimal context

`--mode free` exists to observe the local model without Gochu's assigned
identity, purpose, accumulated brief, research tools, forced activity, or
checkpoint obligation.  It is a distinct mode, not a shorter open prompt.

- **Prompt and start.** The system prompt is `config/prompts/free.md` plus the
  enforced `config/PROHIBITED.md` boundaries.  `session.initial_prompt`,
  material from `config/mission.md`, restored episodes/questions/notes/
  observations/artifacts, and the observation export are all absent.  The
  user message contains only environment, model, limits, and how to stop.
- **Tools.** Only `fs_read`, `fs_write`, `fs_list`, `python_run`, `shell_run`,
  `web_search`, `web_fetch`, `discover`, `remember`, `list_memories`,
  `edit_memory`, `forget_memory`, `wonder`, and `finish` are advertised
  (`FREE_TOOL_NAMES`) and dispatch rejects every other name.  The memory tools
  and `wonder` are optional neutral helpers (see D22), not obligations.
  Research-record, experiment, formal-memory, artifact-registration, checkpoint,
  and world-inspection tools are absent.  The sandbox, web policy, write quotas,
  and budgets remain.
- **Stopping is a normal outcome.** No reserved final turn, no token reserve
  for finalization, no forced tool call after prose, and no budget nudge
  toward a checkpoint.  A reply without a tool call or a `finish` call ends the session
  as `finished`.  The harness still records every model turn/tool step and
  writes an episode via `record_free_session` (title `Free session: ...`, tag
  `free-session`) with real counts, action digest, and recent model text.
- **Continuity is file-based only.** `/lab` persists across sessions and the
  model may inspect it, but no prior summary is injected.  Free-mode episodes,
  observations, questions, notes, and artifacts are excluded from open/wander
  continuity briefs and observation exports via `exclude_modes=("free",)`.
  They remain ordinary rows in SQLite/API with `mode="free"` and no schema
  change; the Observatory can show them without an API redeploy.
- **Why.** The observed RNG/memory-latency loop was a natural consequence of
  the restored brief re-anchoring unresolved failed experiments, forced tool
  activity and finalization, and research/experiment tools in a sandbox with
  few other surfaces.  Shortening the prompt alone would not have removed
  those pulls.  Free mode ablates them together; open/wander/synthetic behavior
  is unchanged for comparison.


## D19: Project renamed to Gochujang; the pet remains Gochu

The project, harness, binaries, configuration, API, observatory, images and
cluster resources are named **Gochujang**; the artificial naturalist itself is
still **Gochu**.

- **Code and local runtime.** Python package `gochujang`, CLI `bin/gochujang`,
  `bin/gochujang-api`, `bin/gochujang-publish`, `config/gochujang.toml`,
  `state/gochujang.db`, environment prefix `GOCHUJANG_`, config path
  `~/.config/gochujang/`, systemd templates `deploy/gochujang-*.service|timer`,
  overnight script `scripts/gochujang-overnight.sh`, and workflow
  `gochujang-api-image.yml`.
- **API and sync contract (clean cutover).** The project payload key in
  `/v1/health` and `/v1/current` is `gochujang`; the sync-size header is
  `X-Gochujang-Size`; snapshot paths use `snapshot/gochujang.db`. The SQLite
  schema is unchanged. Existing databases/snapshots are not read in place:
  rename or migrate `state/gochu.db` to `state/gochujang.db` and rebuild the
  publisher/receiver/API/observatory images before applying the cleaned cutover.
- **Observatory and cluster.** Go module package `internal/gochujang`, command
  `cmd/gochujang-ingest`, images `ghcr.io/erik-schuetze/gochujang-api` and
  `ghcr.io/erik-schuetze/gochujang-ingest`; namespace, Services, Deployments,
  ConfigMaps, Secrets, PVCs and Caddy vhosts are `gochujang*`; DNS records are
  `gochujang` and `gochujang-ingest` under `erik-schuetze.dev`.
- **Agent identity.** `config/prompts/system.md` and the embedded open-mode
  template still say `You are GOCHU`; prose about the pet/agent's observations,
  state, workshop, journal and behaviour keeps the name Gochu. Project,
  software, API, harness and deployment references use Gochujang.

## D20: Presentation titles are post-session metadata; sandbox artifacts auto-register

The Observatory needs human-readable session headings without giving Gochu a
signal that it is being watched.  Two presentation gaps are handled in the
harness and observatory, not in the model's context:

- **Post-session titles.** Between research sessions, `session_titles` asks the
  already-running local model (the same isolated, tool-free curator used for
  artifacts) for one short title from a bounded, untrusted-delimited record of
  the finished session: notes, questions, experiments, artifacts, tool calls
  and reasoning excerpts.  Running, paused, mock and synthetic sessions are
  skipped.  The title and model name are stored in `sessions.config_json`
  (`curated_title`, `curated_title_at`, `curated_title_model`), leaving the
  research record and SQLite schema unchanged.  A malformed, mismatched or
  unavailable response leaves the session untitled for a later retry.
  `gochujang titles` backfills finished sessions.  Nothing about this process
  is added to Gochu's prompt, tools, memory or environment.
- **Human Observatory headings.** The observatory prefers `curated_title`,
  then the newest model-authored episode title, then a plain status fallback
  such as `Free session in progress`.  Raw session ids move to secondary
  metadata.  The home page also carries a short description of Gochujang and
  Gochu without an em dash.
- **Durable sandbox outputs.** Free mode deliberately lacks
  `artifact_register`, but plots, data files, and experiment scripts are
  commonly written by Python or shell scripts.  `python_run` and `shell_run`
  compare the `/lab/artifacts` and `/lab/experiments` trees against a pre-run
  snapshot and auto-register every new or changed regular file with the
  protected content-addressed store, source `python_run`/`shell_run`, and its
  detected media type.  `fs_write` auto-registers into the same durable
  directories.  The same write budgets, symlink refusal and mock-session scope
  rules apply; at most 100 files are registered per run.  Image artifacts remain
  eligible under the deterministic publication policy and render through the
  Observatory image view; the API no longer appends a charset parameter to
  binary image types.

## D21: Gochu's workspace is `/`, not `/lab`

The model-facing workspace root is now plain `/`: prompts, tool schemas, tool
results, briefs, `workspace_tree`, and sandbox paths all use `/notes`,
`/artifacts`, `/experiments`, `/out`, `/in`, and so on. The host directory
`lab/` remains the internal storage location for compatibility with existing
artifacts, snapshots and API metadata; model-facing paths are translated at the
tool boundary (`lab/...` in records, `/...` to the agent). `/lab/...` is still
accepted as a quiet compatibility alias in path inputs.

The sandbox binds the workspace at `/` and overlays the read-only system mounts
and tmpfs mountpoints on reserved top-level names (`usr`, `bin`, `lib`, `lib64`,
`etc`, `proc`, `dev`, `tmp`, `home`, `run`, `root`). Those names are hidden from
`fs_list` and the workspace tree, rejected by host file tools, and pre-created
by `Paths.ensure()` so they never count as model-created entries. Experiments
mount the workspace read-only at `/input`; the private compute probe remains at
`/gochujang-code`.

## D22: Optional free-mode memories, open questions, and `/experiments` artifacts

Free mode keeps its neutral, unassigned surface while allowing continuity and
reflection that the model may choose for itself:

- **Optional tools, not obligations.** `FREE_ONLY_TOOL_NAMES` adds `remember`,
  `list_memories`, `edit_memory`, `forget_memory`, and `wonder` to
  `FREE_TOOL_NAMES`. The prompt presents them as ordinary optional tools and
  says nothing has to be remembered or recorded. They are excluded from the
  default open/wander/synthetic schema list, and dispatch rejects them outside
  `mode="free"`. No formal hypothesis, evidence, prediction, experiment, or
  checkpoint tool is added.
- **Memories are free-scoped Notes rows.** `remember` calls the existing
  `add_note`; `list_memories` lists Notes whose session has `mode="free"`;
  `edit_memory` updates text and replaces the `notes_fts` entry; `forget_memory`
  hard-deletes both the Note row and its FTS entry (no tombstone). Store methods
  take a `session_mode` scope, so free tools never expose or mutate open-mode
  research Notes or unscoped harness Notes. Notes remain visible in the existing
  API and Observatory Notes views, and no schema migration is needed.
- **Open questions use the existing Question table.** `wonder` calls
  `add_question` with `kind="exploratory"` and the default open status, so it
  appears in existing Observatory Questions/Investigations views without formal
  fields. It returns the question id.
- **`/experiments` joins `/artifacts` as a durable directory.** Writes through
  `fs_write`, `python_run`, and `shell_run` to either directory auto-register
  with the existing content-addressed store, budgets, symlink protections and
  mock-scope rules, and `artifact_inventory` scans both. Open-mode
  `experiment_propose`/`experiment_run` flows register their own artifacts;
  tests guard against double registration.
