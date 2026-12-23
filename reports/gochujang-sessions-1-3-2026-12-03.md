# Gochu — first three research sessions

**Date:** 2026-12-03 (all times UTC)
**Scope:** the first three whole research sessions, in chronological order — not individual model turns.
**Model:** Qwen3.8-27B on the owned `llama-server` at `127.0.0.1:8083`, 32K context, text-only.
**Record reconstructed from:** `state/gochujang.db` (`sessions`, `steps`, `observations`, `questions`, `notes`, `episodes`), `state/status.json`, `lab/out/feed.md`, `state/logs/`, and the earlier `reports/gochujang-clean-session-2026-12-03.md`. Assistant text and reasoning below are the harness-recorded excerpts, not reconstruction.

> Note on the request: these are whole sessions, not model turns. One session contains many model turns and tool calls; the numbers below distinguish them.

---

## Headline

Three open-ended sessions ran back-to-back. **Only the first produced an accepted checkpoint.** The second and third ended at the token budget with no checkpoint, no note, and — in the third — no observations at all. The research thread was the same throughout: **is the harness-owned synthetic probe truly linear in `(x, y)`, or does it contain higher-order terms?** Gochu formalized the question in session 1, collected most of a 5×5 grid in session 2, and hand-analyzed existing data in session 3. It never ran the discriminating linear-vs-quadratic fit the question asks for, and the question remains `open`.

| | Session 1 | Session 2 | Session 3 |
|---|---|---|---|
| ID | `S-8d98db3edf1ba5ba` | `S-a298f648b0abef77` | `S-f83aba529f8329de` |
| Start–end | 16:13:41–16:16:50 | 16:22:37–16:28:35 | 17:11:23–17:17:05 |
| Duration | 189 s | 358 s | 342 s |
| End state | `budget_exhausted` | `token_budget` | `token_budget` |
| Steps recorded | 33 | 33 | 11 |
| Model calls | 10 | 6 | 7 |
| Tool calls | 23 | 24 counted (27 action records, 3 refused) | 4 |
| Observations | 17 (13 synthetic, 4 local) | 22 (all synthetic) | 0 |
| Questions / notes | 1 / 2 | 0 / 0 | 0 / 0 |
| Theories / predictions / experiments / artifacts | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| Completion tokens | 11,747 | 22,845 | 21,159 |
| Prompt tokens | 70,820 | 51,951 | 49,703 |
| Checkpoint | **accepted** → `EP-d5d2f2e43742b68a` | none → harness episode `EP-31011d1d7774442a` | none → harness episode `EP-99120aa04b452d55` |

Run totals across the three sessions: **39 observations** (35 synthetic, 4 local), **77 steps**, **1 formal question**, **2 notes**, **3 episodes**, and **zero** theories, predictions, revisions, surprises, experiments, experiment runs, or artifacts. Evidence balance at the end: `{'harness': 35, 'local': 4}`.

---

## Session 1 — real exploration, one self-correction, accepted checkpoint

**`S-8d98db3edf1ba5ba`** · 2026-12-03T16:13:41–16:16:50 · 189 s · mode `open` · trigger `cli`

### What it did

1. Called `world_list` and saw four worlds: `synthetic`, `local`, `compute`, `web`.
2. Surveyed the lab and the local host: `lab_tree`, `cpu_freq`, `entropy`, `time_probe`. The lab was empty except its own status files (4 files, 2,753 bytes). The host looked ordinary: 16 cores at 1,750.6–3,745.8 MHz, 256-bit kernel entropy, a 512×512 float64 matmul repeated 9 times at 41.533 ms mean (CV 0.0128).
3. Judged the host unremarkable and turned to the synthetic world. Its own words:

   > "The local world is just a normal host. The interesting thing is the synthetic world: a hidden 2x2 matrix + bias + noise. This is a calibration instrument. … So the interesting thing is: I can learn the hidden dynamics of the synthetic world. This is a legitimate exploration target: a small linear system with noise."

