# Runbook

## Build and verify the Go executable

For a source checkout, use Linux with Go 1.26 or later. The launchers
in `bin/` cache a static executable under `$XDG_CACHE_HOME/gochujang`
(default `~/.cache/gochujang`) when the installed build is missing or
older than its inputs. The systemd units use these same launchers.

For a service or a host without Go, preinstall the executable before
making the checkout read-only. Download the `gochujang-linux-amd64`
artifact for this revision from the test workflow and extract its ZIP.
On Linux amd64, run the following from the repository root with the
tar archive in the current directory.

```sh
mkdir -p build
tar -xzf gochujang-linux-amd64.tar.gz -C build --touch gochujang
./bin/gochujang --version
```

An explicit `GOCHUJANG_BINARY=/absolute/path/to/gochujang` takes
precedence. Update that executable when switching branches. Use a
writable `GOCHUJANG_ROOT` for live research and a separate read-only
API service account where appropriate.

To build and test from source, run

```sh
CGO_ENABLED=0 go build -mod=readonly -trimpath -o build/gochujang .
(
  export GOCHUJANG_ROOT="$(mktemp -d)"
  export GOCHUJANG_PUBLISH_DISABLE_TRIGGER=1
  build/gochujang init
  build/gochujang eval synthetic
  build/gochujang run --mock
  build/gochujang api --check
  build/gochujang publish --dry-run
)
```

This creates an isolated project with embedded defaults. The mock session
uses a fixed experiment fixture. It does not exercise a live model or prove
that the sandbox works on your host. Before a live session, install the
configured llama-server and model, Bubblewrap, util-linux (prlimit), and
the systemd user services used for resource limits. The guest tools still
use Python 3 and a shell inside Bubblewrap. Run `doctor` and `probe` on the
target workstation. The API and publisher need no Python installation.

For an existing installation, stop writers and retain a consistent backup
of `state/`, `lab/` and local configuration before switching implementations.
Keep the publisher identity and sequence. Test against a copy with automatic
publication disabled first. The harness uses the existing SQLite schema and
upgrades earlier records on initialization. Historical run reports and
measurements in this repository describe the original workstation.

## Operator commands

```sh
./bin/gochujang init
./bin/gochujang doctor --json
./bin/gochujang probe                 # owns :8083, measures the stack, writes docs
./bin/gochujang eval synthetic        # C1/C2 scoring machinery, no GPU
./bin/gochujang run --mock            # deterministic plumbing session
./bin/gochujang run --once            # one real open-ended session on Qwen4
./bin/gochujang run --once --mode free    # minimal prompt, generic tools, no restored brief
./bin/gochujang run --batch 4 --interval 0   # four sessions, one warm server
./bin/gochujang run --loop --interval 1800   # until Ctrl+C, STOP, or PAUSE
./bin/gochujang status
./bin/gochujang trail --limit 10
./bin/gochujang journal               # model text + truncated reasoning excerpts
./bin/gochujang recover --session ID  # recover a rejected checkpoint from steps
./bin/gochujang research questions
./bin/gochujang research theories
./bin/gochujang research experiments
./bin/gochujang artifacts                 # preservation + publication decisions
./bin/gochujang artifacts verify --recover # verify blobs; recover matching originals
./bin/gochujang artifacts curate          # bounded curation (usually automatic)
./bin/gochujang titles --limit 4         # backfill post-session titles (usually automatic)
./bin/gochujang memory "query"
./bin/gochujang pause | resume | stop
./bin/gochujang watch
```

Observatory API (read-only, independent process):

```sh
./bin/gochujang-api --check                    # config + database availability
./bin/gochujang-api                            # 127.0.0.1:8091, no token
./bin/gochujang-api --init-token               # state/api.token (0600)
./bin/gochujang-api --host 0.0.0.0 --allow-network 192.0.2.0/24
TOKEN=$(cat state/api.token)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8091/v1/health
```

Full contract: `docs/API.md`; OpenAPI: `docs/openapi.json`. The API never
starts/stops sessions or the model server. On a host service use
`deploy/gochujang-api.service`. If the database is missing or locked the API returns
503; Gochu itself is unaffected.

Replica mode over a replicated generation (the same binary):

