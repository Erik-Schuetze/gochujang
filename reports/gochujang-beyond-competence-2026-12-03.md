# Gochu — Beyond Competence slice

**Date:** 2026-12-03 (UTC)
**Scope:** reliability/continuity fixes, harness-sampled discovery, independent
`wander` mode, prompt simplification, and four bounded real sessions.
**Model:** Qwen3.8-27B on the owned `llama-server` at `127.0.0.1:8083`, 32K
context, text-only.
**Record:** `state/gochujang.db`, `lab/out/feed.md`, `state/journal.md`,
`lab/in/observations.json`, `lab/out/linearity_test.py`.

## What changed

### Reliability and continuity

1. **Session-scoped synthetic noise.** `SyntheticWorld` still seeds its hidden
   truth deterministically for calibration and tests, but `SessionRunner`
   reseeds the observation-noise stream from the session id. The k-th probe of
   every session no longer receives the k-th noise pair. The salt is recorded in
   the observation `source`.
2. **Text-only turns no longer burn the session.** After one turn with no tool
   call, the next model call uses `tool_choice="required"`, a 1,024-token cap,
   and `thinking=False`. With thinking enabled, the model consumed the retry cap
   on reasoning and still emitted no tool. A second text-only turn ends the
   session with state `text_only`.
3. **Fallback episodes preserve model text.** When no checkpoint is accepted,
   the harness episode now includes the last few model content/reasoning
   excerpts (labeled as model claims), and skips `chat_error` rows when selecting
   them. It also lists per-row observations instead of only feature ranges.
4. **Cross-session brief.** The restored brief now includes recent non-held-out
   observations, recent artifacts, and observation counts by world/action.
   Held-out probes and `trigger=mock` plumbing runs are excluded.
5. **Machine-readable record.** At session start the harness writes
   `/lab/in/observations.json` with recent observations. The model can read it
   instead of transcribing a data table into a tool argument.
6. **Repair messages.** The repair prompt and parse-error result now name that
   file, state the ~2 KB argument limit, and forbid resending the payload.

### Environment and action

- `discover` / `world=discover` samples a random Wikipedia article in the
  harness: title, intro extract, categories, URL, pageid, retrieval time,
  CC BY-SA attribution, and the untrusted-data banner. It retries empty extracts
  and disambiguation pages, checks the public host, and caps bytes and text.
- `--mode wander` starts an independent context from one discovery sample and
  omits the accumulated brief. The sample is recorded as an observation.
- The system prompt is shorter and action-first. It says a tool call is the unit
  of work, a text-only turn wastes budget, and significance/lessons should not
  be inflated. It introduces `discover` as an offer, not an assignment.

### Tests

`python3 -I -m unittest discover -s tests -v` — **118 tests pass**. New coverage
includes synthetic reseeding, forced tool choice, text-only termination, model
text preservation, mock-session exclusion, the observation export, discovery
parsing/retries/disabled/unknown-source cases, wander context, and `find_root`
with an explicit empty root.

## Real sessions

| Session | Mode | End state | Model calls | Tool calls | Completion tokens | New observations |
|---|---|---|---:|---:|---:|---:|
| `S-3bbf1fe7cd36b6d0` | open | `text_only` | 2 | 0 | 5,120 | 0 |
| `S-35ed56e2050bf9e8` | open | `model_error` | 4 | 2 | ~4,193 | 0 |
| `S-2bf062b7579e784f` | open | `finished` | 9 | 7 | 14,353 | 0 |
| `S-74d721cc85c069b1` | wander | `interrupted` | — | — | — | 2 (discovery + local) |

A mock plumbing run `S-3f8b392291136c7e` also exists from an isolation test. It
is `trigger=mock` and is excluded from the model's restored brief; it is not
research evidence.

### `S-3bbf1fe7cd36b6d0` — text-only failure

The model spent the first 4,096-token turn planning a quadratic fit, then the
forced 1,024-token retry on more reasoning; it never emitted a tool call. The
session ended `text_only` after 85.9 s with 0 observations. This run predates the
`thinking=False` fix. A direct check afterward:
`tool_choice="required"` + `thinking=False` returned `world_list` in **15
completion tokens**.

### `S-35ed56e2050bf9e8` — oversized payload failure

The model retrieved the session-1 note, then tried to write a multi-KB Python
script containing transcribed observation tables via `fs_write`. The arguments
were malformed; the harness rejected them, and the model resent the same payload.
llama-server returned HTTP 500 on three consecutive attempts and the repair
budget was exhausted. State `model_error`, 0 observations. This run predates
`/lab/in/observations.json` and the stronger repair message.

### `S-2bf062b7579e784f` — the useful session

This was the fourth attempt at the same thread and the first to execute the
missing analysis.

- It read `/lab/in/observations.json` (39 observations; 35 synthetic probes over
  24 unique points) instead of transcribing the table.
- It wrote `/lab/out/linearity_test.py` and ran it with `python_run(path=...)`.
- Linear fit `[1,x,y]`: `y1` β=(-0.1506, 1.3427, -0.8755), residual std 0.1068;
  `y2` β=(0.1743, 0.3048, 0.6912), residual std 0.0719.
