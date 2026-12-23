#!/usr/bin/env bash
# Gochujang overnight runner.
#
# Runs a bounded number of short Gochujang sessions in the background.  The user
# starts it by hand at night and stops it by hand in the morning.  There is no
# systemd unit, timer, cron entry, auto-start, or automatic publishing here.
#
# A normal loop exit does NOT call `gochujang stop`: each `gochujang run` starts and
# stops its own owned model server, and only the `stop` subcommand kills a
# server or sets the STOP flag.
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)
SCRIPT_PATH="$SCRIPT_DIR/$(basename -- "${BASH_SOURCE[0]}")"
ROOT=$(cd -- "$SCRIPT_DIR/.." >/dev/null 2>&1 && pwd)
cd "$ROOT"

# Never allow `gochujang run` to launch the detached publisher from this runner.
export GOCHUJANG_PUBLISH_DISABLE_TRIGGER=1

MODE=${GOCHUJANG_NIGHT_MODE:-open}
MAX_TURNS=${GOCHUJANG_NIGHT_MAX_TURNS:-8}
SLEEP=${GOCHUJANG_NIGHT_SLEEP_S:-1800}
MAX_SESSIONS=${GOCHUJANG_NIGHT_MAX_SESSIONS:-8}

STATE_DIR="$ROOT/state"
LOG_DIR="$STATE_DIR/logs"
LOG="$LOG_DIR/overnight.log"
PID_FILE="$STATE_DIR/overnight.pid"
CONF_FILE="$STATE_DIR/overnight.conf"
LOCK_DIR="$STATE_DIR/locks"
SESSION_LOCK="$LOCK_DIR/session.lock"
LOOP_LOCK="$LOCK_DIR/overnight.lock"
START_LOCK="$LOCK_DIR/overnight-start.lock"
STOP_FLAG="$STATE_DIR/STOP"
PAUSE_FLAG="$STATE_DIR/PAUSE"
GOCHUJANG="$ROOT/bin/gochujang"

SLEEP_CHILD=""

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
log() {
    printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"
}

die() {
    log "error: $*" >&2
    return 1
}

usage() {
    cat <<'EOF'
Usage: scripts/gochujang-overnight.sh [command]

Run bounded Gochujang sessions overnight. Start it manually; stop it in the
morning. No systemd, cron, auto-start, or automatic publishing.

Commands:
  start        Start the loop in the background (default)
  stop         Pause gracefully, stop the loop, and stop any owned model server
  status       Show whether the loop is running, its settings, and recent log lines
  tail         Follow the runner log
  foreground   Run the loop attached to this terminal (debugging)
  help         Show this help

Environment overrides:
  GOCHUJANG_NIGHT_MODE=open          open | synthetic | wander | free
  GOCHUJANG_NIGHT_MAX_TURNS=8        model turns per session
  GOCHUJANG_NIGHT_SLEEP_S=1800       seconds between sessions (0 = back-to-back)
  GOCHUJANG_NIGHT_MAX_SESSIONS=8     sessions per overnight run

Examples:
  ./scripts/gochujang-overnight.sh start
  GOCHUJANG_NIGHT_MAX_TURNS=12 ./scripts/gochujang-overnight.sh start
  GOCHUJANG_NIGHT_SLEEP_S=0 ./scripts/gochujang-overnight.sh start   # no gaps
  ./scripts/gochujang-overnight.sh status
  ./scripts/gochujang-overnight.sh stop

This runner starts a fresh `gochujang run` per session, so every session pays the
model load.  For a warm server across sessions, call the CLI directly:
  ./bin/gochujang run --batch 8 --interval 1800
  ./bin/gochujang run --loop --interval 1800

Log: state/logs/overnight.log

Note: `stop` ends with `gochujang stop`, which leaves state/STOP set. Run
`./bin/gochujang resume` before the next overnight start.
EOF
}

