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
