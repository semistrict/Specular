#!/bin/bash
################################################################################
# Generic Model Check Script
# Usage: ./run_model_check.sh -s SPEC_FILE -c CONFIG_FILE [options]
# ex: nohup ../../../../../../scripts/tlc/run_model_check.sh -s MCetcdraft.tla -c MCetcdraft.cfg -m 50G -w 90 -t 120 -D -S -p 200 -n 99999999 -A -o nohup.out & 
################################################################################

# Checker-specific defaults are applied after argument parsing.
MEMORY=""
OFFHEAP_MEMORY=""
WORKERS="auto"
TIMEOUT_MINUTES=180
MAX_DEPTH=""
CHECKPOINT_MINUTES=""
LOG_FILE=""
SPEC_FILE=""
CONFIG_FILE=""
SIMULATE_MODE=false
SIMULATE_NUM=""
SIMULATE_FILE=""
SIMULATE_DEPTH=""
DEADLOCK_CHECK=false
CONTINUE_ON_ERROR=false
CDOT_MODE=false
JSON_DUMPTRACE=""
REPLAY_FORMAT=tlc-log
REPLAY_INVARIANT=""

# Internal invocation by replay.py. Use the normal budget and watchdog for the Java helper.
if [ "${1:-}" = --replay ]; then
    [ "$#" -ge 3 ] && [ -n "$2" ] && [[ "$3" =~ ^[1-9][0-9]*$ ]] || exit 2
    REPLAY_INVARIANT="$2"
    REPLAY_SECONDS="$3"
    shift 3
fi

# Help function
usage() {
    echo "Usage: $0 -s SPEC_FILE -c CONFIG_FILE [options]"
    echo ""
    echo "Required:"
    echo "  -s FILE    Spec file (.tla)"
    echo "  -c FILE    Config file (.cfg)"
    echo ""
    echo "General Options:"
    echo "  -m MEM     Heap reservation (TLC: 50G, native: 1G)"
    echo "  -M MEM     Off-heap reservation (TLC: 200G, native: 1G)"
    echo "  -w NUM     Workers (default: auto)"
    echo "  -t MIN     Timeout in minutes (default: 180)"
    echo "  -o FILE    Output log file (default: generated timestamp)"
    echo "  -j FILE    Save a JSON trace"
    echo "  -h         Show this help"
    echo ""
    echo "Run Resource Budget:"
    echo "  SPECULAR_TLC_MEMORY_LIMIT=SIZE  Aggregate heap + off-heap bound"
    echo "                                  (default: auto, 80% available at first TLC start)"
    echo "  SPECULAR_TLC_WORKER_LIMIT=NUM   Optional aggregate worker bound"
    echo ""
    echo "Model Checking Options:"
    echo "  -d NUM     Max depth (Apalache: positive bound, default 10; otherwise 0, no limit)"
    echo "  -k MIN     Checkpoint interval (TLC: 10, native: 0)"
    echo "  -D         Enable deadlock checking"
    echo "  -C         Continue after finding errors (find all violations)"
    echo "  -A         Enable action composition (cdot) support"
    echo ""
    echo "Simulation Mode Options:"
    echo "  -S         Enable simulation mode (random trace generation)"
    echo "  -n NUM     Number of traces to generate (default: 1)"
    echo "  -f FILE    Trace file prefix (default: traces/trace)"
    echo "  -p NUM     Simulation depth (default: 0, no limit)"
    echo ""
    echo "Examples:"
    echo "  # Standard model checking"
    echo "  $0 -s MC.tla -c MC.cfg -m 50G -w 80 -d 100 -D"
    echo ""
    echo "  # Model checking - continue after errors"
    echo "  $0 -s MC.tla -c MC.cfg -m 50G -w 80 -C"
    echo ""
    echo "  # Simulation mode - generate traces"
    echo "  $0 -s MC.tla -c MC.cfg -S -n 1 -f traces/trace -w 80 -D"
    exit 1
}

