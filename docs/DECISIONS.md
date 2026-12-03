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

It uses a hidden affine map, seeded noise, and held-out actions. `gochu eval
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
