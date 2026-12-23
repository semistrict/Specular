//! Shared Stateright runtime for Specular verification suites.
//!
//! Generated `spec/` crates depend on `specular_stateright` to get:
//! - Exhaustive BFS and symmetry-reduced DFS model checking with TLC-compatible output
//! - Multi-threaded random simulation (`-S`)
//! - Exact finite-state TLA+ `P ~> Q` liveness checking under `WF`/`SF` fairness
//!   with concrete lasso counterexample reconstruction
//! - Category A (linear cursor) and Category B (timebox partial-order `viable_pids`)
//!   NDJSON trace validation with memoized search, bounded silent actions,
//!   post-state validation, action coverage, and mismatch diagnostics
//! - A uniform CLI (`check`, `simulate`, `trace`, `list-configs`)

pub mod check;
pub mod cli;
pub mod format;
pub mod liveness;
pub mod trace;

pub use check::{
    check_bfs, check_sym_dfs, default_threads, simulate, CheckOptions, CheckOutcome, SearchMode,
    SimulateOptions, Violation, EXIT_ERROR, EXIT_OK, EXIT_VIOLATION,
};
pub use cli::SpecApp;
pub use format::{dump_trace_json, format_lasso, format_violation};
pub use liveness::{
    check_leads_to, Fairness, LassoCounterexample, LivenessProperty, LivenessResult, StateGraph,
};
pub use trace::{
    load_ndjson_file, load_ndjson_file_with_meta, parse_ndjson, parse_ndjson_with_meta,
    validate_trace, validate_trace_file, validate_trace_parsed, ParsedTrace, TraceAdapter,
    TraceEvent, TraceFailure, TraceMode, TraceOptions, TraceValidationReport,
};
pub use stateright;