# Parse arguments
while getopts "s:c:m:M:j:w:t:d:k:o:SDCAn:f:p:h" opt; do
    case $opt in
        s) SPEC_FILE="$OPTARG" ;;
        c) CONFIG_FILE="$OPTARG" ;;
        m) MEMORY="$OPTARG" ;;
        M) OFFHEAP_MEMORY="$OPTARG" ;;
        j) JSON_DUMPTRACE="$OPTARG" ;;
        w) WORKERS="$OPTARG" ;;
        t) TIMEOUT_MINUTES="$OPTARG" ;;
        d) MAX_DEPTH="$OPTARG" ;;
        k) CHECKPOINT_MINUTES="$OPTARG" ;;
        o) LOG_FILE="$OPTARG" ;;
        S) SIMULATE_MODE=true ;;
        D) DEADLOCK_CHECK=true ;;
        C) CONTINUE_ON_ERROR=true ;;
        A) CDOT_MODE=true ;;
        n) SIMULATE_NUM="$OPTARG" ;;
        f) SIMULATE_FILE="$OPTARG" ;;
        p) SIMULATE_DEPTH="$OPTARG" ;;
        h) usage ;;
        *) usage ;;
    esac
done

# Validate required arguments
if [ -z "$SPEC_FILE" ] || [ -z "$CONFIG_FILE" ]; then
    echo "Error: Spec file (-s) and Config file (-c) are required."
    usage
fi

# Set default log file if not provided
if [ -z "$LOG_FILE" ]; then
    if [ "$SIMULATE_MODE" = true ]; then
        LOG_FILE="sim_$(basename "${SPEC_FILE%.*}")_$(date +%Y%m%d_%H%M%S).log"
    else
        LOG_FILE="mc_$(basename "${SPEC_FILE%.*}")_$(date +%Y%m%d_%H%M%S).log"
    fi
fi

# The same runtime root supplies the backend, resource guard and bundled tools.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
BACKEND="${SPECULAR_TLC_BACKEND:-tlc}"
if ! [[ "$BACKEND" =~ ^[a-z][a-z0-9_-]*$ ]]; then
    echo "Error: invalid checker name '$BACKEND'."
    exit 1
fi
BACKEND_SCRIPT="scripts/tlc/backends/$BACKEND.sh"
# An installed runtime links its scripts to the bundle but has its own lib/.
# A relocated wrapper can also have no sibling scripts at all.
if [ -n "${SPECULAR_ROOT:-}" ] && [ -f "$SPECULAR_ROOT/$BACKEND_SCRIPT" ] \
    && { [ ! -f "$RUNTIME_ROOT/$BACKEND_SCRIPT" ] || [ "$SPECULAR_ROOT/$BACKEND_SCRIPT" -ef "$RUNTIME_ROOT/$BACKEND_SCRIPT" ]; }; then
    RUNTIME_ROOT="$(cd "$SPECULAR_ROOT" && pwd)" || exit 1
fi
if [ ! -f "$RUNTIME_ROOT/$BACKEND_SCRIPT" ]; then
    echo "Error: unknown checker '$BACKEND'."
    exit 1
fi

RESOURCE_GUARD="$RUNTIME_ROOT/src/specular/tlc_resources.py"
if [ ! -f "$RESOURCE_GUARD" ]; then
    echo "Error: TLC resource guard not found at $RESOURCE_GUARD"
    exit 1
fi

MANAGED_WORKER_LOCK="${SPECULAR_TLC_TOOL_WORKER_LOCK:-}"
MANAGED_STOP_FILE="${SPECULAR_TLC_TOOL_STOP_FILE:-}"
MANAGED_LIFELINE_FD="${SPECULAR_TLC_TOOL_LIFELINE_FD:-}"
if { [ -n "$MANAGED_WORKER_LOCK" ] && [ -z "$MANAGED_STOP_FILE" ]; } \
    || { [ -z "$MANAGED_WORKER_LOCK" ] && [ -n "$MANAGED_STOP_FILE" ]; }; then
    echo "Error: managed TLC requires both a worker lock and a stop file."
    exit 2
fi
if [ -n "$MANAGED_WORKER_LOCK" ]; then
    if ! [[ "$MANAGED_LIFELINE_FD" =~ ^[0-9]+$ ]] || [ "$MANAGED_LIFELINE_FD" -lt 3 ] \
        || ! eval ": <&$MANAGED_LIFELINE_FD" 2>/dev/null; then
        echo "Error: managed TLC requires an open lifeline descriptor."
        exit 2
    fi
elif [ -n "$MANAGED_LIFELINE_FD" ]; then
    echo "Error: a TLC lifeline requires managed worker ownership."
    exit 2
fi