validate_int() {
    local name=$1 value=$2 min=$3 max=$4 n
    if [[ ! $value =~ ^[0-9]{1,6}$ ]]; then
        log "error: $name must be an integer from $min to $max (got '$value')" >&2
        return 1
    fi
    n=$((10#$value))
    if (( n < min || n > max )); then
        log "error: $name must be between $min and $max (got '$value')" >&2
        return 1
    fi
    printf '%s\n' "$n"
}

load_config() {
    case $MODE in
        open|synthetic|wander|free) ;;
        *)
            log "error: GOCHUJANG_NIGHT_MODE must be open, synthetic, wander, or free (got '$MODE')" >&2
            return 1
            ;;
    esac
    MAX_TURNS=$(validate_int GOCHUJANG_NIGHT_MAX_TURNS "$MAX_TURNS" 1 100) || return 1
    SLEEP=$(validate_int GOCHUJANG_NIGHT_SLEEP_S "$SLEEP" 0 86400) || return 1
    MAX_SESSIONS=$(validate_int GOCHUJANG_NIGHT_MAX_SESSIONS "$MAX_SESSIONS" 1 1000) || return 1
    # Export the validated values so the detached _loop child uses exactly the
    # same settings even if the caller's variables were not exported.
    export GOCHUJANG_NIGHT_MODE="$MODE"
    export GOCHUJANG_NIGHT_MAX_TURNS="$MAX_TURNS"
    export GOCHUJANG_NIGHT_SLEEP_S="$SLEEP"
    export GOCHUJANG_NIGHT_MAX_SESSIONS="$MAX_SESSIONS"
}

ensure_runtime_dirs() {
    mkdir -p -- "$STATE_DIR" "$LOCK_DIR" "$LOG_DIR"
    chmod 700 -- "$LOG_DIR" 2>/dev/null || true
}

require_tools() {
    local tool
    for tool in flock setsid nohup; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            die "$tool is required"
            return 1
        fi
    done
}

pid_alive() {
    local pid=${1:-}
    [[ $pid =~ ^[1-9][0-9]*$ ]] || return 1
    kill -0 "$pid" 2>/dev/null
}

# A live PID only counts as the loop if its command line still names this
# script.  That keeps a recycled PID from blocking start or being signalled.
pid_is_loop() {
    local pid=${1:-} cmd=""
    pid_alive "$pid" || return 1
    if [[ -r /proc/$pid/cmdline ]]; then
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
        if [[ $cmd == *"$(basename -- "$SCRIPT_PATH")"* ]]; then
            return 0
        fi
        return 1
    fi
    # No /proc (non-Linux): fall back to liveness only.
    return 0
}