```sh
./bin/gochujang-api --mode replica --replica-root /data --check
./bin/gochujang-api --mode replica --replica-root /data --host 0.0.0.0 --port 8091
```

A non-loopback bind requires `GOCHUJANG_API_TOKEN` (or a 0600 token file). See
`docs/OBSERVATORY_INTEGRATION.md` for the `/data` layout and `current.json`.

## Renaming from gochu to gochujang

The project is **Gochujang**; the agent/pet is **Gochu**. Project identifiers
use `gochujang` (package, CLI, config, state DB, env prefix, API key, images,
k8s resources, domains). The SQLite schema did not change.

If you are preserving data created by the old `gochu` name:

```sh
mv state/gochu.db state/gochujang.db
mv config/gochu.toml config/gochujang.toml
mv ~/.config/gochu ~/.config/gochujang
# edit ~/.config/gochujang/publish.env:
#   GOCHU_PUBLISH_* / GOCHU_INGEST_TOKEN -> GOCHUJANG_*
#   GOCHUJANG_PUBLISH_URL=https://gochujang-ingest.erik-schuetze.dev/v1/ingest
mv state/gochu.db-wal state/gochujang.db-wal 2>/dev/null || true
mv state/gochu.db-shm state/gochujang.db-shm 2>/dev/null || true
```

New commands are `./bin/gochujang`, `./bin/gochujang-api` and
`./bin/gochujang-publish`; the overnight runner is
`./bin/gochujang overnight` and reads `GOCHUJANG_NIGHT_*`. The original
`./scripts/gochujang-overnight.sh` path forwards to this command. Run
`./bin/gochujang overnight help` for limits and controls. Stop any previous
Bash runner before switching versions so the Go worker can verify its own PID.
 Existing
`state/publish/` state should be preserved if you keep publishing the same
source sequence. Rebuild the Gochujang API/publisher and the Observatory images
before the cluster cutover; the wire key is now `gochujang`, the sync header is
`X-Gochujang-Size`, and snapshot paths use `snapshot/gochujang.db`.

## Local configuration (gitignored)

Tracked `config/gochujang.toml` holds portable defaults only. Put host/LAN
values in `config/local.toml`, which is ignored by git:

```sh
cp config/local.toml.example config/local.toml
chmod 600 config/local.toml
# edit [web].searxng, [api].allowed_networks, etc.
```

`config/local.toml` is merged after `gochujang.toml` and before validation; its
effective values are included in the session config hash but are not published.
The example file uses RFC 5737 documentation addresses only.

## Qwen4 model stack

Gochu owns a Qwen4-35B-A3B server on `127.0.0.1:8083` for the duration of one
session. It loads ~36.2 GB of UD-Q4_K_XL weights plus a Q8_0 MTP head, so the
first load is slow and the card is nearly full during a session.

Before the first run:

```sh
pgrep -af 'Qwen4-35B-A3B'                 # expect nothing: no download in flight
stat -c '%n %s' ~/models/qwen4-35b-a3b-ud-q4kxl/*.gguf
# 24,719,106,144 and 11,520,258,240 for the two shards; 2,006,805,984 for MTP
./bin/gochujang doctor --json                 # model/shard sizes, b13335, embedded template
```

`doctor` fails on a partial download because `config/gochujang.toml` pins
`model_size_bytes` per shard. A missing `draft_model` is also fatal when
configured: Qwen4's MTP head is a separate GGUF (`-md`), unlike Qwen3.8.

Tuning loop:

1. `./bin/gochujang probe` starts the owned server, measures tool calls, thinking
   efforts, a ~12K-token retrieval and prefill, and writes `state/probe.json`
   plus `docs/MODEL_CAPABILITIES.md`.
2. While it runs, compare `vram.after_mib` with `vram.total_mib` (reported in
   `state/probe.json`). Target 1.5-3 GiB headroom.
3. If llama.cpp exits on allocation failure or headroom is under ~1 GiB, raise
   `n_cpu_moe` by 2 in `config/gochujang.toml` and re-probe. If headroom is over
   ~4 GiB, lower it by 2 for speed.
4. Record the chosen value in `docs/DECISIONS.md` D13. Re-run `gochujang probe` after
   every change; do not hand-edit `docs/MODEL_CAPABILITIES.md`.

