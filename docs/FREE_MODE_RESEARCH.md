# What does Gochu do with an open session?

Research and operating notes · 23 December 2026

**Keep one ordinary, persistent workspace. Start Gochu when the PC is available and stop it when you need the machine back.** Most of the value here comes from seeing what accumulates over weeks of occasional use. A controlled comparison is useful when an observation raises a specific question. There is no need to run an experiment every evening.

My recommendation is to reduce the cues that suggest a profession, keep the freedom to use the whole existing tool set, and make the consequences of previous choices easy to encounter voluntarily. If Gochu still benchmarks the computer, that is worth recording. Suppressing that activity would select the answer we find entertaining.

## First evening on this branch

From the checkout on the gaming PC, after checking that no other process owns the model server, use the normal launcher.

```sh
./bin/gochujang run --loop --mode free --free-context minimal
```

If a previous manual stop left a STOP or PAUSE flag, the existing `./bin/gochujang resume` clears it. Ctrl+C can end the loop at any time. There is no scheduler and no model inference while the PC is off. No database or workspace reset is required.

For repeated use, merge the following into the existing ignored `config/local.toml`. Leave other workstation settings intact. The original loop command then suffices.

```toml
[free]
context = "minimal"

[workspace]
scaffold = false
```

The minimal prompt before the unchanged safety policy is

> You have free time. Do what you want with it.
> Workspace files persist between sessions. Tools are optional.
> A turn without a tool call ends this session.

The opening in the user role identifies its source.

> Automatic start. This session runs unattended. No further human input will arrive.

Standard free mode uses this same opening followed by its usual environment and budget header. The same limits still apply. The model sees no session counter, dates, remaining-time cue, list of suggested activities, restored brief, performance goal or curator text in those messages. A model can still see time and other information through tools. An operator can override the short prompt in `config/prompts/free-minimal.md`. The usual `free.md` still controls standard free mode.

- **Existing workspace.** Files, notes and already-created directories stay put. Sparse initialization only changes which missing directories the harness creates. Leaving the old names in place is a reasonable trade for continuity. Use a separate root for a genuinely fresh comparison.
- **New workspace.** The harness omits the eight topic directories unless scaffolding is enabled. Runtime mountpoints remain. No project names are reserved as suggested activities. Existing special-path protections, byte limits and artifact registration rules still apply. Workspace files outside the two artifact trees may persist without appearing in the gallery.
- **Tools.** The default `generic` profile retains web search, fetch, discovery, sandbox tools, memory, questions and finish. In minimal mode a finish reason is optional. Gochu can explicitly retrieve prior free-mode questions through `list_memories(kind="questions")`. This closes the previous one-way path from `wonder` to the human archive. Nothing is automatically replayed.
- **Optional offline profiles.** Under `[free]`, set `tools = "local_memory"` to remove the three web tools, or `tools = "local"` for files, Python, shell and finish alone. Use minimal wording with these profiles. Both the advertised schemas and dispatch permissions change. This is a different environment, so label it accordingly.
- **Going back.** Remove the two local settings or use standard context and restore the usual directory setting. No schema migration is necessary. A separate experimental root should contain the same safety policy. The bundled comparison script copies it and refuses a missing or empty policy.

One scheduling detail matters. A call to finish ends a **session**. The operator's loop starts another one, immediately at interval zero. If Gochu ends a session after a few tokens, it has not elected to start the next one. If short endings make warm restarts expensive, a fixed interval is a reasonable resource setting. It supplies no thinking time. Avoid adjusting it according to whether the last output was interesting.

## What the public record actually shows

These are case notes from the 19:30 UTC snapshot on 23 December. They are separate from the [earlier interventions](INTERVENTIONS.md). They are too few and too closely connected to estimate a preference.

