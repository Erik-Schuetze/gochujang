# Runbook

```sh
./bin/gochu init
./bin/gochu doctor --json
./bin/gochu probe                 # owns :8083, measures the stack, writes docs
./bin/gochu eval synthetic        # C1/C2 scoring machinery, no GPU
./bin/gochu run --mock            # deterministic plumbing session
./bin/gochu run --once            # one real open-ended session on the 27B
./bin/gochu status
./bin/gochu trail --limit 10
./bin/gochu journal               # model text + truncated reasoning excerpts
./bin/gochu recover --session ID  # recover a rejected checkpoint from steps
./bin/gochu research questions
./bin/gochu research theories
./bin/gochu research experiments
./bin/gochu artifacts
./bin/gochu memory "query"
./bin/gochu pause | resume | stop
./bin/gochu watch
```

Observatory API (read-only, independent process):

```sh
./bin/gochu-api --check                    # config + database availability
./bin/gochu-api                            # 127.0.0.1:8091, no token
./bin/gochu-api --init-token               # state/api.token (0600)
./bin/gochu-api --host 0.0.0.0 --allow-network 192.0.2.0/24
TOKEN=$(cat state/api.token)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8091/v1/health
```

Full contract: `docs/API.md`; OpenAPI: `docs/openapi.json`. The API never
starts/stops sessions or the model server. On a host service use
`deploy/gochu-api.service`. If the database is missing or locked the API returns
503; Gochu itself is unaffected.

Replica mode over a replicated generation (the same binary):

```sh
./bin/gochu-api --mode replica --replica-root /data --check
./bin/gochu-api --mode replica --replica-root /data --host 0.0.0.0 --port 8091
```

A non-loopback bind requires `GOCHU_API_TOKEN` (or a 0600 token file). See
`docs/OBSERVATORY_INTEGRATION.md` for the `/data` layout and `current.json`.

## Snapshot publication

The publisher is independent of the research loop. It never writes the
canonical database; it uses SQLite's backup API, sanitizes a copy and uploads
immutable generations. Local state lives in `state/publish/` (0700) and is never
published.

Credentials live outside the repository:

```sh
install -d -m 700 ~/.config/gochu
umask 077
cat > ~/.config/gochu/publish.env <<'EOF'
GOCHU_PUBLISH_URL=https://gochu-ingest.erik-schuetze.dev/v1/ingest
GOCHU_PUBLISH_CONNECT_ADDR=192.0.2.90:443
GOCHU_INGEST_TOKEN=<dedicated 32-byte ingest token>
EOF
chmod 600 ~/.config/gochu/publish.env
```

`GOCHU_PUBLISH_TOKEN` is accepted as an alias for `GOCHU_INGEST_TOKEN`. The
connect address changes only the TCP destination; SNI, `Host` and TLS
verification still use the URL host. Do not disable verification.

```sh
./bin/gochu-publish --status        # local identity, sequence, pending, config
./bin/gochu-publish --dry-run       # snapshot + sanitize + manifest, no network
./bin/gochu-publish                 # create/resume and commit a generation
./bin/gochu-publish --force         # abandon a pending generation, start fresh
./bin/gochu publish --dry-run       # same surface through the main CLI
```

Important local state:

| Path | Meaning |
|---|---|
| `state/publish/state.json` | `source_id`, sequence, last result (0600) |
| `state/publish/pending.json` | in-flight generation for safe resume |
| `state/publish/pending/<id>/` | staged sanitized snapshot/status |
| `state/publish/uploaded.json` | uploaded artifact-hash cache |
| `state/publish/abandoned/` | generations set aside after a conflict |

A 409 `stale_generation` or `sequence_conflict` reconciles the local sequence and
abandons the pending generation; the next run starts higher. A 409
`source_mismatch` requires human resolution and keeps the pending generation.
Sanitization or denylist failures abort publication and never upload.

Triggers: manual (above), after a completed or interrupted `gochu run` (detached
best-effort launch), and the systemd timer. Install the timer template:

```sh
sudo cp deploy/gochu-publish.service deploy/gochu-publish.timer /etc/systemd/system/
# replace REPLACE_USER/REPLACE_GROUP and paths, then:
sudo systemctl daemon-reload
sudo systemctl enable --now gochu-publish.timer
systemctl list-timers gochu-publish.timer
```