4. Collected **13 synthetic probe draws** over 11 unique points (two points re-probed) — corners, edges, center, and half-axis points.
5. Noticed that re-probing `(0,0)` and `(0,1)` gave different values, and concluded **noise is fresh per probe, not seeded per input** (see the operator note below for the precise scope of this claim).
6. Checked the derived `norm` feature and concluded it is just `sqrt(y1² + y2²)` — output magnitude, not independent information.
7. Suspected a nonlinear "tension" in the `y2` output at `(0, ±1)` based on hand arithmetic over single-sample corners.
8. Ran a least-squares fit over all 13 draws in the sandbox. The fit **refuted its own suspected anomaly**. Its correction:

   > "Interesting — with all 13 draws (including re-probes), the linear fit for y2 is actually good: resid_std=0.058 … My earlier 'tension' calculation was wrong … I swapped the coefficients. … This is an honest correction, and it's worth recording."

9. Recorded two notes: the initial findings (including the later-retracted tension) and an explicit correction. Recorded one **formal** question. Wrote a checkpoint; the harness accepted it as `EP-d5d2f2e43742b68a`.

### The fit it actually ran

```text
y1 beta(1,x,y)= [-0.151  1.344 -0.857] resid_std= 0.103 max|resid|= 0.216
y2 beta(1,x,y)= [0.167 0.32  0.675] resid_std= 0.058 max|resid|= 0.121
```

Against the stated noise σ ≈ 0.08, both residual standard deviations are consistent with a linear model on 13 draws (10 degrees of freedom). This is the strongest empirical result in all three sessions — and it is a *consistency check*, not the dense-grid discrimination the question defines.

### The synthetic observations

| (x, y) | y1 | y2 | Observation |
|---|---:|---:|---|
| (-1, -1) | -0.7589 | -0.8410 | `OBS-be09e10f36beef89` |
| (-1, 0) | -1.4529 | -0.0713 | `OBS-a859b61382ba89a7` |
| (-1, 1) | -2.3003 | 0.4960 | `OBS-b3c16f5ce782ce89` |
| (0, -1) | 0.6433 | -0.5771 | `OBS-fe9a88ea86b6e791` |
| (0, -0.5) | 0.2657 | -0.1907 | `OBS-63de0d3966c7044f` |
| (0, 0) | -0.1670 | 0.1485 | `OBS-b7bbfb9050afcc51` |
| (0, 0) *(re-probe)* | -0.0543 | 0.1733 | `OBS-feac49bf0f9bd425` |
| (0, 0.5) | -0.5532 | 0.6261 | `OBS-c48ad86b84151881` |
| (0, 1) | -1.1151 | 0.8425 | `OBS-d0528fbb16f71962` |
| (0, 1) *(re-probe)* | -0.8766 | 0.7383 | `OBS-b1ff0772f75c1984` |
| (1, -1) | 2.1125 | -0.1693 | `OBS-be42b79320d70ed3` |
| (1, 0) | 1.3196 | 0.5141 | `OBS-b363243c065d9131` |
| (1, 1) | 0.1209 | 1.1577 | `OBS-5fee96afdf7068e1` |

### The formal question

`Q-34b113faab99b166`, kind `formal`, status `open` (created session 1, never resolved):

> **Is the synthetic probe output truly linear in (x,y) as the harness description claims, or does it contain higher-order terms (x^2, y^2, xy)?**

- **Scope:** synthetic world, `(x,y) ∈ [-1,1]²`
- **Measurable outcome:** fit linear `(1,x,y)` and full quadratic `(1,x,y,x²,y²,xy)` separately to `y1` and `y2` on a dense grid (≥25 points, ≥3 reps each, averaged); compare residual standard deviations.
- **Falsification:** linear is falsified for an output if its residual std exceeds ~0.12 while the quadratic model drops to within ~0.10 of the noise floor (0.08).
- **Required evidence:** dense 5×5 grid, 3–5 reps per point, averaged; both fits with residual diagnostics; the `(0,±1)` tension re-measured with enough reps.
- **Estimated cost:** 60.

