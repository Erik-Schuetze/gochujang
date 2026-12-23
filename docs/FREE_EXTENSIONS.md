# Optional free-mode studies

The normal loop is unchanged. All switches here are for `run --mode free`. They add no recurring tasks, check-ins, model calls, scheduler or automatic summaries for Gochu. The ordinary session limits, policy, sandbox, operator controls and post-session publication still apply. Use one command at a time. Stop with Ctrl+C and run the same command on another evening.

## 1. Different surroundings

```sh
./bin/gochujang run --loop --mode free --habitat shelf
./bin/gochujang run --loop --mode free --habitat empty
./bin/gochujang run --loop --mode free --habitat field
```

Start with the shelf. Leave it alone for several sessions, including quiet ones. Compare with empty over similar amounts of returned model tokens and several PC windows. Choose the order before looking at outcomes. A second session in the same workspace has history. It is not a second independent first encounter.

Each command selects a separate persistent directory under `state/habitats/<kind>/lab`. The usual `lab/` stays separate. All three use the minimal framing, no topic directories, local file and compute tools plus finish. There is no web or shared SQLite memory interface. Use the existing ordinary free loop for the full menu. Do not mix the mock demo into a study.

| Starting condition | Initial material |
| --- | --- |
| empty | Only runtime mountpoints, hidden from directory listings |
| shelf | Two original fragments, synthetic track coordinates, an ABC score and provenance under /shelf |
| field | A text grid and editable Python implementation of Conway's Life on a torus. Running field.py prints the next grid. Passing --save writes it. |

The initial contents are fixed in [habitat.py](../src/gochujang/habitat.py). The original texts, data and melody are offered under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). The program inherits the project license. The program runs only on request through the normal sandbox. No automatic ticks, refresh or replacement of deleted files. Installation is staged under the session lock. Back up the entire habitat including its adjacent manifest when moving a PC. A manifest mismatch stops initialization without overwriting the workspace.

The Observatory's session page uses `free_record.habitat`. The hash identifies the starting collection, never the current state. First use denotes installation, even if the first model request failed. Counts refer to successful direct calls at the original names, even after edits. Inline code and indirect reads are invisible to these counts. Check the step trace for context. A listing says nothing about whether the model noticed an entry. Use the existing deployment and snapshot workflow for the matching Observatory branch. Keep private state directories off the web.

## 2. What carries over

```sh
./bin/gochujang run --loop --mode free --habitat shelf --history
./bin/gochujang run --loop --mode free --free-context minimal --history
```

The second command observes the ordinary persistent lab with its existing tools. Neither command supplies the model with a history. Enable this early and consistently if you want links between evenings. The first run can measure encounters with files that predate recording, but cannot attribute them to a session.

The observer compares regular files at session boundaries, by relative path and byte digest. A private, atomically replaced `continuity.json` beside each workspace stores path digests, content digests and session IDs. Only counts, step numbers and links to earlier sessions appear in `free_record.history`. Filenames and file contents can still be public in ordinary tool traces and curated artifacts. The index is observational, never a backup.

* A listing counts distinct starting file names returned by fs_list. The model may only receive a truncated result.
* An encounter requires a successful direct read or file-based execution with the starting bytes confirmed immediately afterwards. A read may be partial. A self-modifying run can be missed.
* Revision requires a read followed by a direct, byte-changing write at that path. The next level requires a successful explicit path run matching that written version. These are counts of distinct paths. A read of one's new output alone does not count.
* The first twelve encountered paths have ordered evidence by step number. A link points to a recorded session with a net change producing the matching path and bytes. A restored identical file can be indistinguishable. Intervening unobserved edits break attribution when the bytes differ.
* Net changes include indirect writes. Renames appear as removal plus creation. Shell snippets and Python imports can hide reads. A later method, comparison or transfer to a different project still needs human inspection.

The scan skips symlinks and reserved mounts. A special file, failed scan, private index error or exceeded bound yields an incomplete comparison. Limits are 4,096 regular files, 8 MiB each, 64 MiB per scan and 64 MiB of direct verification per session. A missing comparison never becomes a zero. The index cannot influence tool results.

For a follow-up, use disposable checkouts of the same commit with separate state. Compare an empty root, a copy of selected verified project files, those files plus a note already written by Gochu, and work from a different history. Keep tool menus and framing fixed. Exclude host state, symlinks and special files. Never reset a living workspace. Check the actual read steps before attributing an effect to a note. These comparisons are manual and no workspace is cloned automatically.

## 3. Real and controlled waits

```sh
./bin/gochujang run --loop --mode free --background live
./bin/gochujang run --loop --mode free --background immediate
./bin/gochujang run --loop --mode free --background delayed
```

Append `--free-context minimal` or the same habitat flag as desired. These commands reuse the selected workspace. For independent comparisons use separate checkouts with matching initial files. The live option returns a handle while computation proceeds. Both controls finish computing before returning the handle. Immediate releases the result then, delayed holds it for another 30 seconds. The latter is a simulation. The same four tool descriptions are visible in every condition.

* `job_start(code, input_path?, timeout_s?)` submits up to 16 KiB of Python with an optional copy of one regular file of up to 1 MiB. It sees /job.py and optionally /input in a fresh read-only root with the usual runtime mounts and disposable tmpfs. There is no live workspace, network or job output file export.
* `job_status(handle)` checks availability. `job_collect(handle, wait=false)` consumes a ready result or returns pending. Passing true waits inside the remaining session budget. `job_cancel(handle)` discards or stops the job. No reminder, forced collection or final turn.
* One outstanding handle, at most two submissions per session. A computing job occupies the foreground Python and shell slot. Normal file tools remain usable. All calls spend normal tool budget. A job has at most 60 seconds, subject to the existing sandbox wall cap and remaining session time. The same process, memory and CPU settings apply. Aggregate cgroup containment is mandatory for jobs. Captures are capped at 8 KiB per stream or the lower configured limit, then shortened for the model.
* Pause, stop, session close and Ctrl+C request cancellation and join the worker. A pending worker checks the stop flags during sandbox polling. Cleanup can take additional time. No daemon or saved job queue. The original workspace is never mounted in the worker.

Read `free_record.background` and the model step fields `job_pending_at_start` and `job_pending_at_return` together. A returned turn that started pending may end after release. Count actual opportunities before interpreting no overlap. Other calls count permitted non-job tool attempts while still pending from a subsequent response, excluding finish and same-response submissions. They may be preparation for the original activity. Inspect the trace before labeling them unrelated. A collected result can be an error. Cancellation or disposal of a pending result does not establish whether the underlying code would have succeeded.