The service runs every ~5 minutes with a randomized delay; a lock prevents
concurrent publishers. Publication failure never delays or invalidates research
and makes no network call on the research hot path.

Tests (stdlib only):

```sh
PYTHONPATH=src python3 -I -m unittest discover -s tests -v
```

Notes:

- `run --once` starts an owned server on `:8083` and stops it afterwards unless
  `--keep-server` is passed. Use `--attach` only for a server you intend to use.
- `stop` sets a stop flag for a running session and stops only an owned server.
- `state/` is `0700`; it is never mounted into the sandbox.
- If `doctor` fails the sandbox canary, do not run code; fix `bwrap` first.

## Sandbox resource limits

Every command executed through `sandbox.run` (Python, shell, and frozen
experiments) is constrained. Limits come from `[sandbox]` in
`config/gochu.toml`:

| Setting | Enforcement |
|---|---|
| `memory_mib` | `RLIMIT_AS` on every process, and (with cgroup delegation) `MemoryMax` + `MemorySwapMax=0` on the whole tree |
| `cpus` | `CPUQuota=<cpus*100>%` on the scope; `RLIMIT_CPU` backstop is `ceil(cpus * timeout_s) + 5`s (override with optional `cpu_hard_s`) |
| `tasks` | `RLIMIT_NPROC`, and (with cgroup delegation) `TasksMax` |
| `fsize_mib` | `RLIMIT_FSIZE` per file |
| `dir_mib` | Cumulative *growth* budget for the run's lab directory, polled while the run is live (0 disables) |
| wall clock | The existing `timeout_s`/`wall_s` kill |

The in-sandbox trampoline applies `RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NPROC`,
`RLIMIT_FSIZE` and disables core dumps before exec'ing the command, so every
descendant inherits them. `RLIMIT_NPROC` is set *after* bubblewrap creates the
user namespace; it is counted against that namespace rather than the host UID's
process count.

When cgroup v2 user delegation is available, the entire bubblewrap tree is run
in a transient `systemd-run --user --scope` unit with `MemoryMax`,
`MemorySwapMax=0`, `CPUQuota`, `TasksMax` and `KillMode=control-group`. That
scope is authoritative for subprocesses and is killed as a unit on timeout.
`systemd-run` must be able to reach the user bus (`DBUS_SESSION_BUS_ADDRESS` /
`XDG_RUNTIME_DIR`). If delegation is unavailable the inherited RLIMITs are the
deliberate fallback; memory, CPU, task and file limits still apply, but there is
no whole-tree CPU quota. If the RLIMITs cannot be installed the run fails with
`SandboxError` instead of proceeding unlimited.

Failures are observable:

- `RunResult.limit_hit` is one of `memory`, `cpu`, `tasks`, `wall_timeout` or
  `disk`; `RunResult.limit_hit`/`RunResult.limits` (and `as_dict()`) record the
  effective values.
- A hit is logged as `gochu sandbox: run terminated by ... limit ...`
  (stderr) and appended to the run's captured stderr.
- `gochu doctor` canary output reports the installed limits (`limits`) and
  exercises memory exhaustion (directly and from a forked child), a process
  explosion, and an actual CPU burn (a child lowers its own CPU limit and must
  die by `SIGXCPU`). `limits_ok` must be `ok`; the canary also fails if memory,
  process or CPU limits are not enforced.

Termination kills the scope's cgroup (all descendants) and then the process
group; `bwrap --unshare-pid --die-with-parent` guarantees the PID-namespace
teardown. Unrelated processes, including an externally managed model server, are
in different cgroups/sessions and are never signalled. `disk_usage_bytes(path)`
is available to harness code that needs a cheap recursive size (symlinks are not
followed); only the sandbox's mounted lab path is measured.

## Recovery

A session killed with SIGKILL leaves `sessions.status=running`. The next run
marks it `interrupted`. Experiment runs carry an intent key (experiment id +
code hash + seed); a completed identical run is returned from the record rather
than re-executed. A run left `running` by a crash is treated as unknown and is
not blindly retried.
