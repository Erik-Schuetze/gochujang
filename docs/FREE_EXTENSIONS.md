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
