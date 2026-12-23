# WarpSpec's tlc subcommand accepts the shared TLC flags.
prepare_backend() {
    CHECKER_NAME=WarpSpec
    REPLAY_FORMAT=json
    if [ "$CONTINUE_ON_ERROR" = true ]; then
        if [ -n "$JSON_DUMPTRACE" ]; then
            echo "Error: WarpSpec cannot write a JSON trace (-j) with -C. Omit -C to save the first counterexample."
            return 1
        fi
        if [ "$SIMULATE_MODE" = true ]; then
            echo "Error: WarpSpec cannot combine -C with simulation (-S). Omit -C."
            return 1
        fi
    fi
    prepare_native tlc || return 1
    if [ "$CONTINUE_ON_ERROR" = true ] && [ "$CHECKPOINT_MINUTES" -gt 0 ]; then
        echo "Error: WarpSpec cannot combine -C with checkpointing. Use -k 0."
        return 1
    fi
}