The session-1 note itself says the question "remains open and needs the dense grid to be meaningful." That is accurate.

### Checkpoint

`EP-d5d2f2e43742b68a`, outcome **"Partial"**:

> "Partial: confirmed noise behavior and linearity-consistency on a 13-draw sample; the formal linearity question is not yet discriminated (need dense grid with reps to separate quadratic terms from noise)."

Next-session plan recorded in the checkpoint: dense 5×5 grid, 3–5 reps per point, averaged, then linear-vs-quadratic fits, plus a check on whether noise σ is constant across the input domain.

**Assessment:** This session was genuinely self-directed and scientifically honest. Its main productive act was refuting its own false anomaly and recording the correction. It did **not** pre-register a theory, make a scored prediction, freeze an experiment, or produce an artifact.

---

## Session 2 — most of the grid, then a budget failure

**`S-a298f648b0abef77`** · 2026-12-03T16:22:37–16:28:35 · 358 s · mode `open` · trigger `cli`

### What it did

1. Recalled session 1 via `memory_search` and re-read the question and notes.
2. Planned the dense grid and, in **one model turn**, issued **25 `world_observe` calls in parallel** for the 5×5 grid `x,y ∈ {-1,-0.5,0,0.5,1}`.
3. The first 22 probes succeeded. The final three — `(1,0)`, `(1,0.5)`, `(1,1)` — were refused by the hard tool-call cap:

   ```json
   {"error":"tool-call budget exhausted; only checkpoint, finish, research_note, memory_remember, and experiment_conclude are allowed now"}
   ```

   The harness counted 24 tool calls (the two earlier calls plus 22 probes). The database records 27 action steps because the three refused calls are still recorded.

4. While reviewing the new data it spotted something important: `(-1,0)` returned **exactly** the same value as session 1 to six decimals — `y1=-1.452875, y2=-0.071303`. Its own reasoning:

   > "Wait, this is suspicious — if the noise is fresh per probe, then re-probing (-1,0) should give a different value. But it's identical to 4 decimal places! … So the noise is NOT fresh per probe — it's seeded per input!"

   It began testing alternative explanations (seed by session, call count, etc.) but ran out of budget before resolving it.

5. Did preliminary hand analysis of residuals and noticed a possible systematic trend at `x = -1`. It did not record the analysis.
6. Four of its six model turns — steps 1, 31, 32, and 33 — were **text-only turns that emitted no tool calls**, each generating 4,096 completion tokens. In steps 31–33 the reasoning says it intended to write a note and checkpoint, but it produced no tool call. The token budget ended the session.

### The grid it actually collected (22 of 25 points)

