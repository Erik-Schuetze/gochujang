# Intervention log

Chronological record of deliberate environmental or runtime changes made between
research sessions.  This is not a research record; it is the operator's account
of what was changed and what was observed afterwards.  The canonical database
remains the authority for what Gochu did.

## 2026-12-05 — calibration instrument and host telemetry removed from ordinary exploration

**Observed before the change.**  Session `S-b631bf683e31a444` (Qwen4-35B-A3B,
22:48–22:52 UTC) had `config_json.context.synthetic_visible = false`.  Its first
model turn considered starting something new, then its first tool call
(`world_list`) returned `synthetic` as the first world.  The restored brief also
contained the model's own "synthetic thread closed" note.  It went on to probe
`(0.6,-0.3)`, `(-0.8,0.9)`, `(1,1)` and `(-1,-1)`, reinterpret `norm`, record a
note, and checkpoint.  The configuration hid synthetic *observations* from the
brief and export but did not remove the live probe surface from `world_list`.
The model's own reasoning is explicit that it was returning to an already
concluded thread.

**Change.**

- `--mode open` and `--mode wander` build a registry without `synthetic`.
- `world_list` no longer lists routine host telemetry; the nine local
  diagnostics are callable only with a brief `params.reason`, and
  `[local] diagnostics_in_open = true` restores the full listing.
- `--mode synthetic`, `eval synthetic`, tests and `--mock` plumbing keep the
  instrument.
- Prompt and tool descriptions no longer privilege measurement, anomaly
  detection, experiments or hypothesis validation over reading, construction,
  mathematics, history, qualitative questions or unexpected connections.  The
  examples are alternatives, not a curriculum.
- Historical synthetic records, notes, episodes and artifacts remain in the
  database and remain retrievable by deliberate `memory_search`.

**Verification.**  `build_registry(include_synthetic=False)` lists
`local, compute, web, discover`; `world_observe("synthetic", ...)` raises
unknown-world.  `local` lists only `lab_tree`; `cpu_freq` without a reason is
refused and succeeds with one.  The full suite passed (540 tests).

**Harness provenance check.**  Every Qwen4 session from `S-13f0168e26d204d5`
(22:20 UTC) through `S-8c0aa77f95d9d0bd` (00:00 UTC) has the same
`prompt_sha256` (`23894ac8…`) and `config_sha256` (`a7dacd45…`) as the working
tree before this intervention.  They ran the latest integrated harness.  The
Observatory's 22:52 UTC snapshot is a replicated record; the local database
contains sessions up to 00:02:51 UTC.  `S-8c0aa77f95d9d0bd` is recorded as
`thinking` but has an `ended_at` of 00:02:51 and the owned server log ends with
`operator(): cleaning up before exit`; it was interrupted, not still running.
Its status was corrected to `interrupted` without changing that end time.
`Store.mark_stale_sessions` now treats `restoring`/`thinking`/`acting` rows left
by a dead process as interrupted, not only `running`; the next session would
otherwise have reported the wrong end time.

**External access check.**  Harness-side Wikipedia random sampling, OpenAlex
random sampling and SearXNG search all returned live 200 responses with
provenance before the wander sessions.  Model-perspective verification is the
wander sessions below.

## 2026-12-05 — non-thinking effort conflict fixed

Session `S-04206a882143dc85` ended `model_error` with
`Conflicting thinking settings: enable_thinking=false with reasoning_effort=high`.
The server-level `--reasoning-effort high` lasted into the forced-tool recovery
turn.  `[model] non_thinking_effort = "off"` now accompanies every
thinking-disabled Qwen4 request; Qwen3.8 leaves it blank.  The probe's
non-thinking calls exercise the same path.

## 2026-12-05 — Qwen4-35B-A3B adopted as the production model

The owner selected Qwen4-35B-A3B and explicitly did not require a comparative
Qwen3.8 benchmark.  The existing D13 integration (Unsloth `UD-Q8_K_XL`, MTP
sidecar, b12977, 32K context, f16 KV, mmap/lazy embeddings, text-only) is the
production stack.  Qwen3.8-27B, its template and b11856 remain on disk as the
rollback path described in D13.

Measured on the installed stack in an isolated copy of the canonical research
state:

| Check | Qwen4-35B-A3B |
|---|---|
| Native tool calls | PASS |
| Forced tool choice | PASS |
| XML fallback parser | FAIL (native calls are available; no fallback) |
| Thinking `low` / `high` / `xhigh` | all PASS |
| 32K context, ~10K-token retrieval | PASS (needle found, 50 s) |
| ~8.4K-token prefill | PASS (39 s) |
| VRAM at `n_cpu_moe=22` | 187 MiB headroom — too tight |
| VRAM at `n_cpu_moe=24` | ~1.75 GiB headroom at 32K/f16 KV |

`n_cpu_moe` is now 24 in production.  The owner's prior Qwen4 sessions in the
canonical record also showed the failure mode D16 fixes (one HTTP 500 from the
non-thinking effort conflict) and the environmental pull D15 addresses: after
the synthetic thread was concluded, sessions repeatedly surveyed CPU frequency,
GPU/VRAM, load, disk, entropy and timing channels.  Those observations motivated
the surface restriction above; they are not evidence that the model lacks the
capability to do other work.