- Full quadratic `[1,x,y,x²,y²,xy]`: all extra coefficients |t| ≤ 1.41; F-test
  F=1.072 (`y1`) and F=0.684 (`y2`) against F_crit ≈ 2.9. No evidence of
  higher-order terms.
- It recorded `N-761cf2ecccf9f1d6` (full numbers and a caveat that quadratic
  terms below ~0.08 are undetectable at this noise level), `N-6f21a09c5e3be6c0`
  (a compact "resolved" claim with provenance), a checkpoint, and `finish`.
- It did **not** pre-register a theory or prediction, did **not** register the
  script as an artifact, and did **not** change the question status. No new
  probes were taken; the analysis is exploratory and the record says so.
- It noticed the exact duplicate at `(-1,0)` again but did not connect it to the
  old per-process noise stream or test the new reseeding.

### `S-74d721cc85c069b1` — interrupted wander

The wander run sampled `Racquet nail` from Wikipedia and then `local.entropy`
before it was stopped for wrap-up. The discovery observation is recorded, the
wander brief did not include the accumulated agenda, and a recovered episode
`EP-d7d25c73bbd3ba45` was written. It did not complete, so it is not evidence
that wander produces better material; it only shows the path works end-to-end.

## Comparison with sessions 1–3

- **Repetition and stagnation.** The model still chose the synthetic thread, but
  the revisiting was productive: it ran the linear-vs-quadratic test that the
  previous sessions described and never executed. That is the strongest
  behavioral change in the slice.
- **Evidence-driven direction.** Yes, once the data was in a file. The F-test,
  not prose, decided the question. The model did not change direction on its own;
  the resolved question did.
- **Retrieval and reuse.** The brief exposed prior observations, and the
  machine-readable export made them usable. The model explicitly said it would
  read the file instead of transcribing. This was the decisive environment
  change; the random sampler was not used in the successful session.
- **Concrete actions vs speculation.** The successful session made 7 tool calls,
  wrote and ran a script, and recorded two notes and a checkpoint. It still spent
  ~30K reasoning tokens across three long thinking turns. The ratio improved,
  but the model remains reasoning-heavy.
- **Artifacts.** The script is a real, inspectable object in `lab/out`, but it was
  not registered with `artifact_register`, so the artifact table has no row for
  this session. The workshop exists; the model did not use the registration step.
- **External observations.** Discovery worked and was recorded in the wander
  run, but no completed investigation followed from it. The open sessions did
  not call `discover`. The "empty laboratory" pull toward the synthetic
  instrument is still strong.
- **Unexpected or worth examining.** The most useful result is the F-test answer
  and the explicit caveat about its detection limit. The most useful
  engineering result is that a harness-written data file prevented the exact
  failure that killed the previous two attempts.

## Limitations and follow-ups

1. **Two of four real sessions failed.** Both failures happened before the
   corresponding fixes were in place. The text-only fix was verified directly,
   not in a full session; a clean session that starts text-only is still needed.
2. **The question status is still `open`.** The model recorded a note and a
   memory claim but has no tool to close or resolve a question. The canonical
   record and the model's claim disagree. Add a harness-owned
   `research_conclude`/`question_resolve` tool, or have `checkpoint` accept
   question ids and outcomes.
3. **No theory, prediction, or registered artifact.** The analysis is honest and
   concrete, but it is not a pre-registered test. The script should be registered
   for reuse.
4. **Discovery was not used by a completed session.** The wander run was
   interrupted. Run a full wander session and a full open session with
   `discover` available before judging whether external material changes
   behavior.
5. **The synthetic noise fix is untested by new probes.** The model analyzed old
   data; the new per-session reseeding has not yet produced two independent
   probes at the same input across sessions.
6. **A mock session remains in the DB.** `S-3f8b392291136c7e` is marked
   `trigger=mock` and excluded from briefs, but it is still visible to operator
   queries. It can be removed with explicit approval if the canonical record
   should contain only research sessions.

## Where to inspect

```sh
sqlite3 -header -column state/gochujang.db \
  "SELECT id,mode,trigger,status,summary FROM sessions ORDER BY started_at;"
sqlite3 -header -column state/gochujang.db \
  "SELECT id,substr(text,1,200) FROM notes WHERE session_id='S-2bf062b7579e784f';"
sqlite3 -header -column state/gochujang.db \
  "SELECT id,status FROM questions WHERE id='Q-34b113faab99b166';"
cat lab/out/linearity_test.py
head -40 lab/in/observations.json
```

## Honest verdict

The slice did not make Gochu broadly exploratory. It did make one real
investigation possible that three previous sessions had failed to finish, and the
final session produced the first evidence-based resolution of the founding
formal question. The enabling change was not the random sampler or the prompt
rewrite; it was putting the accumulated observations where the model could read
them without copying a table into a tool call. Discovery is wired and works, but
no completed session has yet chosen to follow it. The Sunday-morning test is not
met; this is a small, honest step.