read_pid_file() {
    local pid=""
    if [[ -r $PID_FILE ]]; then
        IFS= read -r pid < "$PID_FILE" || true
        pid=${pid//[[:space:]]/}
    fi
    printf '%s' "$pid"
}

write_pid() {
    local pid=$1 tmp="$PID_FILE.tmp.$$"
    printf '%s\n' "$pid" > "$tmp"
    mv -f -- "$tmp" "$PID_FILE"
}

write_conf() {
    local pid=${1:-} tmp="$CONF_FILE.tmp.$$"
    {
        printf 'MODE=%s\n' "$MODE"
        printf 'MAX_TURNS=%s\n' "$MAX_TURNS"
        printf 'SLEEP=%s\n' "$SLEEP"
        printf 'MAX_SESSIONS=%s\n' "$MAX_SESSIONS"
        if [[ -n $pid ]]; then
            printf 'PID=%s\n' "$pid"
        fi
    } > "$tmp"
    mv -f -- "$tmp" "$CONF_FILE"
}

# Returns 0 when the session lock is held, 1 when it is free, 2 when it cannot
# be checked.  Never creates the lock file (status must stay read-only).
session_lock_held() {
    local fd
    [[ -e $SESSION_LOCK ]] || return 1
    if command -v flock >/dev/null 2>&1; then
        exec {fd}>>"$SESSION_LOCK"
        if flock -n "$fd" 2>/dev/null; then
            flock -u "$fd" 2>/dev/null || true
            exec {fd}>&-
            return 1
        fi
        exec {fd}>&-
        return 0
    fi
    if command -v fuser >/dev/null 2>&1; then
        if fuser -s "$SESSION_LOCK" 2>/dev/null; then
            return 0
        fi
        return 1
    fi
    return 2
}

# Interruptible sleep that also notices PAUSE/STOP within a few seconds, so a
# morning stop does not have to wait out a full 30-minute nap.
sleep_poll() {
    local remaining=$SLEEP chunk spid
    while (( remaining > 0 )); do
        if [[ -e $STOP_FLAG || -e $PAUSE_FLAG ]]; then
            return 1
        fi
        chunk=5
        (( remaining < chunk )) && chunk=$remaining
        sleep "$chunk" &
        spid=$!
        SLEEP_CHILD=$spid
        wait "$spid" 2>/dev/null || true
        SLEEP_CHILD=""
        remaining=$((remaining - chunk))
    done
    [[ ! -e $STOP_FLAG && ! -e $PAUSE_FLAG ]]
}

# --------------------------------------------------------------------------
# Internal loop (also used by `foreground`)
# --------------------------------------------------------------------------
loop_on_exit() {
    local rc=$? pid
    if [[ -n ${SLEEP_CHILD:-} ]]; then
        kill "$SLEEP_CHILD" 2>/dev/null || true
    fi
    pid=$(read_pid_file)
    if [[ $pid == "$$" ]]; then
        rm -f -- "$PID_FILE"
    fi
    log "loop: exit (pid=$$ rc=$rc)"
}

loop_on_signal() {
    local sig=$1 code=$2
    log "loop: received SIG$sig; stopping"
    if [[ -n ${SLEEP_CHILD:-} ]]; then
        kill "$SLEEP_CHILD" 2>/dev/null || true
    fi
    exit "$code"
}

cmd_loop() {
    load_config || return 1
    require_tools || return 1
    ensure_runtime_dirs

    local lock_fd
    exec {lock_fd}>>"$LOOP_LOCK"
    if ! flock -n "$lock_fd" 2>/dev/null; then
        log "loop: another overnight loop already holds $LOOP_LOCK; exiting"
        exec {lock_fd}>&-
        return 1
    fi

    # Give `start` a moment to record the launcher PID, then replace it with
    # our own so the PID file is correct even if setsid forked a wrapper.
    local i
    for (( i = 0; i < 10; i++ )); do
        [[ -s $PID_FILE ]] && break
        sleep 0.05
    done
    write_pid "$$"
    write_conf "$$"

    trap 'loop_on_exit' EXIT
    trap 'loop_on_signal TERM 143' TERM
    trap 'loop_on_signal INT 130' INT

    log "loop: started pid=$$ mode=$MODE max_turns=$MAX_TURNS sleep_s=$SLEEP max_sessions=$MAX_SESSIONS"

    local session=0 rc
    while (( session < MAX_SESSIONS )); do
        if [[ -e $STOP_FLAG ]]; then
            log "loop: STOP present; exiting before next session"
            break
        fi
        if [[ -e $PAUSE_FLAG ]]; then
            log "loop: PAUSE present; exiting before next session"
            break
        fi

        session=$((session + 1))
        log "loop: session $session/$MAX_SESSIONS starting"
        set +e
        "$GOCHUJANG" run --once --mode "$MODE" --max-turns "$MAX_TURNS"
        rc=$?
        set -e
        log "loop: session $session/$MAX_SESSIONS finished rc=$rc"

        if [[ -e $STOP_FLAG ]]; then
            log "loop: STOP appeared; exiting"
            break
        fi
        if [[ -e $PAUSE_FLAG ]]; then
            log "loop: PAUSE appeared; exiting"
            break
        fi
        if (( session >= MAX_SESSIONS )); then
            break
        fi

        log "loop: sleeping ${SLEEP}s before next session"
        if ! sleep_poll; then
            log "loop: STOP or PAUSE appeared during sleep; exiting"
            break
        fi
        log "loop: sleep finished"
    done

    log "loop: finished after $session session(s)"
    return 0
}

# --------------------------------------------------------------------------
# User commands
# --------------------------------------------------------------------------
cmd_start() {
    load_config || return 1
    require_tools || return 1
    ensure_runtime_dirs

    if [[ -e $STOP_FLAG ]]; then
        log "refusing to start: $STOP_FLAG exists."
        log "Run ./bin/gochujang resume first, then retry."
        return 1
    fi

    local pid sstate lfd
    pid=$(read_pid_file)
    if [[ -n $pid ]]; then
        if pid_is_loop "$pid"; then
            log "refusing to start: overnight loop already running (pid $pid)."
            log "Stop it with: $SCRIPT_PATH stop"
            return 1
        fi
        log "removing stale PID file (pid $pid is not a live loop)"
        rm -f -- "$PID_FILE"
    fi

    # A loop can be alive even if its PID file was removed by hand.
    exec {lfd}>>"$LOOP_LOCK"
    if ! flock -n "$lfd" 2>/dev/null; then
        exec {lfd}>&-
        log "refusing to start: another overnight loop holds $LOOP_LOCK."
        return 1
    fi
    flock -u "$lfd" 2>/dev/null || true
    exec {lfd}>&-

    sstate=0
    session_lock_held || sstate=$?
    if (( sstate == 0 )); then
        log "refusing to start: a Gochujang session is already running (session lock held)."
        return 1
    elif (( sstate == 2 )); then
        log "refusing to start: cannot check $SESSION_LOCK (need flock or fuser)."
        return 1
    fi

    if [[ -e $PAUSE_FLAG ]]; then
        log "refusing to start: $PAUSE_FLAG exists."
        log "Run ./bin/gochujang resume first, then retry."
        return 1
    fi

    # Serialize concurrent `start` invocations, then re-check under the lock.
    local sfd
    exec {sfd}>>"$START_LOCK"
    if ! flock -n "$sfd" 2>/dev/null; then
        exec {sfd}>&-
        log "refusing to start: another start is already in progress."
        return 1
    fi

    pid=$(read_pid_file)
    if [[ -n $pid ]] && pid_is_loop "$pid"; then
        flock -u "$sfd" 2>/dev/null || true
        exec {sfd}>&-
        log "refusing to start: overnight loop already running (pid $pid)."
        return 1
    fi
    sstate=0
    session_lock_held || sstate=$?
    if (( sstate == 0 )); then
        flock -u "$sfd" 2>/dev/null || true
        exec {sfd}>&-
        log "refusing to start: a Gochujang session started concurrently (session lock held)."
        return 1
    fi

    log "starting overnight loop (mode=$MODE turns=$MAX_TURNS sleep=${SLEEP}s max_sessions=$MAX_SESSIONS)"
    setsid nohup bash "$SCRIPT_PATH" _loop >> "$LOG" 2>&1 < /dev/null &
    pid=$!
    write_pid "$pid"
    write_conf "$pid"

    # Wait briefly for the child to replace the launcher PID with its own.
    local i
    for (( i = 0; i < 20; i++ )); do
        sleep 0.1
        pid=$(read_pid_file)
        if (( i >= 3 )) && pid_is_loop "$pid"; then
            break
        fi
    done

    flock -u "$sfd" 2>/dev/null || true
    exec {sfd}>&-

    if ! pid_is_loop "$pid"; then
        # Only clean up if no other loop replaced the PID file meanwhile.
        if [[ $(read_pid_file) == "$pid" ]]; then
            rm -f -- "$PID_FILE" "$CONF_FILE"
        fi
        log "start failed: the loop did not stay alive. Recent log:"
        tail -n 20 "$LOG" 2>/dev/null | sed 's/^/  /' || true
        return 1
    fi

    log "overnight loop running (pid $pid)"
    log "log:  $LOG"
    log "stop: $SCRIPT_PATH stop"
    return 0
}

cmd_stop() {
    local pid
    pid=$(read_pid_file)

    if ! pid_is_loop "$pid"; then
        if [[ -n $pid ]]; then
            log "removing stale PID file (pid $pid is not a live loop)"
            rm -f -- "$PID_FILE"
        fi
        local sstate=0
        session_lock_held || sstate=$?
        if (( sstate == 0 )); then
            log "overnight loop is not running; another Gochujang session holds $SESSION_LOCK. Leaving it alone."
        else
            log "overnight loop is not running."
        fi
        print_status
        return 0
    fi

    log "stopping overnight loop pid=$pid"
    if "$GOCHUJANG" pause >/dev/null 2>&1; then
        log "gochujang pause requested (session will end between steps)"
    else
        log "warning: 'gochujang pause' failed; continuing with process signals"
    fi

    local waited=0
    while pid_is_loop "$pid" && (( waited < 90 )); do
        sleep 1
        waited=$((waited + 1))
    done

    if pid_is_loop "$pid"; then
        log "loop still alive after ${waited}s; sending SIGTERM to pid $pid"
        kill -TERM "$pid" 2>/dev/null || true
        waited=0
        while pid_is_loop "$pid" && (( waited < 15 )); do
            sleep 1
            waited=$((waited + 1))
        done
    fi

    if pid_is_loop "$pid" && (( pid > 1 )); then
        local pgid=""
        pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)
        if [[ $pgid == "$pid" ]]; then
            log "sending SIGTERM to loop process group $pgid (contains any in-flight session)"
            kill -TERM -- "-$pgid" 2>/dev/null || true
            waited=0
            while pid_is_loop "$pid" && (( waited < 15 )); do
                sleep 1
                waited=$((waited + 1))
            done
        else
            log "warning: loop pid $pid is not a session leader; not signalling a group"
        fi
    fi

    if pid_is_loop "$pid"; then
        log "loop did not exit; sending SIGKILL to pid $pid"
        kill -KILL "$pid" 2>/dev/null || true
        sleep 1
    fi

    # Sets STOP and kills only the server this harness owns.  It will refuse to
    # stop a server it does not own.
    if "$GOCHUJANG" stop >/dev/null 2>&1; then
        log "gochujang stop completed (STOP set; owned server stopped if any)"
    else
        log "warning: 'gochujang stop' failed; check for an owned llama-server"
    fi

    rm -f -- "$PID_FILE"
    log "overnight loop stopped"
    print_status
    log "note: state/STOP is now set; run ./bin/gochujang resume before the next start."
    return 0
}