### Observed after: three fresh wander sessions

On 2026-12-05 00:23–00:35 UTC, three `--mode wander` sessions ran back-to-back
on the canonical state with the updated harness and no inherited agenda:

| Session | Sampled material | What it produced | End state |
|---|---|---|---|
| `S-71c5c21e6e187f17` | Wikipedia: *Gospel of the Lots of Mary* | Framed bibliomancy as a random-oracle protocol; wrote and debugged `/lab/bibliomancy_sim.py`; recorded an honest underpowered/confounded result; opened formal question `Q-98825785c6da454f` and checkpointed | `budget_exhausted` after checkpoint (10 model calls); the checkpoint is accepted |
| `S-c1e848ac34d50ae2` | OpenAlex: power-factor correction | Simulated linear vs nonlinear loads; confirmed the paper's premise and found its blind spot (displacement PF reaches 1 while true PF stays at 0.873 under harmonics); registered `ART-ca825dd11b9b4967` | `finished` |
| `S-0786fc32fc306c18` | Wikipedia: *Dangerous Mission* (1954) | Fetched the article, *House of Wax* and *3-D film*; built a qualitative film-history account of the 1953–54 3-D boom's shift from story-first to spectacle-first; registered theory `T-3ba8c648c0aed78c` with an explicit Wikipedia-only evidence caveat | `finished` |

The three sessions chose unrelated domains (Coptic divination, electrical
engineering, 1950s film history); none used synthetic probes or host telemetry.
`world_list` in the sessions returned only `local` with `lab_tree`, `compute`,
`web` and `discover` — no `synthetic`, no CPU/GPU/entropy/timing actions.  The
model called `web_search` and `web_fetch` directly and received live 200
responses with provenance; the harness-sampled `discover` material was used as
an offer, not an assignment.

Two of three sessions ended `finished` with a checkpoint; the first ended at the
model-call budget immediately after its checkpoint.  The harness now treats an
accepted checkpoint as a completed session even when a later budget check
expires, so that record will read `finished` in future runs.  No session had a
text-only turn, a tool-argument parse failure, or the non-thinking effort error.

## 2026-12-05 — Qwen4 evaluation closed

Qwen4-35B-A3B is the production model; the integration, tuning and independent
wander observation are complete.  Further comparative model trials, LLM
benchmarks and hardware benchmarks are not required.  Qwen3.8-27B remains the
documented rollback only.

## 2026-12-23 — free mode added for uninstructed local sessions

**Observed before the change.** The previous live record showed a Qwen4 session
looping on failed experiments about its random number generator and sandbox
memory latency.  The open-mode structure explained the pull: every session
received a restored brief containing prior episodes, open questions, notes,
unresolved predictions and recent observations; unresolved failed experiments
re-anchored the next session; the naturalist prompt and research/experiment
tools framed the sandbox itself as the available phenomenon; and forced tool
calls and reserved finalization turns kept activity going.

**Change.**

- Added `--mode free` with `config/prompts/free.md` (neutral prompt, no Gochu
  identity or naturalist purpose) plus the existing `PROHIBITED.md` boundaries.
- Free mode ignores `session.initial_prompt`, does not call `_brief()` or write
  `/lab/in/observations.json`, and sends only environment/model/budget/stop
  information in the user message.
- Added `FREE_TOOL_NAMES`: generic file, sandbox code, web, discovery and
  `finish` tools only.  They are filtered from advertised schemas and rejected
  by `SessionTools.dispatch` if called by name.
- Free mode has no forced tool retry, no reserved finalization turn/tokens, no
  budget checkpoint nudges, and no checkpoint requirement.  A text-only reply
  or `finish` ends the session as `finished`.  `record_free_session` writes an
  episode (`Free session: ...`, tag `free-session`) with real counts, action
  digest and recent model text; turns remain in `steps`.
- Free sessions are excluded from open/wander continuity briefs and
  observation exports through the new `exclude_modes` predicate argument.
  They remain ordinary `mode="free"` sessions in SQLite and the read-only API
  (no schema or wire change).  The overnight runner accepts
  `GOCHUJANG_NIGHT_MODE=free`.

**Verification.** Targeted loop tests cover: fresh minimal prompt with no
initial prompt/brief/export/tools outside the generic set; explicit and
text-only stopping; no reserved final turn; dispatch refusal of research
tools; generic file work/artifact creation; tool-budget termination without a
checkpoint prompt; and isolation from open brief/export.  The broader affected
test files (security, tools, store, API) are run as part of this change.


## 2026-12-23 — project renamed from gochu to gochujang