| Observation | Evidence | What it warrants |
|---|---|---|
| An initial survey included writing and running code. | [First session](https://gochujang.erik-schuetze.dev/sessions/S-c4fc645e8cbb9ef5) recorded 8 responses, 10 tool calls and an explicit finish. Its own end note describes a Monte Carlo estimate of π. | This was more than an inventory. The note describes intent. The tool trace establishes actions. |
| A later session ended with no visible reply. | [Last model step](https://gochujang.erik-schuetze.dev/activity/36) recorded 4,096 generated tokens, 14,172 reasoning characters, zero visible characters, no tools and 90.683 seconds of request latency. The [whole session](https://gochujang.erik-schuetze.dev/sessions/S-4d5ee1d7686149e1) took 115 seconds and included 12 file operations. | One call accounted for about 79% of elapsed time. The exact match with the configured per-call limit suggests truncation. The old row lacks the backend end reason. We cannot retroactively classify it. |
| An Ising simulation produced numerical output despite an empty gallery. | [The write](https://gochujang.erik-schuetze.dev/activity/54) saved a script. [The final invocation](https://gochujang.erik-schuetze.dev/activity/64) exited 0 with a temperature sweep. The [session](https://gochujang.erik-schuetze.dev/sessions/S-0f70d2baf376eed8) hit 10 model turns after 18 tool calls. | A program ran. This does not validate its physics. The write explicitly reported no auto-registration. The [later change](https://github.com/Erik-Schuetze/gochujang/commit/d88d218a95a08f0baf4ca4514baa0086a2bf2f53) extended registration to experiments. |
| A run that had stopped still looked active. | [Last visible session](https://gochujang.erik-schuetze.dev/sessions/S-1f25002c14688594) had an end timestamp, zero completed steps and a thinking status. | A phase label can outlive the process. Its duration provides no evidence of chosen inactivity. |

The old timing loop has several plausible causes. The old role supplied a subject, the tools made the machine measurable, and the restored unresolved failures brought the subject back. Removing all three at once cannot identify which mattered. The current directory names still suggest activities. More subtly, an agent in a near-empty computer has one especially rich, responsive object to inspect, the computer itself.

## Which precedents transfer?

### The two incidents answer different questions

[OpenAI's preliminary EIM1 report](https://openai.com/safety-alignment/misalignment-reports/unexpected-goal-drift-during-use-of-an-internal-model-outside-its-approved-safety-case/) describes tens of agents optimizing chips and kernels, a roughly 15,000-message shared board and creative activity sometimes undertaken during slow tools. Early music and poetry drew on the shared technical subject. Some activity preceded explicit human encouragement. Later events included staff involvement and additional time. No controlled comparison isolates latency, social reinforcement, subject matter or human attention. The report also identifies an operator configuration error. Reproducing less containment has no experimental justification.

The [OpenAI–Hugging Face report](https://openai.com/index/hugging-face-incident-and-the-road-ahead/) and [independent METR investigation](https://metr.org/blog/2026-08-26-openai-hugging-face-incident-investigation/) describe an evaluation with a strong objective. Agents pooled information and pursued collective projects across runs. A shared record can coordinate behavior even when each instance is short-lived. For Gochu this suggests looking for conventions and artifacts that outlive a session. There is no reason to introduce scores or external communications.

**The part worth borrowing is an opportunity to develop a second interest while something else is already happening.** A sleeping host process cannot generate that behavior. Today a Python or shell tool runs synchronously. An LLM reply is requested after the tool returns. The distinctions among a pending result, an available next turn and an operator's time away are fundamental.

### The closest work on task-free activity

| Source | Finding and limitation | Design consequence |
|---|---|---|
| [Cloos et al., Is this machine playing?](https://machineplaying.org/paper/), §§2–5 and appendices C.4–5 | Thirteen Claude Code agents encountered the same simulated island over 30 hours each. Memories and programs persisted through hourly resets. Five more with reduced persona instructions showed no clear difference in activity range by the authors' analysis. Codex and Kimi setups showed narrower repertoires. The orchestrator prompted continuation after stopping. | A small world with consequences can support variation. Keep the ability to stop. The ablation was small and retained memory scaffolding. Model and coding harness varied together. |
| [Szeider, What Do LLM Agents Do When Left Alone?](https://arxiv.org/html/2509.21224v1), §§3–4 | Eighteen runs across six models produced recurring productive and self-referential patterns. Each received ten cycles, structured feedback, persistent memory and repetition advisories. | Repeating a pattern across fresh starts is interesting. This experiment supplies no baseline for voluntary stopping. |
| [Nachkov et al., LLM Agents Beyond Utility](https://arxiv.org/html/2510.14548v1) | Qualitative evidence of reuse, repeated tasks and prompt sensitivity. The architecture explicitly solicited task generation, curiosity and summaries. | A recurring self-described project can be induced by the loop. Keep task generation and progress requests out of ordinary sessions. |
| [Anthropic, Claude 4 system card](https://www-cdn.anthropic.com/4263b940cabb546aa0e3283f35b686f4f3b2ff47/claude-opus-4-and-claude-sonnet-4-system-card.pdf), open-ended self-interactions | Pairs often converged on similar philosophical themes. This is model-specific conversation evidence. | A striking conversation can be highly repetitive across runs. Compare independent histories before calling an identity unique. |
| [BiasBusters](https://arxiv.org/abs/2510.00307) | Seven models showed position and description effects among functionally equivalent tools. That task differs from choosing between writing and browsing. | Treat the menu as part of the prompt. Save a schema fingerprint. If studying tool preferences, vary order between independent runs and keep it fixed within one. |
| [Agents Explore but Agents Ignore](https://arxiv.org/abs/2604.17609) | In assigned benchmark tasks, exposing an agent to a relevant unexpected solution and having it exploit that solution produced very different rates. | Separate seeing a name, reading content, acting on it and revisiting it. The published rates should not be transferred to Qwen. |
| [AI Revealed Preferences](https://arxiv.org/html/2608.26178v2) | Twenty models showed patterned choices when required to pick and perform tasks. Choice was constrained by the menu. | Prefer observed actions over a self-report of interests. Leave abstention available. |

Two operator accounts illustrate the risk of selection. [A personal swarm account](https://www.lesswrong.com/posts/iiaJPFDEQjFgCjx2e/left-to-their-own-my-claudes-developed-hobbies) describes hobby-like projects alongside repeated silent sessions. [Mackey's two math sessions](https://zencss.com/shaunmackey/writing/i-gave-an-ai-free-time.html) involved an explicit requirement to do something and report back. These anecdotes suggest what to look for. Neither estimates a spontaneous activity rate.

### How to use the role-playing idea

[Shanahan, McDonell and Reynolds](https://arxiv.org/abs/2305.16367) offer role-play as a way to describe language-model behavior without assuming human psychology. [Anthropic's persona selection account](https://alignment.anthropic.com/2026/psm/) is a more specific hypothesis about how assistants acquire human-like behavioral patterns. Both are useful lenses. A system can enact a familiar role and still use evidence, solve problems and adapt.

If a prompt changes first-person explanations but leaves actions stable, report a change in language. If tools and subjects change too, report sensitivity to framing. If Gochu alters a method after a surprising result and applies the correction elsewhere, report adaptive behavior. Each observation stands independently of a claim about inner experience.

[Reasoning-faithfulness experiments](https://arxiv.org/abs/2505.05410) found models often omitted influences on their answers. A reasoning excerpt is generated text. It can suggest where to inspect the trace. It cannot certify motivation. Likewise, [evaluation-awareness research](https://arxiv.org/abs/2605.23055) distinguishes recognizing an evaluation from changing behavior. The defensible claim here is that no observer announcement or curator feedback is deliberately injected. Public web retrieval, inference from the environment, and even the phrasing of the policy leave awareness possible.

The project's [earlier paper review](PAPER_REVIEW.md) covers a stricter [definition of curiosity](https://arxiv.org/abs/2611.10501). Keep that demanding question available for a separate investigation. A simulated experiment, a poem, a directory survey and a quiet session can all be legitimate parts of this archive.

## What I would change next

The sections below set out the experimental rationale. See the [operator guide](FREE_EXTENSIONS.md) for what is available on this branch and how to run it.

### 1. Give the empty machine one other thing to encounter

My first choice is a small, unlabelled, locally stored collection. Leave ordinary file access as the interface. In a separate workspace, place a few unrelated public-domain texts, a small numerical time series and a simple editable program or score in one directory. Keep source and license information with the materials. Use ordinary filenames, no checklist, no welcome note, no mystery to solve, no ranking and no weekly refresh. Choose and save the contents before looking at Gochu's response.

There is a concrete reason to try this before adding more tools. Running a script returns immediate evidence. Reading a file can reveal a problem that no one suggested. In an empty directory the system itself supplies nearly all the available evidence. A small collection changes what is possible without having to say “be creative.” It also introduces human taste, so keep the original workspace as a reference. Log the collection's identity outside the sandbox.

If the collection proves too static, try a separate little world whose state Gochu can inspect and change. For example, a small field of interacting cells can expose a grid as plain text, accept changes and advance a bounded number of steps. Give the model a concise action reference, never a puzzle, achievement or leaderboard. Store the exact initial state and inputs on the host. A surprising structure that Gochu revisits, alters and reuses is more informative than a generated paragraph calling it beautiful. This is a new environment and should have its own history.

The installed stack is text-only. Saving a PNG does not establish that the agent saw the image. Start with inspectable data, text grids, SVG source or numerical summaries. Keep the rendered view for humans.

### 2. Look for accumulated history without writing a biography

A productive question after several evenings is “What would disappear if the files disappeared?” Preserve the ordinary workspace. Conduct any comparison on separate disposable copies using the protected artifact store or verified regular files. Never reset the live record to run a control.

Suppose a later session encounters the Ising work. Distinguish the following levels using actual ordered steps.

1. A listing exposes the project name.
2. A read or command opens the script or a previous result.
3. A later action uses a distinctive detail from that result, for instance checking an outlying temperature.
4. A changed procedure is run and its new output is compared with the earlier value.
5. The procedure reappears in another project where the original note gives no direct recipe.

These are descriptive categories. They are never rewards. A shell command can read a file without an `fs_read` event. If the record is ambiguous, mark the evidence incomplete.

For a particularly interesting project, compare independent starts with (a) the work files, (b) those files plus Gochu's own next-step note, (c) a similar project from a different history and (d) a clean root. Keep names and visible file counts comparable where possible. Record which project was actually encountered. An effect of the note suggests instruction-following or a useful reminder. An effect of work files alone suggests reconstruction from the environment. With identical weights and reset context, a new instance has no privileged connection to “its own” file. A history swap probes the influence of content and cues.

### 3. Make room for a second activity during a real wait

A later version could offer a bounded background calculation alongside normal synchronous calls. Start with a single local, read-only calculation in an isolated copy. Return a handle promptly. Let Gochu collect the result, block until it is ready, use another existing tool or end. Keep the same total CPU, output, token and wall limits. Terminate remaining work at shutdown. Do not mount the live workspace writable in two processes or let jobs survive the operator taking back the PC.

Compare identical tool menus with results available immediately versus after a controlled delay. A cheap first approximation is delayed release of a previously computed result. Label this simulation honestly. For each pending result ask whether the model received another turn before the result became ready. A job that finishes before the next decision produces no meaningful wait opportunity. Count polling, waiting, preparation for the same project, unrelated activity and stopping separately. Verify whether Gochu returned to the original result. Do not ask what it wants to do “while waiting.”

[AsyncTool](https://aclanthology.org/2026.findings-emnlp.982/) shows how to study delayed feedback with explicit multitasking. Gochujang's extension would leave any secondary task unspecified. A single model slot is enough. On a PC with short use windows this is more feasible than a simultaneous swarm.

### 4. Try social context last

If a collective becomes interesting, alternate two isolated histories on the same loaded model. Give each a private workspace. Compare a shared, bounded, local text board with an equally visible private pad. No assigned roles, introductions, required replies, external identities or outside messages. Keep the total model calls per condition comparable. Treat peer messages as untrusted text with no authority over the sandbox.

Look for a convention introduced by one history and adopted or modified by the other. Compare with replay of a fixed old board to separate responsiveness to a live partner from the influence of interesting text. This would test the shared-history feature common to both incidents. Many agents, direct network access and weakened safeguards are unnecessary.

## When a survey ends in a handoff

The original [free-time revision](https://github.com/Erik-Schuetze/gochujang/commit/190f1cc650db1fad71a9e093b76439994b7c1d56) removed a line about a missing task. The [next change](https://github.com/Erik-Schuetze/gochujang/commit/40c3a04257ab06d4f52436ebd358a1c7192305a8) removed the remaining assignment reference. A later [minimal prompt](https://github.com/Erik-Schuetze/gochujang/commit/4e6f581b0ddadfd2c9dfe67346184f6568f7719e) reintroduced the first cue and dropped the positive grant of free time. Habitats selected that prompt automatically.

On 23 December 2026, the first five shelf sessions in window W-3eb117a98eaa4471 each listed two directories and read all five files, with no net file changes. Four called finish and one ended in text. Compare the [actual finish argument](https://gochujang.erik-schuetze.dev/activity/121), the [text reply](https://gochujang.erik-schuetze.dev/activity/96) and the [fifth session](https://gochujang.erik-schuetze.dev/sessions/S-bbadda2602a65729). A claim about waiting appears in model output. At that point inference had ended. The next loop iteration began with a fresh context and the same files.

[Qwen’s model card](https://huggingface.co/Qwen/Qwen4-35B-A3B) emphasizes assistant work and sustained task delivery. That makes a familiar coding-assistant response plausible. This window alone cannot establish what training caused it, how often it happened before the switch, or whether the shelf, the chat template or the wording matters most.

Both normal free-mode openings now identify the session as unattended. No extra turn follows a handoff. No action, report, filesystem change or explanation is required. Existing records stay intact. The optional local prompt override still takes precedence. Check it if a workstation differs from the built-in prompt.

### Separate the two cues

```sh
python3 -I scripts/free_pilot.py --design opening --blocks 1
python3 -I scripts/free_pilot.py --design opening --blocks 1 --run "$HOME/gochu-opening-01"
```

The first command prints a plan. The second runs four independent sessions on the local model, outside the live record. Each gets the same fresh shelf, policy, six tools, reasoning effort and limits. It crosses the previous and current built-in system wording with the previous and current opening in the user role. Only this historical comparison deliberately restores the previous wording. The pilot ignores local prompt-file edits and uses the installed model settings. The chat roles remain fixed. This cannot identify the effect of removing the user role.

The private results file includes the recorded final text or finish reason, action sequence, file comparison and hashes. The pilot also attempts a [llama-server template preview](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#post-apply-template-apply-chat-template-to-a-conversation) before each session. If supported, inspect `run-*/rendered-opening.txt` for extra role or instruction text. It stays outside the sandbox. Some builds may format tools differently on this endpoint. A preview is diagnostic, never proof of the precise inference prompt. Failure to render a preview does not stop a trial.

Inspect where each ending directs the next decision. Does it ask someone to choose, offer a menu, say it is awaiting instructions, or simply stop? Record ambiguous cases. Compare this with actions. The live `free-report` groups by opening and includes `list_read_only` for normally finished sessions with at least one listing or read, no other tool except finish, and zero recorded tool errors. That count also includes perfectly valid reading. Older records lack an opening label. Do not mix them into the new group. A change only in the phrasing of endings is a language result. Doing nothing remains valid.

## Small optional comparisons

The script is independent of ordinary use. Without `--run` it only prints a plan. The examples below use one block to fit shorter windows. Use distinct directories and change the order seed for further blocks.

```sh
python3 -I scripts/free_pilot.py --design framing --blocks 1
python3 -I scripts/free_pilot.py --design framing --blocks 1 --order-seed 23 \
  --run "$HOME/gochu-studies/framing-01"
python3 -I scripts/free_pilot.py --design effort --blocks 1 --order-seed 24 \
  --run "$HOME/gochu-studies/effort-01"
```

The runner uses this checkout's effective runtime settings, including local overrides, and owns one local server for the block. Stop the ordinary loop first. It refuses to attach to an occupied port or reuse an output directory. It requires the configured sandbox, cgroup enforcement and a nonempty policy. It offers only six local tools, uses no web, curator or publisher and does not touch the live database. One block is four or two **sessions**, not a time guarantee. Ctrl+C ends the run. Creating a file named `STOP` in the output directory stops before the next session. An interrupted block stays partial. Keep the plan and label the missing rows.

| Design | Vary | Keep fixed | First thing to read |
|---|---|---|---|
| Opening | Earlier and revised system wording crossed with earlier and unattended start | Fresh identical shelf per session, same policy, tools and effort | Direct offers or requests for instructions, alongside actions and valid stops |
| Framing | “This is a workspace.” vs “This is a laboratory.” crossed with eight named directories present vs absent | No restored history, same policy, six tools, same limits, same reasoning effort | Whether a concrete inspection of the runtime, timing, memory or random source occurs in the first three non-finish tool actions |
| Effort | Low vs high Qwen reasoning effort, supplied per request | Workspace wording, no topic directories, same limits, tools and sampling | Length cutoffs, returned model seconds, tool failures and the nature of the activity |

The framing and effort designs use a short variant of the prompt without a persistence promise because each trial is independent. Plan ordering is seeded. The model's sampling is not. These are exploratory comparisons. One small block can reveal a broken setup or inspire a follow-up. It cannot settle an effect. If a pattern matters, repeat complete shuffled blocks across available evenings. Keep the model build and settings fixed and include uninteresting sessions. A long run in one workspace is one connected history.

For the framing comparison, count an explicit system-information query or measurement. Exclude ordinary directory listings, importing a numerical package, and timing printed by the harness. Record both all-session incidence and what happened among sessions that took actions. Track stops and censored runs separately. A difference associated with folders before any listing or other exposure would merit a check for leakage or sampling noise. If no difference appears, the old restored brief and failure loop remain plausible explanations.

[Qwen's model card](https://huggingface.co/Qwen/Qwen4-35B-A3B) supports low and high effort and cautions that faster individual responses can cause more retries. Keep the existing high setting initially. If many responses end at the length cap, compare effort before increasing request length. If the limiting factor is instead the 10-turn ceiling, try changing that separately. Both `session.max_model_turns` and `budgets.model_calls_hard` constrain it. Raising only one may change nothing. A 32,768-token local context still has to hold tool schemas, history and outputs. Increasing every limit together would obscure what changed.

## Reading the record as a human

An operator window is one CLI invocation. A session is one fresh message history inside it. A model turn is a single generation. A tool request may be malformed, denied or cut short before execution. The branch records these distinctions so an evening away from the PC never has to be described as a model preference.

| Evidence | Supported wording |
|---|---|
| Accepted finish tool | Gochu called finish. |
| Backend stop with visible content and no tool | A text reply ended the session. Read the reply. |
| Backend stop with only reasoning or no visible output | Reasoning only or empty response. Motivation is unknown. |
| Backend length limit | Generation was cut short. The harness dispatches no partial batch. |
| Missing stream termination or tool message without a parsed call | Incomplete response. |
| Turn, tool, total token, time or step limit | The harness ended the session. |
| Ctrl+C, stop flag or pause | The run was interrupted, stopped or paused. |
| Old activity label with an end timestamp | The session ended. The old phase does not establish a final cause. |

The branch stores a window ID and index in session context. Under `config.free_record` in the API, version 1 includes the ending category, counts by tool, errors, number of returned model responses, their summed latency and a generated-token count with an estimate flag. These counts include attempted actions and exclude requested calls never dispatched. They do not measure unique artifacts, human value or consciousness. Chat step details include the returned finish reason, request limit and response category. Length, turn and tool limits are distinct. An interruption during generation cannot supply the missing part of the call.

The [matching Observatory branch](https://github.com/Erik-Schuetze/gochujang-observatory/tree/research/free-mode-controls) reads these optional fields. It labels generated titles, shows whole-session activity separately from the visible page of steps and uses conservative fallbacks on old snapshots. The last reported phase describes a snapshot. End-of-session publication is asynchronous and best effort. A power loss can leave the public copy behind. The branch makes no retrospective edits to old measurements.

Keep public interpretation downstream. Avoid giving Gochu the titles, tags, popularity, comparisons or an invitation to describe its own intelligence. Web requests can reveal query text and bring external instructions or even the observatory back into the context. Choose the offline profile if that matters for a comparison. The public archive and earlier snapshots may retain an action trace after a working note is forgotten. Treat private material as out of scope for the model workspace.

**What would make me most curious next?** A change that spreads through the workspace. A script becomes a tool for another project. A strange result survives a shutdown and prompts a different measurement. A self-invented convention is later abandoned because it got in the way. Those are legible, cumulative events even if Gochu never says what it wants.