`--n-cpu-moe` moves whole layers of expert weights, so the fit changes in steps.
Do not use `--fit` to paper over an allocation failure: it can silently shrink
the context. Startup fails closed when less than `min_free_vram_mib` (4096) is
free, which catches a running game or a Miso server. Never run Gochu and Miso at
the same time: each wants a 50-60 GB model on the same card.

## Exploration surfaces

Ordinary sessions (`--mode open`, `--mode wander`, `--mode free`) do not list
the synthetic calibration world and do not accept
`world_observe(world="synthetic", ...)`. Calibration is explicit:
`--mode synthetic`, `gochujang eval synthetic`, tests and `--mock` plumbing.

## Free mode

`--mode free` is a deliberately minimal context for observing what the local
model does when nothing is assigned:

```sh
./bin/gochujang run --once --mode free
./bin/gochujang run --batch 8 --mode free
GOCHUJANG_NIGHT_MODE=free ./scripts/gochujang-overnight.sh start
```

- **Prompt:** `config/prompts/free.md` plus the enforced `config/PROHIBITED.md`
  boundaries. It has no Gochu identity, naturalist purpose, `session.initial_prompt`,
  or restored brief. The user message contains only the model name, time, and
  limits, and states that a reply without a tool call ends the session.
- **Tools:** only `fs_read`, `fs_write`, `fs_list`, `python_run`, `shell_run`,
  `web_search`, `web_fetch`, `discover`, `remember`, `list_memories`,
  `edit_memory`, `forget_memory`, `wonder`, and `finish`. The memory tools and
  `wonder` are optional, obligation-free helpers: memories are Notes rows in
  free sessions (listed across free sessions, editable/forgettable only by id,
  and isolated from open-mode research notes), while `wonder` records an open
  `exploratory` question. Research-record, experiment, formal-memory,
  artifact-registration, checkpoint, and world-inspection tools are not
  advertised and are rejected by dispatch if called. The sandbox, web policy,
  quotas, and budgets still apply.
- **Stopping:** no forced tool call, no reserved final turn, and no checkpoint
  requirement. A text-only reply or `finish` ends the session with state
  `finished`; the harness still records every turn in `steps` and writes an
  episode titled `Free session: ...` (tag `free-session`) with counts, action
  digest, and recent model text. `gochujang trail` and the Observatory show it like
  any other real session; there is no schema change.
- **Continuity:** files under `/` persist between sessions, and saved free-mode
  memories/open questions remain queryable through the optional tools and
  visible in the Observatory. No earlier episode, question, note, observation,
  or artifact list is injected into the prompt, and no observation export is
  written. Free-mode episodes/observations are excluded from open/wander
  continuity briefs and exports, so the two contexts do not contaminate each
  other. Their rows remain in the database and API with `mode="free"`.

The older open/wander prompts and forced-tool/finalization behavior are
unchanged, so `--mode open` remains the comparison baseline.

Routine host telemetry is not listed either.  `local.workspace_tree` remains.  If a
genuine investigation needs a host measurement, call it with a brief reason:

```sh
# inside the session, through the model-facing tool
world_observe(world="local", action="cpu_freq", params={"reason": "..."})
```

Set `[local] diagnostics_in_open = true` to list the full local surface for an
operational session.  Historical synthetic observations and notes remain
retrievable with `memory_search`; only the live instrument is absent.

## Snapshot publication

The publisher is independent of the research loop. It never writes the
canonical database; it uses SQLite's backup API, sanitizes a copy and uploads
immutable generations. Local state lives in `state/publish/` (0700) and is never
published.

Credentials live outside the repository:

```sh
install -d -m 700 ~/.config/gochujang
umask 077
cat > ~/.config/gochujang/publish.env <<'EOF'
GOCHUJANG_PUBLISH_URL=https://gochujang-ingest.erik-schuetze.dev/v1/ingest
GOCHUJANG_PUBLISH_CONNECT_ADDR=192.0.2.90:443
GOCHUJANG_INGEST_TOKEN=<dedicated 32-byte ingest token>
EOF
chmod 600 ~/.config/gochujang/publish.env
```

`GOCHUJANG_PUBLISH_TOKEN` is accepted as an alias for `GOCHUJANG_INGEST_TOKEN`. The
connect address changes only the TCP destination; SNI, `Host` and TLS
verification still use the URL host. Do not disable verification.