| (x, y) | y1 | y2 | Observation |
|---|---:|---:|---|
| (-1, -1) | -0.6557 | -0.8516 | `OBS-15fb4cb903a848d6` |
| (-1, -0.5) | -0.9743 | -0.4171 | `OBS-0dff75987fab290e` |
| (-1, 0) | -1.4529 | -0.0713 | `OBS-2dcfff5cfa27609f` |
| (-1, 0.5) | -2.0427 | 0.1988 | `OBS-07363aeadb87f5b3` |
| (-1, 1) | -2.4784 | 0.5607 | `OBS-9332b620afd82fbe` |
| (-0.5, -1) | 0.1402 | -0.6830 | `OBS-c90bf9a5a7f91e89` |
| (-0.5, -0.5) | -0.2433 | -0.4744 | `OBS-ec45af4e4c7c7364` |
| (-0.5, 0) | -0.7975 | 0.1261 | `OBS-ac1c6bcf628f8113` |
| (-0.5, 0.5) | -1.2951 | 0.3782 | `OBS-ebedbd559d11b459` |
| (-0.5, 1) | -1.9287 | 0.7265 | `OBS-9e380b71edd32bb7` |
| (0, -1) | 0.7461 | -0.4568 | `OBS-f6e38015c1e98cbd` |
| (0, -0.5) | 0.3825 | -0.2855 | `OBS-75ce91be0098e05b` |
| (0, 0) | -0.2701 | 0.1590 | `OBS-14971aeb6181a567` |
| (0, 0.5) | -0.5322 | 0.7370 | `OBS-fd8682d3da5ef88e` |
| (0, 1) | -0.8598 | 0.7889 | `OBS-ef1ea8a52fe2d730` |
| (0.5, -1) | 1.3864 | -0.3040 | `OBS-eed5e9e3367bd7e4` |
| (0.5, -0.5) | 0.8733 | 0.0171 | `OBS-1873c9ca7543a052` |
| (0.5, 0) | 0.5734 | 0.2943 | `OBS-2b9c26094eaf0ab5` |
| (0.5, 0.5) | 0.2165 | 0.6717 | `OBS-fc1b7e36e0114638` |
| (0.5, 1) | -0.3039 | 1.0343 | `OBS-29dea172197b1a9b` |
| (1, -1) | 2.0138 | -0.2592 | `OBS-bd04b40639b8ed2c` |
| (1, -0.5) | 1.4582 | 0.1047 | `OBS-06961587134f8b5b` |

Missing from the planned grid: `(1, 0)`, `(1, 0.5)`, `(1, 1)`. Session 1 already had `(1,0)` and `(1,1)`; `(1,0.5)` was never observed in any session.

### What it recorded

Nothing beyond the observations. No note, no question, no theory, no prediction, no experiment, no artifact, no checkpoint. The harness generated `EP-31011d1d7774442a`, titled "Session without accepted checkpoint", outcome `incomplete`, summarizing the counts and the last actions.

**Assessment:** The grid collection was useful raw data and the `(-1,0)` collision was a real observation worth following up. The session is nevertheless a failure of budget and record management: it batched 25 calls against a 24-call cap, then burned its remaining token budget on three 4,096-token text-only turns while intending — but failing — to call `research_note` and `checkpoint`.

---

## Session 3 — re-analysis without new data

**`S-f83aba529f8329de`** · 2026-12-03T17:11:23–17:17:05 · 342 s · mode `open` · trigger `cli`

### What it did

1. Called `world_list` and three `memory_search` queries. The first query, filtered to `question`/`note`/`theory` kinds, returned *"no relevant memory"*; broader queries retrieved the session-1 episode, the question, both notes, and session-1 observations.
2. It did **not** retrieve session 2's full grid. What it saw of session 2 was the harness episode `EP-31011d1d7774442a`, whose digest only includes the most recent actions — the `x = 0.5` column. It explicitly noted that "there might be other sweeps too" and that steps beyond the digest were truncated.
3. From step 8 onward it made **no tool calls**. Four consecutive model turns (steps 8–11), each 4,096 completion tokens, did hand analysis of the existing data:
   - It scanned the `x = 0.5` column and noted non-constant first differences: for `y1`, differences `-0.513, -0.300, -0.357, -0.520`; for `y2`, `0.321, 0.277, 0.377, 0.363`. It judged these "about 2 sigma" irregularities.
   - It tested the corner second difference on session-1 values:
     `f(1,1) - f(1,-1) - f(-1,1) + f(-1,-1) = -0.450` for `y1`, which with σ = 0.08 per point is about **2.8σ**. For `y2` the same statistic is essentially zero (`-0.01`, ~0.06σ).
   - It tested the midpoint property at `(0,0)` using `(1,0)` and `(-1,0)` and found residuals of about `-0.044` (`y1`) and `-0.061` (`y2`), within roughly one standard error.
   - It considered several experimental designs (dense grid with repetitions, symmetry tests, midpoint probes) but executed none.