# Native backends share executable lookup, reservations and worker accounting.
# Each backend can then append its own arguments to CHECKER_CMD.
prepare_native() {
    local bin="$RUNTIME_ROOT/lib/$BACKEND"
    if [ -n "${SPECULAR_TLC_BINARY:-}" ]; then
        bin="$SPECULAR_TLC_BINARY"
        if [[ "$bin" != /* ]] || [ ! -f "$bin" ] || [ ! -x "$bin" ]; then
            echo "Error: cannot run the selected $BACKEND executable at $bin."
            return 1
        fi
    elif [ ! -f "$bin" ] || [ ! -x "$bin" ]; then
        bin="$(type -P "$BACKEND")" || {
            echo "Error: $BACKEND not found in $RUNTIME_ROOT/lib or on PATH."
            return 1
        }
    fi
    if [ "$CDOT_MODE" = true ]; then
        echo "Error: -A requires the TLC JVM. Use --checker=tlc."
        return 1
    fi
    MEMORY=${MEMORY:-1G}
    OFFHEAP_MEMORY=${OFFHEAP_MEMORY:-1G}
    CHECKPOINT_MINUTES=${CHECKPOINT_MINUTES:-0}
    if [ "$WORKERS" = auto ]; then
        RESOLVED_WORKERS="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)"
        CHECKER_WORKERS="$RESOLVED_WORKERS"
    fi
    CHECKER_CMD=("$bin" "$@")
}

# The backend may stage files here before the full cleanup trap is installed.
CONTROL_DIR="$(mktemp -d "${TMPDIR:-/tmp}/specular-tlc-control-XXXXXX")" || exit 1
trap 'rm -rf "$CONTROL_DIR"' EXIT
CHECKER_NAME="$BACKEND"
USE_TLC_FLAGS=true
SUCCESS_MESSAGE="No errors found"
VIOLATION_MESSAGE="Invariant violation found!"
RESOLVED_WORKERS="$WORKERS"
CHECKER_WORKERS="$WORKERS"
source "$RUNTIME_ROOT/$BACKEND_SCRIPT" || exit 1
prepare_backend || exit 1
if [ -n "$REPLAY_INVARIANT" ]; then
    [ "$BACKEND" = tlc ] || exit 2
fi
if ! [[ "$RESOLVED_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: workers (-w) must be 'auto' or a positive integer (resolved: '$RESOLVED_WORKERS')."
    exit 1
fi

MAX_DEPTH=${MAX_DEPTH:-0}
SIMULATE_NUM=${SIMULATE_NUM:-1}
SIMULATE_DEPTH=${SIMULATE_DEPTH:-0}

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${GREEN}================================${NC}"
if [ "$SIMULATE_MODE" = true ]; then
    echo -e "${GREEN}$CHECKER_NAME Simulation Mode${NC}"
else
    echo -e "${GREEN}$CHECKER_NAME Model Checking Mode${NC}"
fi
echo -e "${GREEN}================================${NC}"
echo "Spec File:       $SPEC_FILE"
echo "Config File:     $CONFIG_FILE"
echo "Memory request:  $MEMORY"
echo "Off-heap Memory: $OFFHEAP_MEMORY"
echo "Workers:         $WORKERS"
echo "Timeout:         $TIMEOUT_MINUTES minutes"

if [ "$SIMULATE_MODE" = true ]; then
    echo -e "${BLUE}--- Simulation Settings ---${NC}"
    echo "Trace Count:     $SIMULATE_NUM"
    if [ -n "$SIMULATE_FILE" ]; then
        echo "Trace File:      $SIMULATE_FILE"
    else
        echo "Trace File:      (not saved)"
    fi
    if [ $SIMULATE_DEPTH -gt 0 ]; then
        echo "Sim Depth:       $SIMULATE_DEPTH"
    else
        echo "Sim Depth:       (no limit)"
    fi
else
    echo -e "${BLUE}--- Model Checking Settings ---${NC}"
    echo "Depth Limit:     $MAX_DEPTH"
    echo "Checkpoint:      $CHECKPOINT_MINUTES minutes"
fi

if [ "$DEADLOCK_CHECK" = true ]; then
    echo "Deadlock Check:  enabled"
fi
if [ "$CONTINUE_ON_ERROR" = true ]; then
    echo "Continue on Error: enabled"
fi
echo "Log File:        $LOG_FILE"
echo -e "${GREEN}================================${NC}"

if [ "$USE_TLC_FLAGS" = true ]; then
    CHECKER_CMD+=(-config "$CONFIG_FILE" "$SPEC_FILE" -workers "$CHECKER_WORKERS")

    # Add deadlock check
    if [ "$DEADLOCK_CHECK" = false ]; then
        CHECKER_CMD+=(-deadlock)
    fi

    # Add continue on error
    if [ "$CONTINUE_ON_ERROR" = true ]; then
        CHECKER_CMD+=(-continue)
    fi

    # Mode-specific options
    if [ "$SIMULATE_MODE" = true ]; then
        # Simulation mode
        if [ -n "$SIMULATE_FILE" ]; then
            SIM_OPTS="num=$SIMULATE_NUM,file=$SIMULATE_FILE"
        else
            SIM_OPTS="num=$SIMULATE_NUM"
        fi
        CHECKER_CMD+=(-simulate "$SIM_OPTS")

        # Simulation depth (optional)
        if [ $SIMULATE_DEPTH -gt 0 ]; then
            CHECKER_CMD+=(-depth "$SIMULATE_DEPTH")
        fi
    else
        # Model checking mode
        if [ $CHECKPOINT_MINUTES -gt 0 ]; then
            CHECKER_CMD+=(-checkpoint "$CHECKPOINT_MINUTES")
        fi

        if [ $MAX_DEPTH -gt 0 ]; then
            CHECKER_CMD+=(-depth "$MAX_DEPTH")
        fi
    fi
fi

# Resolve the timeout here, but keep the checker as the direct lease owner. A separate
# watchdog below enforces the deadline; wrapping it in GNU timeout would make
# timeout's PID the owner and could undercount a surviving checker if timeout
# itself were SIGKILLed.
TIMEOUT_SECONDS=0
if [ -n "$REPLAY_INVARIANT" ]; then
    TIMEOUT_SECONDS="$REPLAY_SECONDS"
elif [ $TIMEOUT_MINUTES -gt 0 ]; then
    TIMEOUT_SECONDS=$((TIMEOUT_MINUTES * 60))
fi

# -C can report several violations in one log with no corresponding trace.
if [ "$BACKEND" = tlc ] || [ "$CONTINUE_ON_ERROR" = true ]; then
    REPLAY_FORMAT=none
elif [ "$REPLAY_FORMAT" = json ]; then
    JSON_DUMPTRACE=${JSON_DUMPTRACE:-"$LOG_FILE.trace.json"}
fi
if [ "$USE_TLC_FLAGS" = true ] && [ "$JSON_DUMPTRACE" != "" ]; then
    CHECKER_CMD+=(-dumpTrace json "$JSON_DUMPTRACE")
fi

METADIR=""
if [ "$USE_TLC_FLAGS" = true ]; then
    # TLC spills its state graph (often many GB) into the -metadir. Default to the
    # system temp dir, honoring $TMPDIR; set $TLC_STATE_DIR to redirect onto a larger
    # or faster volume. We deliberately do NOT default to /dev/shm: it is RAM-backed
    # and large hunts would exhaust memory on machines with modest RAM.
    _TLC_TMP_BASE="${TLC_STATE_DIR:-${TMPDIR:-/tmp}}"
    METADIR="$(mktemp -d "${_TLC_TMP_BASE%/}/tlc-states-XXXXXX")"
    CHECKER_CMD+=(-metadir "$METADIR")
fi

LEASE_FILE="$CONTROL_DIR/lease.json"
START_FILE="$CONTROL_DIR/start"
STOP_FILE="$CONTROL_DIR/stop"
OWNER_STATUS="$CONTROL_DIR/owner-status"
ADMISSION_OUTPUT_FILE="$CONTROL_DIR/admission-output"
TLC_PID=""
WATCHDOG_PID=""
WATCHDOG_STATUS="$CONTROL_DIR/watchdog-status"
OWNER_IDENTITY="$CONTROL_DIR/owner-identity.json"
LIFELINE_PID=""
LIFELINE_STATUS="$CONTROL_DIR/lifeline-status"

stop_managed_owner() {
    "${SPECULAR_PYTHON:-python3}" "$RESOURCE_GUARD" stop-managed --pid "$TLC_PID" --identity-file "$OWNER_IDENTITY"
}

cleanup() {
    local rc=$?
    trap - EXIT CHLD
    touch "$STOP_FILE"
    if [ -n "$WATCHDOG_PID" ] && kill -0 "$WATCHDOG_PID" 2>/dev/null; then
        kill "$WATCHDOG_PID" 2>/dev/null || true
        wait "$WATCHDOG_PID" 2>/dev/null || true
    fi
    if [ -n "$TLC_PID" ] && kill -0 "$TLC_PID" 2>/dev/null; then
        if [ -n "$MANAGED_WORKER_LOCK" ]; then
            if [ -s "$OWNER_IDENTITY" ]; then
                stop_managed_owner 2>/dev/null || true
            fi
        else
            kill "$TLC_PID" 2>/dev/null || true
        fi
        wait "$TLC_PID" 2>/dev/null || true
    fi
    if [ -n "$LIFELINE_PID" ]; then
        # A job specification refers to our own still-running child, unlike a
        # numeric PID that Bash may already have reaped and the OS reused.
        kill -USR1 %lifeline_watch 2>/dev/null || true
        wait "$LIFELINE_PID" 2>/dev/null || true
    fi
    if [ -s "$LEASE_FILE" ]; then
        "${SPECULAR_PYTHON:-python3}" "$RESOURCE_GUARD" release --lease-file "$LEASE_FILE" >/dev/null 2>&1 \
            || echo "Warning: could not release TLC resource reservation." >&2
    fi
    rm -rf "$CONTROL_DIR" "$METADIR"
    exit "$rc"
}
trap cleanup EXIT

publish_admission() {
    local status="$1"
    local owner_pid="$2"
    local output="$3"
    local status_file="${SPECULAR_TLC_ADMISSION_STATUS:-}"
    [ -n "$status_file" ] || return 0
    local tmp="${status_file}.$$.tmp"
    {
        printf '%s\n' "$status"
        printf '%s\n' "$owner_pid"
        printf '%s\n' "$output"
    } > "$tmp" && mv -f "$tmp" "$status_file"
}

process_running() {
    local pid="$1"
    local state
    [ -n "$pid" ] || return 1
    state="$(ps -o stat= -p "$pid" 2>/dev/null || true)"
    kill -0 "$pid" 2>/dev/null && [[ "$state" != Z* ]]
}

lifeline_watch() {
    trap - EXIT CHLD
    # After Java exits, the wrapper retires this reader without cancellation.
    trap 'exit 0' USR1
    # Ordinary worker cleanup signals the wrapper's whole process group. Keep
    # this last-resort cleanup alive long enough to stop a stubborn Java.
    trap 'trap "" TERM INT HUP; : > "$STOP_FILE"; stop_managed_owner 2>/dev/null; exit' TERM INT HUP
    printf 'ready\n' > "$LIFELINE_STATUS" || return 2
    # The worker alone holds the write end. A blocking shell read uses no
    # polling CPU and receives EOF even when that worker is SIGKILLed.
    IFS= read -r -u "$MANAGED_LIFELINE_FD" _ || true
    : > "$STOP_FILE"
    stop_managed_owner
}

managed_child_exit() {
    [ "$HANDLING_CHILD_EXIT" = false ] || return
    HANDLING_CHILD_EXIT=true
    local child owner_running=false lifeline_running=false watchdog_running=false
    # jobs and read are shell builtins. This runs only on child-exit events,
    # not on a timer. Bash 3.2 (macOS /bin/bash) never runs CHLD traps in
    # scripts, so there helper or watchdog loss goes unnoticed; worker loss is
    # still handled by the lifeline.
    jobs -pr > "$CONTROL_DIR/running-jobs"
    while IFS= read -r child; do
        [ "$child" != "$TLC_PID" ] || owner_running=true
        [ "$child" != "$LIFELINE_PID" ] || lifeline_running=true
        [ "$child" != "$WATCHDOG_PID" ] || watchdog_running=true
    done < "$CONTROL_DIR/running-jobs"
    if [ -n "$WATCHDOG_PID" ] && [ "$watchdog_running" = false ]; then
        wait "$WATCHDOG_PID" 2>/dev/null
        local watchdog_rc=$?
        WATCHDOG_PID=""
        if [ "$watchdog_rc" -eq 124 ]; then
            WATCHDOG_TIMED_OUT=true
        else
            WATCHDOG_FAILED=true
            echo "Error: TLC timeout watchdog exited unexpectedly; stopping TLC." >&2
        fi
        if [ "$owner_running" = true ]; then
            stop_managed_owner || true
        fi
    fi
    if [ "$owner_running" = true ] && [ "$lifeline_running" = false ]; then
        if [ ! -e "$STOP_FILE" ]; then
            LIFELINE_FAILED=true
            echo "Error: TLC lifeline helper exited unexpectedly; stopping TLC." >&2
        fi
        stop_managed_owner || true
    fi
    HANDLING_CHILD_EXIT=false
}

register_owner_with_stop_gate() {
    local gate_work_dir="${SPECULAR_STOP_GATE_WORK_DIR:-${SPECULAR_WORK_DIR:-}}"
    [ -n "$gate_work_dir" ] || return 0
    local registry_dir="$gate_work_dir/.stop-gate/background-pids"
    local registry_file="$registry_dir/${TLC_PID}.pid"
    local registry_tmp="$registry_dir/.${TLC_PID}.$$.owner.tmp"
    if mkdir -p "$registry_dir" \
        && printf '%s\n' "$TLC_PID" > "$registry_tmp" \
        && mv -f "$registry_tmp" "$registry_file"; then
        return 0
    fi
    rm -f "$registry_tmp" 2>/dev/null || true
    return 1
}

echo -e "${YELLOW}Executing Command:${NC}"
printf '%q ' "${CHECKER_CMD[@]}"
echo ""
echo ""

# The resource owner takes a lifetime flock in the shared run state, publishes
# admission, waits for START, and then execs the checker without changing PID. The lock
# therefore remains held by the checker even if this wrapper is SIGKILLed, and remains
# visible to admissions in other PID namespaces.
"${SPECULAR_PYTHON:-python3}" "$RESOURCE_GUARD" owner \
    --heap "$MEMORY" \
    --offheap "$OFFHEAP_MEMORY" \
    --workers "$RESOLVED_WORKERS" \
    --workers-label "$WORKERS" \
    --lease-file "$LEASE_FILE" \
    --status-file "$OWNER_STATUS" \
    --report-file "$ADMISSION_OUTPUT_FILE" \
    --start-file "$START_FILE" \
    --stop-file "$STOP_FILE" \
    --parent-pid "$$" \
    --identity-file "$OWNER_IDENTITY" \
    -- "${CHECKER_CMD[@]}" > >(tee "$LOG_FILE") 2>&1 &
TLC_PID=$!

for _ in {1..600}; do
    if [ -s "$OWNER_STATUS" ]; then
        break
    fi
    if ! process_running "$TLC_PID"; then
        # The owner may publish its status and exit between the status probe
        # above and this liveness check. Prefer the published handshake so its
        # report follows the normal stdout path.
        if [ -s "$OWNER_STATUS" ]; then
            break
        fi
        wait "$TLC_PID" 2>/dev/null
        ADMISSION_RC=$?
        TLC_PID=""
        [ "$ADMISSION_RC" -ne 0 ] || ADMISSION_RC=2
        ADMISSION_OUTPUT="$(cat "$ADMISSION_OUTPUT_FILE" 2>/dev/null || true)"
        [ -n "$ADMISSION_OUTPUT" ] || ADMISSION_OUTPUT="TLC resource owner exited before publishing admission."
        printf '%s\n' "$ADMISSION_OUTPUT" >&2
        publish_admission rejected "" "$ADMISSION_OUTPUT" || true
        exit "$ADMISSION_RC"
    fi
    sleep 0.05
done

if [ ! -s "$OWNER_STATUS" ]; then
    ADMISSION_OUTPUT="TLC resource owner did not publish admission within 30 seconds."
    echo "Error: $ADMISSION_OUTPUT" >&2
    touch "$STOP_FILE"
    kill "$TLC_PID" 2>/dev/null || true
    wait "$TLC_PID" 2>/dev/null || true
    TLC_PID=""
    publish_admission rejected "" "$ADMISSION_OUTPUT" || true
    exit 2
fi

ADMISSION_RESULT="$(tr -d '[:space:]' < "$OWNER_STATUS")"
ADMISSION_OUTPUT="$(cat "$ADMISSION_OUTPUT_FILE" 2>/dev/null || true)"
printf '%s\n' "$ADMISSION_OUTPUT"

if [ "$ADMISSION_RESULT" != "admitted" ]; then
    touch "$STOP_FILE"
    publish_admission rejected "" "$ADMISSION_OUTPUT" || true
    wait "$TLC_PID" 2>/dev/null
    ADMISSION_RC=$?
    TLC_PID=""
    [ "$ADMISSION_RC" -ne 0 ] || ADMISSION_RC=2
    exit "$ADMISSION_RC"
fi

CHECK_STARTED=$SECONDS
if [ "$TIMEOUT_SECONDS" -gt 0 ]; then
    "${SPECULAR_PYTHON:-python3}" "$RESOURCE_GUARD" watchdog \
        --pid "$TLC_PID" \
        --seconds "$TIMEOUT_SECONDS" \
        --status-file "$WATCHDOG_STATUS" &
    WATCHDOG_PID=$!
    WATCHDOG_READY=false
    for _ in {1..100}; do
        if grep -qx 'ready' "$WATCHDOG_STATUS" 2>/dev/null; then
            WATCHDOG_READY=true
            break
        fi
        if ! process_running "$WATCHDOG_PID"; then
            wait "$WATCHDOG_PID" 2>/dev/null
            WATCHDOG_RC=$?
            WATCHDOG_PID=""
            WATCHDOG_ERROR="TLC timeout watchdog failed during startup (exit $WATCHDOG_RC)."
            echo "Error: $WATCHDOG_ERROR" >&2
            touch "$STOP_FILE"
            publish_admission rejected "" "$WATCHDOG_ERROR" || true
            wait "$TLC_PID" 2>/dev/null || true
            TLC_PID=""
            exit 2
        fi
        sleep 0.05
    done
    if [ "$WATCHDOG_READY" != true ]; then
        WATCHDOG_ERROR="TLC timeout watchdog did not become ready."
        echo "Error: $WATCHDOG_ERROR" >&2
        touch "$STOP_FILE"
        publish_admission rejected "" "$WATCHDOG_ERROR" || true
        exit 2
    fi
fi

# Establish the blocking reader before START. It holds neither the worker's
# write end nor its locks, so worker loss cannot leave cancellation unserved.
if [ -n "$MANAGED_WORKER_LOCK" ]; then
    lifeline_watch &
    LIFELINE_PID=$!
    printf '%s\n' "$LIFELINE_PID" > "$CONTROL_DIR/lifeline.pid"
    LIFELINE_READY=false
    for _ in {1..100}; do
        if grep -qx 'ready' "$LIFELINE_STATUS" 2>/dev/null \
            && process_running "$LIFELINE_PID"; then
            LIFELINE_READY=true
            break
        fi
        if ! process_running "$LIFELINE_PID"; then
            break
        fi
        sleep 0.05
    done
    if [ "$LIFELINE_READY" != true ]; then
        LIFELINE_ERROR="TLC lifeline helper did not become ready."
        echo "Error: $LIFELINE_ERROR" >&2
        touch "$STOP_FILE"
        publish_admission rejected "" "$LIFELINE_ERROR" || true
        exit 2
    fi
    # Replay needs the same worker lifeline for its own resource owner.
    if [ "$REPLAY_FORMAT" = none ]; then
        eval "exec $MANAGED_LIFELINE_FD<&-"
    fi
fi

# The long-lived wrapper owns this registration instead of relying on the
# short-lived background launcher. Publish the stable holder/Java PID before
# START so even SIGKILL during launcher handoff cannot hide a live TLC from the
# agent stop gate.
if ! register_owner_with_stop_gate; then
    WATCHDOG_ERROR="could not register the TLC owner with the Specular stop gate."
    echo "Error: $WATCHDOG_ERROR" >&2
    touch "$STOP_FILE"
    publish_admission rejected "" "$WATCHDOG_ERROR" || true
    exit 2
fi

touch "$START_FILE"
if ! publish_admission admitted "$TLC_PID" "$ADMISSION_OUTPUT"; then
    echo "Error: could not report TLC admission to the background launcher." >&2
    exit 2
fi

WATCHDOG_FAILED=false
WATCHDOG_TIMED_OUT=false
LIFELINE_FAILED=false
HANDLING_CHILD_EXIT=false
if [ -n "$LIFELINE_PID" ]; then
    trap managed_child_exit CHLD
    managed_child_exit
elif [ -n "$WATCHDOG_PID" ]; then
    while process_running "$TLC_PID"; do
        if ! process_running "$WATCHDOG_PID"; then
            wait "$WATCHDOG_PID" 2>/dev/null
            WATCHDOG_RC=$?
            WATCHDOG_PID=""
            if [ "$WATCHDOG_RC" -eq 124 ]; then
                WATCHDOG_TIMED_OUT=true
            else
                WATCHDOG_FAILED=true
                echo "Error: TLC timeout watchdog exited while TLC was running (exit $WATCHDOG_RC); stopping TLC." >&2
                kill "$TLC_PID" 2>/dev/null || true
            fi
            break
        fi
        sleep 0.1
    done
fi

wait "$TLC_PID"
EXIT_CODE=$?
trap - CHLD
TLC_PID=""
if [ -n "$LIFELINE_PID" ]; then
    kill -USR1 %lifeline_watch 2>/dev/null || true
    wait "$LIFELINE_PID" 2>/dev/null || true
    LIFELINE_PID=""
    # Cancellation is not success even if Java handles SIGTERM with exit 0.
    [ ! -e "$STOP_FILE" ] || EXIT_CODE=143
fi
WATCHDOG_STOPPED=false
# A watchdog that already fired is only finishing its own exit; let it report 124.
if [ -n "$WATCHDOG_PID" ] && process_running "$WATCHDOG_PID" \
    && ! grep -qx 'timed-out' "$WATCHDOG_STATUS" 2>/dev/null; then
    kill "$WATCHDOG_PID" 2>/dev/null || true
    WATCHDOG_STOPPED=true
fi
if [ -n "$WATCHDOG_PID" ]; then
    wait "$WATCHDOG_PID" 2>/dev/null
    WATCHDOG_RC=$?
    WATCHDOG_PID=""
    if [ "$WATCHDOG_STOPPED" != true ]; then
        if [ "$WATCHDOG_RC" -eq 124 ]; then
            WATCHDOG_TIMED_OUT=true
        elif [ "$WATCHDOG_RC" -ne 0 ]; then
            WATCHDOG_FAILED=true
            echo "Error: TLC timeout watchdog failed (exit $WATCHDOG_RC)." >&2
        fi
    fi
fi
if [ "$WATCHDOG_FAILED" = true ] || [ "$LIFELINE_FAILED" = true ]; then
    EXIT_CODE=2
elif [ "$WATCHDOG_TIMED_OUT" = true ]; then
    EXIT_CODE=124
fi
# Drain the process-substitution tee before printing the final status.
wait 2>/dev/null || true

if [ -n "$REPLAY_INVARIANT" ]; then
    exit "$EXIT_CODE"
fi

# Keep the original checker result, even if TLC cannot reproduce it.
if [ "$REPLAY_FORMAT" != none ] && [ "$EXIT_CODE" -eq 12 ]; then
    "${SPECULAR_PYTHON:-python3}" "$RESOURCE_GUARD" release --lease-file "$LEASE_FILE"
    remaining=60
    if [ "$TIMEOUT_SECONDS" -gt 0 ]; then
        remaining=$((TIMEOUT_SECONDS - SECONDS + CHECK_STARTED))
    fi
    verdict=$("${SPECULAR_PYTHON:-python3}" "$RUNTIME_ROOT/scripts/tlc/replay.py" "$SPEC_FILE" "$CONFIG_FILE" \
        "$LOG_FILE" "$JSON_DUMPTRACE" "$CONTROL_DIR" "$remaining") || verdict="TLC replay: unconfirmed (replay failed)"
    if [ -n "$verdict" ]; then
        echo "$verdict" | tee -a "$LOG_FILE"
        if [ -n "$MANAGED_WORKER_LOCK" ]; then
            echo "$verdict" > "$LOG_FILE.replay"
        fi
    fi
fi

echo ""
echo -e "${GREEN}================================${NC}"
if [ $EXIT_CODE -eq 0 ]; then
    echo -e "${GREEN}✓ Completed successfully${NC}"
    if [ "$CONTINUE_ON_ERROR" = true ]; then
        echo "Check $LOG_FILE for violations reported under -C."
    elif [ "$SIMULATE_MODE" = true ] && [ -n "$SIMULATE_FILE" ]; then
        echo -e "${GREEN}Traces generated at: $SIMULATE_FILE*${NC}"
    elif [ "$SIMULATE_MODE" = false ]; then
        echo -e "${GREEN}$SUCCESS_MESSAGE${NC}"
    fi
elif [ $EXIT_CODE -eq 124 ]; then
    echo -e "${YELLOW}⚠ Timed out${NC}"
elif [ $EXIT_CODE -eq 12 ]; then
    echo -e "${YELLOW}⚠ $VIOLATION_MESSAGE${NC}"
    echo -e "${YELLOW}Please check log: $LOG_FILE${NC}"
else
    echo -e "${YELLOW}⚠ Exited abnormally (exit code: $EXIT_CODE)${NC}"
fi
echo -e "${GREEN}================================${NC}"

exit $EXIT_CODE