```sh
./bin/gochujang-publish --status        # local identity, sequence, pending, config
./bin/gochujang-publish --dry-run       # snapshot + sanitize + manifest, no network
./bin/gochujang-publish                 # create/resume and commit a generation
./bin/gochujang-publish --force         # abandon a pending generation, start fresh
./bin/gochujang publish --dry-run       # same surface through the main CLI
```

Important local state:

| Path | Meaning |
|---|---|
| `state/publish/state.json` | `source_id`, sequence, last success and last attempt (0600) |
| `state/logs/publish.log` | detached publisher output, including abort details |
| `state/publish/pending.json` | in-flight generation for safe resume |
| `state/publish/pending/<id>/` | staged sanitized snapshot/status |
| `state/publish/uploaded.json` | uploaded artifact-hash cache |
| `state/publish/abandoned/` | generations set aside after a conflict |
| `state/artifact-store/blobs/<sha256>` | immutable registered artifact bytes (0700 tree) |
| `state/artifact-curation.json` | hash-bound eligibility/exhibition decisions (0600) |

Curation is automatic between sessions in `gochujang run`. It uses the existing
model server, is bounded by `[curation]` in `config/gochujang.toml`, and cannot
override the deterministic publication policy. If the model is unavailable or a
decision is uncertain/malformed, the artifact is withheld for that publication
and its bytes stay in `state/artifact-store/`; no operator action is required.
The same between-session hook requests a short human title for each finished
session (stored in `sessions.config_json.curated_title`, never shown to Gochu).
`./bin/gochujang titles --limit N` backfills existing finished sessions when the
model server is available and no research session is active.

Files written under `/artifacts` or `/experiments` by `fs_write`, `python_run`
or `shell_run` are auto-registered, using the same content-addressed store and
write budgets.  A script that creates a plot PNG therefore produces a
registered, eligible image artifact without needing the model to remember an
admin call.  At most 100 changed files are registered per run; the result lists
them under `artifacts`. `artifact_inventory` scans both durable directories.
`artifact_recovery.publication.redacted_fields` reports journal/notes/activity
fields that quoted a withheld artifact and were replaced by a marker in the
published snapshot.

A 409 `stale_generation` or `sequence_conflict` reconciles the local sequence and
abandons the pending generation; the next run starts higher. A 409
`source_mismatch` requires human resolution and keeps the pending generation.
Sanitization or denylist failures abort publication and never upload. The
detached trigger appends the publisher's JSON output to
`state/logs/publish.log`, and `state.json` records `last_attempt` separately
from the last successful `last_result`, so a stalled publisher is visible
without rerunning a dry run. `./bin/gochujang-publish --status` prints both.

Triggers: manual (above), after a completed or interrupted `gochujang run` (detached
best-effort launch), and the systemd timer. Install the timer template:

```sh
sudo cp deploy/gochujang-publish.service deploy/gochujang-publish.timer /etc/systemd/system/
# replace REPLACE_USER/REPLACE_GROUP and paths, then:
sudo systemctl daemon-reload
sudo systemctl enable --now gochujang-publish.timer
systemctl list-timers gochujang-publish.timer
```

The service runs every ~5 minutes with a randomized delay; a lock prevents
concurrent publishers. Publication failure never delays or invalidates research
and makes no network call on the research hot path.

Run the test suite with Go and a C compiler for the race detector.

```sh
go vet ./...
go test -race ./...
```

Notes:

- `run --once` starts an owned server on `:8083` and stops it afterwards unless
  `--keep-server` is passed. Use `--attach` only for a server you intend to use.
- `stop` sets a stop flag for a running session and stops only an owned server.
- `state/` is `0700`; it is never mounted into the sandbox.
- If `doctor` fails the sandbox canary, do not run code; fix `bwrap` first.

## Sandbox containment guarantees

Every command executed through the sandbox in `workspace.go` (Python, shell, and frozen
experiments) is constrained. There are two possible containment modes, and
every result states which one applied in `RunResult.aggregate_containment`
(also in `as_dict()`, the doctor canary output, and any persisted result):