**Change.** Renamed project-level identifiers across the Gochujang harness,
Gochujang Observatory, and `../homecluster` deployment: Python package and
imports (`gochujang`), CLI binaries (`gochujang`, `gochujang-api`,
`gochujang-publish`), config (`config/gochujang.toml`), state DB
(`state/gochujang.db`), env vars (`GOCHUJANG_*`), publish config path
(`~/.config/gochujang/publish.env`), systemd unit templates, overnight script,
CI image names, API payload key (`gochujang`), sync header
(`X-Gochujang-Size`), observatory Go package/command, k8s namespace and
resources, PVCs, Secrets, ConfigMaps, Caddy vhosts, and DNS records
(`gochujang.erik-schuetze.dev`, `gochujang-ingest.erik-schuetze.dev`). Old
`gochu` DNS/Caddy names were removed for the clean cutover. The pet/agent
persona remains **Gochu** (`You are GOCHU`, agent-state UI and report prose).

**Migration notes.** SQLite schema is unchanged. The old database file name
must be moved to `state/gochujang.db` (and local publish credentials moved to
`~/.config/gochujang/publish.env` with `GOCHUJANG_*` keys) if existing local
records are to be kept. In the cluster the new namespace/Secrets/PVC are
separate resources; copy or restore the old `gochu-research` PVC into
`gochujang-research` before switching traffic, and rebuild all three images so
the renamed env vars and wire fields match before updating pinned digests.

**Verification.** Targeted Python tests (loop, API, sync, database, tools,
security, curation, e2e, probe/doctor) and the Go observatory test suite pass
with the renamed identifiers. See `docs/DECISIONS.md` D19 and the migration
section in `docs/RUNBOOK.md`.

## 2026-12-23 — observatory titles, home intro, and sandbox artifact preservation

**Change.**

- Added `session_titles`: a bounded, isolated post-session call to the running
  local model generates a short human title for finished real sessions from the
  recorded result only. Titles are stored in `sessions.config_json`
  (`curated_title`, `curated_title_at`, `curated_title_model`), never in
  Gochu's prompt, tools or restored memory. `gochujang titles --limit N`
  backfills; `gochujang run` does it automatically between sessions.
- `python_run` and `shell_run` now auto-register new or changed regular files
  under `/lab/artifacts` after each run, using the protected content-addressed
  store and write budgets. This closes the free-mode gap where PNG/data outputs
  existed on disk but no artifact row reached the API/observatory. The API
  keeps binary image content types free of a charset parameter.
- Observatory: session pages prefer `curated_title`, then model-authored
  episode titles, then plain status labels; raw ids move to the eyebrow/ledger.
  Archive, journal, activity and episode links use the same human labels. The
  home page carries a short Gochujang/Gochu description div with no em dash.
  Image artifacts are classified as images even when an older payload omits a
  specific media type, and the image view/template is covered by tests.

**Verification.** Targeted Python tests (`test_session_titles`, `test_tools`,
API/curation checks) and the Go observatory web tests cover file registration,
title parsing/storage/retry/scope, home copy without em dash, human session
headings, and PNG classification/template/proxy rendering.

## 2026-12-23 — workspace root `/` and greenfield reset

**Change.** Removed the model-facing `/lab` namespace and wording. Prompts,
tool descriptions/results, briefs and `LocalWorld` (`workspace_tree`,
`workspace_bytes`, `workspace_files`) now present the workspace as `/`. The
bubblewrap sandbox binds the host workspace at `/` with read-only system mounts
and tmpfs overlays on reserved top-level names; host tools reject those names,
hide them from listings, and pre-create mountpoint placeholders so they are not
charged as model writes. Experiments mount the workspace read-only at `/input`.
Internal database/snapshot paths remain `lab/...` for compatibility; legacy
`/lab/...` tool inputs are still accepted.

## 2026-12-23 — optional free-mode memories/open questions and `/experiments` artifacts

**Observed.** Free mode had no way to keep a small note or record an open
question without leaving the generic sandbox, and files written under
`/experiments` were not auto-registered even though `/artifacts` was. This made
cross-session continuity depend on rediscovering files manually and left
experiment scripts outside the artifact record unless an admin tool was called.

**Change.**

- Added free-only, obligation-free tools `remember`, `list_memories`,
  `edit_memory`, `forget_memory`, and `wonder` to `FREE_TOOL_NAMES` and the free
  prompt. Memories are existing Notes rows scoped by `sessions.mode="free"`;
  editing updates `notes_fts` and forgetting hard-deletes both the row and its
  FTS entry. Open-mode research notes and unscoped notes are invisible and
  immutable through these tools. `wonder` writes an open `exploratory`
  Question and returns its id. The tools are not advertised or dispatchable
  outside free mode.
- Added `Store.list_notes`, `update_note`, and `delete_note` with optional
  `session_mode` scoping (no schema migration).
- Added `/experiments` to `DURABLE_ARTIFACT_DIRS`, so `fs_write`, `python_run`
  and `shell_run` auto-register new/changed regular files under both
  `/artifacts` and `/experiments` with the existing content-addressed store,
  budgets, symlink checks and mock-scope rules. `artifact_inventory` scans both
  trees. Open-mode experiment flows keep their own artifact registration and
  are tested for no double-registration.

**Verification.** Targeted Python tests (`test_tools`, `test_db`,
`test_loop_mock`, `test_security`, API/curation checks) cover memory CRUD and
isolation, open-question creation, free-mode tool surface/prompt wording,
experiment auto-registration, and existing flows. Full-suite/hardware
benchmarks were intentionally not rerun for this change.
