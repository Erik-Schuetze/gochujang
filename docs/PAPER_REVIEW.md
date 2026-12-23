# Paper review: “Sampling Is Not Curiosity” (arXiv 2611.10501)

**Status of citation:** real. *Sampling Is Not Curiosity: Why LLM Agents Should
Investigate*, Amayuelas, Piękos, Eric Wang, Yang Wang, Schmidhuber, Pentland.
Submitted 2026-11-07; NeurIPS 2026 Position Paper Track (poster 140072).

## What the paper actually says

- It is a **position paper**. It introduces no new mechanism and reports no new
  experiments, datasets, or effect sizes.
- Its core claim is that temperature, best-of-N, tree search, and RAG change how
  an agent samples or what it is conditioned on, but do not update an
  action-conditioned predictive model of the environment.
- It proposes five commitments, C1–C5:
  - C1 predict how the environment responds to actions;
  - C2 improve within the episode from current observations;
  - C3 choose actions expected to improve the prediction;
  - C4 retain the improvement beyond the context window;
  - C5 originate the prediction target.
  C1–C4 are the task-driven form; adding C5 is open-ended curiosity.
- It proposes four black-box behavioral probes (§6.1) for C1–C4. **There is no
  proposed probe for C5.**
- It claims that *current* LLM agents “do not explore curiously” and that few
  can satisfy the commitments meaningfully, while limiting the verdict to
  “curiosity has not been demonstrated, not that the system is not curious.”
  It does not claim impossibility.
- The only remark about intrinsic signals is secondhand from cited WorldLLM
  work: prediction error performed best and “a learning-progress variant
  underperformed for estimation reasons.” No numbers are given.

## What is our interpretation, not the paper's finding

- The mapping from C1–C5 to Gochujang's tables, tools, and budgets is **ours**.
- The curiosity score in the proposal (reducible probability × uncertainty
  reduction × discriminating power × explanatory value × connection potential /
  cost) is **our experimental starting point**, not the paper's formula. It is
  deliberately simplified in M1: a plain expected-learning-progress / cost
  ranking with logged components, pending observed behavior.
- The noise-floor / reducible-vs-irreducible surprise classification is ours.
- The C5 origin audit (every admitted question cites observation ids; a blind
  wander generator) is our operationalization. The paper offers no C5 probe.
- “Learning progress may beat prediction error” is an **open question Gochu can
  measure**, not a result we may assume.

## Consequences for implementation

- C1/C2 are measured on a synthetic world with known ground truth and held-out
  actions. The harness self-test (`gochujang eval synthetic`) demonstrates the
  scoring machinery with a linear predictor; it does **not** show the 27B agent
  satisfies C1/C2.
- C3 is not self-reported. The harness records the chosen action and post-hoc
  realized error reduction. A predicted-vs-realized correlation and an ablation
  remain future work.
- C4 is not claimed until a context-wiped session retains an improvement.
- C5 is not claimed until question origins are audited and a blind wander run
  produces viable, observation-grounded questions.
- Documentation must say “not demonstrated” where that is the case.