- `"cgroup"`: the whole bubblewrap tree runs in a transient
  `systemd-run --user --scope` unit with aggregate `MemoryMax`,
  `MemorySwapMax=0`, `CPUQuota` and `TasksMax`, and `KillMode=control-group`.
  Memory, CPU and task limits therefore cover the *sum* of all descendants.
  `RunResult.cgroup_unit` records the exact transient unit name.
- `"per_process"`: cgroup delegation is unavailable, so only the inherited
  kernel RLIMITs apply. These are **not** aggregate: there is no whole-tree
  memory or CPU cap. This is a deliberately documented, weaker mode.

Limits come from `[sandbox]` in `config/gochujang.toml`:

| Setting | `cgroup` mode | `per_process` fallback |
|---|---|---|
| `memory_mib` | `MemoryMax` + `MemorySwapMax=0` on the whole tree (aggregate) | `RLIMIT_AS` on each process; N processes can each use `memory_mib` with **no aggregate cap** |
| `cpus` | `CPUQuota=<cpus*100>%` on the whole tree | no quota; per-process `RLIMIT_CPU` backstop of `ceil(cpus * timeout_s) + 5`s (or `cpu_hard_s`), applied independently to each process |
| `tasks` | `TasksMax` on the whole tree (aggregate) | `RLIMIT_NPROC` per sandbox user namespace; bounds that namespace, not a cgroup task count |
| `fsize_mib` | `RLIMIT_FSIZE` per file | `RLIMIT_FSIZE` per file |
| `dir_mib` | byte growth detection only (below) | byte growth detection only (below) |
| `max_files` | new-file count detection only (below; `0` disables the static bound) | new-file count detection only (below) |
| wall clock | `timeout_s`/`wall_s` kill | `timeout_s`/`wall_s` kill |

Inside Bubblewrap, `/usr/bin/prlimit` applies `RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NPROC`,
`RLIMIT_FSIZE` and disables core dumps before exec'ing the command, so every
descendant inherits them. `RLIMIT_NPROC` is set *after* bubblewrap creates the
user namespace; it is counted against that namespace rather than the host UID's
process count. If the RLIMITs cannot be installed the run fails with
`SandboxError` instead of proceeding unlimited.

### Aggregate containment is mandatory when configured

`[sandbox] require_cgroup = true` (default `false`) fails closed: if cgroup
delegation is not available, the sandbox in `workspace.go` raises `SandboxError` and **no
command runs**. With the default `false`, the run proceeds in `per_process`
mode and the weaker bounds above are recorded honestly. `systemd-run` must be
able to reach the user bus (`DBUS_SESSION_BUS_ADDRESS` / `XDG_RUNTIME_DIR`).

### Disk growth is detection, not a hard quota

`dir_mib` is a budget for *growth* of the run's lab directory relative to the
size measured before the run (`0` disables it). It is sampled every 10 ms while
the run is live **and once after exit**, and the same post-exit check runs on
cleanup/exception paths. A quick writer that exits between samples is therefore
still marked `limit_hit="disk"` and logged, but the bytes already written cannot
be prevented: grow faster than one sample interval and the run can overshoot by
an arbitrary amount. On a disk hit the harness does **not** delete lab outputs.
Use `fsize_mib` for a hard per-file cap; `dir_mib` is not a filesystem quota.

`max_files` (and the per-session `[session] max_files_hard`, default 5,000)
bounds the number of **new filesystem entries**: regular files (including
zero-byte files), directories and symlinks. Symlinks are counted but never
followed. A byte budget alone cannot stop a run from creating tens of thousands
of empty files, empty directories or symlinks: that consumes inodes and makes
each 10 ms accounting scan progressively more expensive. Every model-initiated
sandbox run receives the smaller of the static `max_files` bound and the
session's remaining entry budget; the poller kills the run when entry growth
exceeds it and the post-run scan charges every new entry even if the run exited
first. Directory metadata (`st_size`) is charged to the byte budget as well, so
``mkdir`` floods cannot retain uncharged blocks. Reaching either budget exactly
is accepted once and then exhausts the session: further file writes, artifacts
and sandbox runs are refused. Lab outputs are never deleted, and both byte and
entry accounting are persisted under `state/session_budget/`. If that state
cannot be read or written, the session fails closed instead of restoring an
empty budget.