print_status() {
    local pid running=no stale=no sstate=0
    pid=$(read_pid_file)
    if pid_is_loop "$pid"; then
        running=yes
    elif [[ -n $pid ]]; then
        stale=yes
    fi

    echo "Gochujang overnight runner"
    if [[ $running == yes ]]; then
        echo "  state:        running"
        echo "  pid:          $pid"
    elif [[ $stale == yes ]]; then
        echo "  state:        not running (stale PID file: $pid)"
    else
        echo "  state:        not running"
    fi

    # When the loop is live, prefer the settings it recorded at startup.
    local smode=$MODE sturns=$MAX_TURNS ssleep=$SLEEP smax=$MAX_SESSIONS key val
    if [[ $running == yes && -r $CONF_FILE ]]; then
        while IFS='=' read -r key val; do
            case $key in
                MODE)
                    if [[ $val =~ ^(open|synthetic|wander|free)$ ]]; then
                        smode=$val
                    fi
                    ;;
                MAX_TURNS)
                    if [[ $val =~ ^[0-9]{1,6}$ ]]; then
                        sturns=$val
                    fi
                    ;;
                SLEEP)
                    if [[ $val =~ ^[0-9]{1,6}$ ]]; then
                        ssleep=$val
                    fi
                    ;;
                MAX_SESSIONS)
                    if [[ $val =~ ^[0-9]{1,6}$ ]]; then
                        smax=$val
                    fi
                    ;;
            esac
        done < "$CONF_FILE"
    fi

    echo "  mode:         $smode"
    echo "  max turns:    $sturns"
    echo "  sleep (s):    $ssleep"
    echo "  max sessions: $smax"

    session_lock_held || sstate=$?
    case $sstate in
        0) echo "  session lock: held" ;;
        1) echo "  session lock: free" ;;
        *) echo "  session lock: unknown" ;;
    esac
    if [[ -e $STOP_FLAG ]]; then
        echo "  STOP flag:    present (run ./bin/gochujang resume)"
    fi
    if [[ -e $PAUSE_FLAG ]]; then
        echo "  PAUSE flag:   present (run ./bin/gochujang resume)"
    fi
    echo "  log:          $LOG"

    if [[ -r $LOG ]]; then
        echo "  last 10 log lines:"
        tail -n 10 -- "$LOG" | sed 's/^/    /'
    else
        echo "  last 10 log lines: (no log yet)"
    fi
    return 0
}

cmd_status() {
    print_status
    return 0
}

cmd_tail() {
    if [[ ! -r $LOG ]]; then
        log "no log yet at $LOG" >&2
        return 1
    fi
    exec tail -n 20 -f -- "$LOG"
}

cmd_foreground() {
    load_config || return 1
    require_tools || return 1
    ensure_runtime_dirs
    log "foreground loop; press Ctrl-C to stop (a normal exit does not stop servers)"
    cmd_loop
}

# --------------------------------------------------------------------------
main() {
    local cmd=${1:-start}
    case $cmd in
        start) cmd_start ;;
        stop) cmd_stop ;;
        status) cmd_status ;;
        tail) cmd_tail ;;
        foreground) cmd_foreground ;;
        help|-h|--help) usage ;;
        _loop) cmd_loop ;;
        *)
            usage >&2
            log "error: unknown command '$cmd'" >&2
            return 2
            ;;
    esac
}

main "$@"