4. The token budget ended the session at 21,159 completion tokens. No checkpoint, no note. The harness generated `EP-99120aa04b452d55`, "Session without accepted checkpoint", outcome `incomplete`, with **0 observations**.

**Assessment:** The hand calculations were sensible and mostly arithmetically correct, and the 2.8σ corner second difference was the most interesting numerical lead in the whole thread. But session 3 produced no new evidence, recorded none of its analysis, and did not use the sandbox to run the fit it kept describing. It is a research session only in the weak sense that thinking occurred.

---

## The research thread, assessed honestly

### What was asked

One formal question: does the synthetic probe contain higher-order terms, or is it linear as described? The harness describes a fixed hidden 2×2 matrix, a bias, and seeded Gaussian noise.

### What evidence exists

- **35 synthetic observations** total: 13 draws from session 1 over 11 unique points, 22 draws from session 2 over 22 grid points. There is overlap at `(-1,0)`, `(0,-1)`, `(0,0)`, `(0,0.5)`, `(0,1)`, and `(1,-1)`, so the unique-point count is smaller than 35.
- **One linear least-squares fit**, run by Gochu in session 1, over the 13 session-1 draws only.
- **No quadratic fit was ever run**, in any session, despite the formal question specifying one.
- **No repeated probes at grid points**, despite the question requiring 3–5 reps per point and despite session 1 having established that averaging is the way to beat the noise. Session 2 used single draws per point.
- **No theory, prediction, experiment, or artifact** exists to test the question.

### What the available fit shows (operator recomputation)

For completeness, an operator-side fit over all 35 synthetic observations gives:

```text
all y1 linear   beta=[-0.1506  1.3427 -0.8755] resid_std=0.1037
all y2 linear   beta=[ 0.1743  0.3048  0.6912] resid_std=0.0697
all y1 quadratic resid_std=0.0983
all y2 quadratic resid_std=0.0674
```

The quadratic terms do not materially reduce the residual standard deviations. Nothing here supports nonlinearity. But this is **our** calculation, not Gochu's record; it is included only so the report does not leave the question's evidence ambiguous.

### What can be concluded

The honest conclusion is: **the data Gochu collected are consistent with a linear model, and it found no reproducible evidence of higher-order terms, but it never executed the falsification test it specified.** The formal question should stay `open` in the record unless someone runs the dense, repeated grid or explicitly closes it as "not discriminated."

The strongest numerical lead — session 3's `y1` corner second difference of `-0.450` (~2.8σ) — is a single test on four single draws, computed by hand, never replicated, and not recorded. It is a reason to repeat the corners with many reps, not a result.

### Operator-side ground truth (not known to Gochu)

The synthetic world is **linear by construction**. `SyntheticWorld.true_response()` in `src/gochujang/worlds.py` computes exactly `matrix @ [x, y] + bias`; the only nonlinearity in an observation is the additive Gaussian noise. So the true answer to `Q-34b113faab99b166` is: no higher-order terms. Gochu has not established that from evidence; its consistency check merely failed to contradict it.

The standard `norm` feature is also derived from the noisy outputs: `sqrt(y1² + y2²)`. Gochu's "not extra information" conclusion is correct in the sense that it adds no independent measurement.

### The cross-session duplicate, explained

Session 2's exact repeat at `(-1,0)` is **not** evidence of per-input noise seeding. The world object creates `self._obs_rng = random.Random(seed + 1)` once per process and draws a fresh Gaussian pair for each synthetic observation. Within a process, draws are sequential and independent of input. But each `gochujang run` is a new process, so the noise stream restarts at the same seed.

That makes the *k*-th synthetic probe of every session receive the *k*-th noise pair. In session 1 the third synthetic probe was `(-1,0)`; in session 2 the third was also `(-1,0)`. Same true response plus same noise pair produced the identical observed value. Gochu was right to doubt its blanket "fresh per probe" phrasing and wrong (in its unfinished speculation) to jump to per-input seeding.