Entry detection is a bound, not a hard quota. The poller samples every 10 ms
and stops a scan as soon as the entry budget is already exceeded, but a writer
that creates entries faster than the harness can walk them can overshoot before
the kill lands. Measured on a tmpfs lab with the default 5,000-entry session
budget, a pure 50,000-`mkdir` burst (about 0.37 s uninterrupted) was stopped at
about 13,400 retained directory entries (~0.11 s); a pure 50,000-symlink burst
was stopped at about 10,300 entries (~0.12 s). With a 200-entry cap the same
bursts stopped at about 3,100 directories and 3,400 symlinks. Overshoot grows
with the write rate and the per-scan walk cost; set `max_files` /
`max_files_hard` below the inode headroom the filesystem must keep and treat
the residual as detection-only, like `dir_mib`.

### How failures are classified

Classification prefers real signals and systemd state over model-visible text:

1. disk growth observed (live or post-exit) -> `disk`
2. wall deadline reached -> `wall_timeout`
3. process killed by `SIGXCPU` (`RLIMIT_CPU`) -> `cpu`
4. systemd scope `Result=oom-kill`, including aggregate multi-process OOM
   (the client may observe `SIGKILL` or `SIGTERM`) -> `memory`
5. otherwise, for failed runs only, supplementary stderr markers identify the
   signal-less failures: `RLIMIT_AS` (`MemoryError`/`ENOMEM`) -> `memory` and
   `RLIMIT_NPROC` fork `EAGAIN` -> `tasks`

A successful run never has its stdout/stderr markers interpreted, and a real
signal always wins over a contradictory marker (for example, a deliberately
printed `MemoryError` cannot disguise `SIGXCPU`). A hit is logged as
`gochujang sandbox: run terminated by ... limit ...` and appended to the run's
captured stderr as a supplementary note.

### Reporting and termination

- `RunResult.limit_hit`, `.limits`, `.aggregate_containment` and
  `.cgroup_unit` (all in `as_dict()`) record what actually happened.
- `gochujang doctor` canary output reports `limits`, `aggregate_containment`,
  `cgroup_unit`, and exercises memory exhaustion (directly and from a forked
  child), a process explosion, and an actual CPU burn (a child lowers its own
  CPU limit and must die by `SIGXCPU`). `limits_ok` must be `ok`.
- The canary probe is passed with `python -c`; the harness never writes a probe
  file into the lab at a predictable path. A planted symlink in the lab cannot
  redirect a harness-side write onto a host file. The lab root itself is lstat
  checked and must be a real directory, not a symlink.

Termination kills the scope's cgroup (`KillMode=control-group`, all
descendants) **first**, then sends `SIGKILL` to the direct child's own process
group only while that child is still alive; it never derives a target from the
harness process group. `systemctl` is only ever invoked for generated
`gochujang-sbx-*` unit names (`_owned_unit`), and every run -- including a normal
exit -- stops and resets its unit so no transient scope is orphaned.
`bwrap --unshare-pid --die-with-parent` guarantees PID-namespace teardown.
Unrelated processes, including an externally managed model server, are in
different cgroups/sessions and are never signalled. `disk_usage_bytes(path)` is
a cheap recursive size that counts regular files, directories and symlinks
(symlinks are not followed; directory metadata is included); only the mounted
lab path is measured.

### When attended operation is required

Run sandboxed workloads attended (or enable `require_cgroup = true` and fix
delegation first) when any of the following holds:

- the host reports `aggregate_containment = "per_process"` and the workload can
  spawn subprocesses or allocate substantial memory (aggregate memory and CPU
  are unbounded in that mode);
- the workload is untrusted or model-generated and has not been observed to be
  single-process, low-memory, and finite;
- `gochujang doctor` cannot pass the sandbox canary;
- disk behavior matters: `dir_mib` only detects overshoot, it does not prevent
  it, so a hostile or runaway writer needs an externally enforced quota.

For unattended production runs, set `require_cgroup = true` so an unavailable
cgroup still fails closed instead of silently degrading.

## Recovery

A session killed with SIGKILL leaves `sessions.status=running`. The next run
marks it `interrupted`. Experiment runs carry an intent key (experiment id +
code hash + seed); a completed identical run is returned from the record rather
than re-executed. A run left `running` by a crash is treated as unknown and is
not blindly retried.
