# Sourced by run_model_check.sh. Keep JVM options before the TLC main class.
prepare_backend() {
    local jar="$RUNTIME_ROOT/lib/tla2tools.jar"
    local modules="$RUNTIME_ROOT/lib/CommunityModules-deps.jar"
    if [ ! -f "$jar" ]; then
        echo "Error: tla2tools.jar not found at $jar"
        return 1
    fi
    CHECKER_NAME=TLC
    MEMORY=${MEMORY:-50G}
    OFFHEAP_MEMORY=${OFFHEAP_MEMORY:-200G}
    CHECKPOINT_MINUTES=${CHECKPOINT_MINUTES:-10}
    if [ "$WORKERS" = auto ]; then
        # Account for the same processor count the JVM will see at startup.
        RESOLVED_WORKERS="$(java "$RUNTIME_ROOT/scripts/tlc/PrintAvailableProcessors.java" 2>/dev/null)"
    fi
    CHECKER_CMD=(
        java
        -XX:+UseParallelGC
        -Dtlc2.tool.fp.FPSet.impl=tlc2.tool.fp.OffHeapDiskFPSet
        "-XX:MaxDirectMemorySize=${OFFHEAP_MEMORY}"
        "-Xmx${MEMORY}"
        "-Xms${MEMORY}"
    )
    if [ "$CDOT_MODE" = true ]; then
        CHECKER_CMD+=(-Dtlc2.tool.impl.Tool.cdot=true)
    fi
    if [ -f "$modules" ]; then
        jar="$modules:$jar"
    fi
    CHECKER_CMD+=(-cp "$jar")
    if [ -n "$REPLAY_INVARIANT" ]; then
        USE_TLC_FLAGS=false
        CHECKER_CMD+=("$RUNTIME_ROOT/scripts/tlc/Replay.java" "$REPLAY_INVARIANT" "$SPEC_FILE" "$CONFIG_FILE")
    else
        CHECKER_CMD+=(tlc2.TLC)
    fi
}