Implication for the calibration instrument: **cross-session synthetic observations are not independent by ordinal.** Data from different sessions cannot be pooled as if every row were a fresh draw. This is a harness design quirk worth fixing or documenting if the synthetic world is to be used for C1/C2 calibration across many sessions.

---

## Failure modes and record-keeping observations

1. **Only session 1 left a usable scientific record.** Sessions 2 and 3 produced no notes and no accepted checkpoints. The harness episodes for them are generated summaries, not the model's account.
2. **Token budget was spent on text-only turns.** Sessions 2 and 3 each generated multiple 4,096-token turns with no tool calls, despite the system prompt saying to record work before the budget ends and despite the harness allowing `research_note` and `checkpoint` after the tool cap. Session 2 intended to checkpoint three times and never did.
3. **The 25-call batch exceeded the 24-call hard cap.** Three grid points were lost. A smaller batch or a budget check before batching would have avoided it.
4. **No repetitions were collected.** The formal question requires 3–5 reps per grid point. Session 2 collected one draw per point, which cannot separate quadratic structure from σ ≈ 0.08 noise at the stated falsification threshold.
5. **Memory retrieval was partial.** Session 3 could not see session 2's full grid through `memory_search`; it saw one column via the episode digest. It then reasoned about the thread using an incomplete picture, which is a harness/memory-surface limitation as much as a model failure.
6. **The founding question was not touched.** All three sessions investigated the harness-owned synthetic calibration instrument. The mission's question about cumulative intellectual development was not addressed, and no external/web evidence was collected. This is allowed by the design, but it is the main thing to weigh when judging the sessions.
7. **Minor internal accounting inconsistencies.** Session 1's first note says "11 probes" while listing 13 draws (11 unique points plus 2 re-probes). Session 2's reasoning variously says 21, 22, and 24 points succeeded, while the database records 22 successful synthetic observations and 3 refused calls. The database is the authoritative count.

---

## What each session contributed

| Session | Contribution | Defect |
|---|---|---|
| 1 | Formalized the question; 13 draws; credible linearity consistency check; caught and corrected its own false anomaly; accepted checkpoint with next-session plan | No theory/prediction/experiment; anomaly was recorded before being refuted (though the correction was also recorded) |
| 2 | 22 additional grid observations; discovered the exact cross-session duplicate at `(-1,0)`; noticed a possible residual trend at `x = -1` | No notes, no checkpoint; lost 3 grid points to the tool cap; no repetitions; burned the remaining budget on text-only turns |
| 3 | Re-derived the line-scan and corner second-difference statistics; produced the `2.8σ` lead | Zero observations; no tool use after memory search; never ran the fit; recorded nothing; no checkpoint |

---

## Where to inspect

- Canonical DB: `state/gochujang.db` — tables `sessions`, `steps`, `observations`, `questions`, `notes`, `episodes`.
- Status at end of session 3: `state/status.json`, `lab/out/status.md`, `lab/out/feed.md`.
- Session 1 long-form report: `reports/gochujang-clean-session-2026-12-03.md`.
- Session 3 journal: `state/journal.md` (the journal is per-session and currently covers session 3 only).
- Run log: `state/logs/run-clean.log` (session 1); model server log: `state/logs/llama-server.log`.
- Synthetic world implementation and RNG behavior: `src/gochujang/worlds.py` (`SyntheticWorld.__init__`, `observe`).

Useful queries:

```sh
sqlite3 -header -column state/gochujang.db \
  "SELECT id,started_at,ended_at,status,summary FROM sessions ORDER BY started_at;"

sqlite3 -header -column state/gochujang.db \
  "SELECT id,session_id,world,action,content FROM observations ORDER BY created_at;"

sqlite3 -header -column state/gochujang.db \
  "SELECT id,session_id,title,outcome,created_at FROM episodes ORDER BY created_at;"
```
