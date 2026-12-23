//! NDJSON trace validation engine supporting:
//! - Category A (linear cursor with silent-budget-aware memoized search, bounded silent actions,
//!   and transparent support for both flat events and Specular's `{"tag":"trace","event":{...}}`
//!   envelope)
//! - Category B (per-thread timebox interval partial-order search via `viable_pids` with strict
//!   validation of thread IDs and unsigned/signed 64-bit interval bounds)
//!
//! Includes post-state validation, optional invariant checking, rich mismatch diagnostics,
//! O(1)-step history tracking, action coverage reporting, and `validate.sh`-compatible progress markers.

use std::collections::{BTreeMap, HashMap};
use std::fmt::Debug;
use std::fs;
use std::hash::Hash;
use std::path::Path;

use serde::Serialize;
use serde_json::Value;

/// One parsed event from an NDJSON trace file.
#[derive(Clone, Debug)]
pub struct TraceEvent {
    /// 1-based line number in the NDJSON file.
    pub line: usize,
    /// Full JSON object for this trace line.
    pub raw: Value,
}

impl TraceEvent {
    /// Returns the nested `"event"` object when the trace uses Specular's
    /// `{"tag":"trace","event":{"name":...,"state":...}}` envelope, otherwise `&self.raw`.
    pub fn payload(&self) -> &Value {
        match self.raw.get("event") {
            Some(obj @ Value::Object(_)) => obj,
            _ => &self.raw,
        }
    }

    pub fn event_name(&self) -> Option<&str> {
        if let Some(ev) = self.raw.get("event") {
            if let Some(s) = ev.as_str() {
                return Some(s);
            }
            if let Some(obj) = ev.as_object() {
                return obj
                    .get("name")
                    .or_else(|| obj.get("action"))
                    .or_else(|| obj.get("event"))
                    .and_then(Value::as_str);
            }
        }
        self.raw
            .get("action")
            .or_else(|| self.raw.get("name"))
            .and_then(Value::as_str)
    }

    pub fn field(&self, key: &str) -> Option<&Value> {
        self.payload().get(key).or_else(|| self.raw.get(key))
    }

    pub fn str_field(&self, key: &str) -> Option<&str> {
        self.field(key).and_then(Value::as_str)
    }

    pub fn i64_field(&self, key: &str) -> Option<i64> {
        self.field(key).and_then(Value::as_i64)
    }

    pub fn u64_field(&self, key: &str) -> Option<u64> {
        self.field(key).and_then(Value::as_u64)
    }

    pub fn bool_field(&self, key: &str) -> Option<bool> {
        self.field(key).and_then(Value::as_bool)
    }

    /// Returns the nested `"state"` object (in either the event payload or top-level record),
    /// falling back to the event payload object.
    pub fn state_obj(&self) -> &Value {
        let payload = self.payload();
        payload
            .get("state")
            .or_else(|| self.raw.get("state"))
            .unwrap_or(payload)
    }

    /// Returns the optional `"msg"` object inside the event payload or top-level record.
    pub fn msg_obj(&self) -> Option<&Value> {
        self.payload().get("msg").or_else(|| self.raw.get("msg"))
    }

    /// Thread / process / node identifier for Category B per-thread timebox streams.
    pub fn pid(&self) -> Option<String> {
        for key in ["pid", "tid", "thread", "worker", "nid", "node"] {
            if let Some(val) = self.field(key) {
                if let Some(s) = val.as_str() {
                    if !s.is_empty() {
                        return Some(s.to_string());
                    }
                }
                if let Some(n) = val.as_u64() {
                    return Some(n.to_string());
                }
                if let Some(n) = val.as_i64() {
                    return Some(n.to_string());
                }
            }
        }
        None
    }

    fn parse_ts(val: &Value) -> Option<i128> {
        val.as_u64()
            .map(i128::from)
            .or_else(|| val.as_i64().map(i128::from))
    }

    /// Timebox interval start timestamp (supports full signed and unsigned 64-bit integers).
    pub fn start_ts(&self) -> Option<i128> {
        for key in ["start", "start_ts", "ts_start", "begin"] {
            if let Some(v) = self.field(key) {
                return Self::parse_ts(v);
            }
        }
        None
    }

    /// Timebox interval end timestamp (supports full signed and unsigned 64-bit integers).
    pub fn end_ts(&self) -> Option<i128> {
        for key in ["end", "end_ts", "ts_end", "finish"] {
            if let Some(v) = self.field(key) {
                return Self::parse_ts(v);
            }
        }
        None
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TraceMode {
    /// Linear total-order event cursor (distributed / message-passing systems).
    CategoryA,
    /// Per-thread timebox interval partial-order search via `viable_pids` (concurrent / lock-free systems).
    CategoryB,
}

/// Trait implemented by generated `spec/src/trace.rs` adapters.
pub trait TraceAdapter {
    type State: Clone + Debug + Eq + Hash + Serialize;

    /// Initial model state(s) for this trace.
    fn init_states(&self, events: &[TraceEvent]) -> Vec<Self::State>;

    /// Initial model state(s) with access to parsed `"tag": "config"` / `"meta"` header records.
    /// Defaults to delegating to `init_states(events)`.
    fn init_states_with_config(
        &self,
        events: &[TraceEvent],
        _configs: &[TraceEvent],
    ) -> Vec<Self::State> {
        self.init_states(events)
    }

    /// Nondeterministic model transitions matching `event` from `state`.
    /// Returns `(action_name, next_state)` pairs.
    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)>;

    /// Tightly constrained silent actions permitted without consuming a trace event.
    fn silent_steps(
        &self,
        _state: &Self::State,
        _next_event: Option<&TraceEvent>,
    ) -> Vec<(String, Self::State)> {
        Vec::new()
    }

    /// Verify that `state` matches the post-state fields captured in `event`.
    /// Return `Err(description)` with exact expected-vs-actual field mismatch details.
    fn validate_post_state(&self, _state: &Self::State, _event: &TraceEvent) -> Result<(), String> {
        Ok(())
    }

    /// Optional safety invariants checked on every validated trace state when `--check-invariants` is set.
    #[allow(clippy::type_complexity)]
    fn invariants(&self) -> Vec<(&'static str, Box<dyn Fn(&Self::State) -> bool>)> {
        Vec::new()
    }

    /// Category A (default) or Category B timebox validation mode.
    fn mode(&self) -> TraceMode {
        TraceMode::CategoryA
    }
}

#[derive(Clone, Debug)]
pub struct TraceOptions {
    pub max_silent_per_event: usize,
    pub max_total_silent: usize,
    pub check_invariants: bool,
    pub emit_progress: bool,
}

impl Default for TraceOptions {
    fn default() -> Self {
        Self {
            max_silent_per_event: 16,
            max_total_silent: 10_000,
            check_invariants: false,
            emit_progress: false,
        }
    }
}

#[derive(Clone, Debug)]
pub struct TraceFailure {
    pub matched_events: usize,
    pub total_events: usize,
    pub line: Option<usize>,
    pub event_json: Option<String>,
    pub viable_pids: Vec<String>,
    pub last_state_json: String,
    pub diagnostics: Vec<String>,
    pub invariant_violation: Option<String>,
}

#[derive(Clone, Debug)]
pub struct TraceValidationReport {
    pub passed: bool,
    pub mode: TraceMode,
    pub events_total: usize,
    pub events_matched: usize,
    pub states_explored: usize,
    pub action_coverage: BTreeMap<String, usize>,
    pub silent_coverage: BTreeMap<String, usize>,
    pub failure: Option<TraceFailure>,
}

/// Parsed NDJSON capture preserving both trace events and metadata/config header lines.
#[derive(Clone, Debug, Default)]
pub struct ParsedTrace {
    pub events: Vec<TraceEvent>,
    pub configs: Vec<TraceEvent>,
}

/// Parse NDJSON text into trace events and preserved `"tag": "config"` / `"meta"` header records.
pub fn parse_ndjson_with_meta(text: &str) -> Result<ParsedTrace, String> {
    let mut events = Vec::new();
    let mut configs = Vec::new();
    for (idx, raw_line) in text.lines().enumerate() {
        let trimmed = raw_line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with("//") {
            continue;
        }
        let val: Value = serde_json::from_str(trimmed)
            .map_err(|e| format!("NDJSON parse error on line {}: {e}", idx + 1))?;
        let is_meta = val
            .get("tag")
            .or_else(|| val.get("type"))
            .and_then(Value::as_str)
            .is_some_and(|t| matches!(t, "config" | "meta" | "header"));
        let record = TraceEvent {
            line: idx + 1,
            raw: val,
        };
        if is_meta && record.raw.get("event").is_none() && record.raw.get("action").is_none() {
            configs.push(record);
            continue;
        }
        events.push(record);
    }
    Ok(ParsedTrace { events, configs })
}

/// Parse NDJSON text into trace events (discarding config/meta headers).
/// Use `parse_ndjson_with_meta` when config header records are needed by `init_states_with_config`.
pub fn parse_ndjson(text: &str) -> Result<Vec<TraceEvent>, String> {
    Ok(parse_ndjson_with_meta(text)?.events)
}

pub fn load_ndjson_file_with_meta(path: &Path) -> Result<ParsedTrace, String> {
    let text = fs::read_to_string(path)
        .map_err(|e| format!("Failed to read trace file {}: {e}", path.display()))?;
    parse_ndjson_with_meta(&text)
}

pub fn load_ndjson_file(path: &Path) -> Result<Vec<TraceEvent>, String> {
    Ok(load_ndjson_file_with_meta(path)?.events)
}

pub fn validate_trace_file<T: TraceAdapter>(
    adapter: &T,
    path: &Path,
    opts: &TraceOptions,
) -> Result<TraceValidationReport, String> {
    let parsed = load_ndjson_file_with_meta(path)?;
    Ok(validate_trace_parsed(adapter, &parsed, opts))
}

pub fn validate_trace_parsed<T: TraceAdapter>(
    adapter: &T,
    parsed: &ParsedTrace,
    opts: &TraceOptions,
) -> TraceValidationReport {
    match adapter.mode() {
        TraceMode::CategoryA => validate_category_a(adapter, &parsed.events, &parsed.configs, opts),
        TraceMode::CategoryB => validate_category_b(adapter, &parsed.events, &parsed.configs, opts),
    }
}

pub fn validate_trace<T: TraceAdapter>(
    adapter: &T,
    events: &[TraceEvent],
    opts: &TraceOptions,
) -> TraceValidationReport {
    match adapter.mode() {
        TraceMode::CategoryA => validate_category_a(adapter, events, &[], opts),
        TraceMode::CategoryB => validate_category_b(adapter, events, &[], opts),
    }
}

fn check_invariants_for<S>(
    invariants: &[(&'static str, Box<dyn Fn(&S) -> bool>)],
    state: &S,
) -> Option<String> {
    for (name, pred) in invariants {
        if !pred(state) {
            return Some((*name).to_string());
        }
    }
    None
}

fn format_state_diagnostic<S: Serialize + Debug>(state: &S) -> String {
    serde_json::to_string(state).unwrap_or_else(|err| format!("{state:?} (json error: {err})"))
}

fn emit_progress_pct(matched: usize, total: usize, last_pct: &mut usize, enabled: bool) {
    if !enabled || total == 0 {
        return;
    }
    let pct = ((matched * 99) / total).min(99);
    if pct > *last_pct {
        *last_pct = pct;
        println!("<<\"Progress %:\", {pct}>>");
    }
}

/// Parent-linked history arena so DFS frames never clone the trace prefix (O(1) per step).
struct StepNode {
    parent: Option<usize>,
    action: String,
    is_silent: bool,
}

fn reconstruct_coverage(
    arena: &[StepNode],
    tail: Option<usize>,
) -> (BTreeMap<String, usize>, BTreeMap<String, usize>) {
    let mut action_coverage = BTreeMap::new();
    let mut silent_coverage = BTreeMap::new();
    let mut cur = tail;
    while let Some(idx) = cur {
        let node = &arena[idx];
        if node.is_silent {
            *silent_coverage.entry(node.action.clone()).or_insert(0) += 1;
        } else {
            *action_coverage.entry(node.action.clone()).or_insert(0) += 1;
        }
        cur = node.parent;
    }
    (action_coverage, silent_coverage)
}

/// Budget-aware Pareto dominance memoization: a previous visit at `(key)` dominates the
/// current visit iff it used `<= silent_since` AND `<= total_silent` (leaving at least as
/// much of both silent budgets for the remainder of the search).
fn record_visit<K: Eq + Hash>(
    visited: &mut HashMap<K, Vec<(usize, usize)>>,
    key: K,
    silent_since: usize,
    total_silent: usize,
) -> bool {
    let entry = visited.entry(key).or_default();
    if entry
        .iter()
        .any(|&(ps, pt)| ps <= silent_since && pt <= total_silent)
    {
        return false;
    }
    entry.retain(|&(ps, pt)| !(silent_since <= ps && total_silent <= pt));
    entry.push((silent_since, total_silent));
    true
}

fn empty_trace_report<T: TraceAdapter>(
    mode: TraceMode,
    init_states: &[T::State],
    invariants: &[(&'static str, Box<dyn Fn(&T::State) -> bool>)],
) -> TraceValidationReport {
    let mut inv_violation = None;
    let mut diags = vec![
        "trace contains 0 events; an empty capture cannot demonstrate conformance".to_string(),
    ];
    let last_state_json = if let Some(first) = init_states.first() {
        for init in init_states {
            if let Some(inv) = check_invariants_for(invariants, init) {
                inv_violation = Some(inv.clone());
                diags.push(format!("initial state violates invariant {inv}"));
                break;
            }
        }
        format_state_diagnostic(first)
    } else {
        diags.push("init_states() returned no initial states".to_string());
        "null".to_string()
    };
    TraceValidationReport {
        passed: false,
        mode,
        events_total: 0,
        events_matched: 0,
        states_explored: init_states.len(),
        action_coverage: BTreeMap::new(),
        silent_coverage: BTreeMap::new(),
        failure: Some(TraceFailure {
            matched_events: 0,
            total_events: 0,
            line: None,
            event_json: None,
            viable_pids: Vec::new(),
            last_state_json,
            diagnostics: diags,
            invariant_violation: inv_violation,
        }),
    }
}

fn validate_category_a<T: TraceAdapter>(
    adapter: &T,
    events: &[TraceEvent],
    configs: &[TraceEvent],
    opts: &TraceOptions,
) -> TraceValidationReport {
    let total = events.len();
    let invariants = if opts.check_invariants {
        adapter.invariants()
    } else {
        Vec::new()
    };

    let init_states = adapter.init_states_with_config(events, configs);
    if total == 0 {
        return empty_trace_report::<T>(TraceMode::CategoryA, &init_states, &invariants);
    }
    if init_states.is_empty() {
        return TraceValidationReport {
            passed: false,
            mode: TraceMode::CategoryA,
            events_total: total,
            events_matched: 0,
            states_explored: 0,
            action_coverage: BTreeMap::new(),
            silent_coverage: BTreeMap::new(),
            failure: Some(TraceFailure {
                matched_events: 0,
                total_events: total,
                line: events.first().map(|e| e.line),
                event_json: events.first().map(|e| e.raw.to_string()),
                viable_pids: Vec::new(),
                last_state_json: "null".to_string(),
                diagnostics: vec!["init_states() returned no initial states".to_string()],
                invariant_violation: None,
            }),
        };
    }

    let mut visited: HashMap<(usize, T::State), Vec<(usize, usize)>> = HashMap::new();
    let mut arena: Vec<StepNode> = Vec::new();
    let mut states_explored = 0usize;
    let mut last_pct = 0usize;
    let mut best_cursor = 0usize;
    let mut best_state_json = format_state_diagnostic(&init_states[0]);
    let mut best_diags: Vec<String> = Vec::new();
    let mut best_inv_violation: Option<String> = None;

    // Each frame: (cursor, state, silent_since_event, total_silent, step_arena_tail)
    let mut stack: Vec<(usize, T::State, usize, usize, Option<usize>)> = Vec::new();
    for init in init_states.into_iter().rev() {
        if let Some(inv) = check_invariants_for(&invariants, &init) {
            best_inv_violation = Some(inv.clone());
            best_diags.push(format!("initial state violates invariant {inv}"));
            continue;
        }
        if record_visit(&mut visited, (0, init.clone()), 0, 0) {
            stack.push((0, init, 0, 0, None));
        }
    }

    while let Some((cursor, state, silent_since, total_silent, tail)) = stack.pop() {
        states_explored += 1;
        emit_progress_pct(cursor, total, &mut last_pct, opts.emit_progress);

        if cursor == total {
            let (action_coverage, silent_coverage) = reconstruct_coverage(&arena, tail);
            return TraceValidationReport {
                passed: true,
                mode: TraceMode::CategoryA,
                events_total: total,
                events_matched: total,
                states_explored,
                action_coverage,
                silent_coverage,
                failure: None,
            };
        }

        let event = &events[cursor];
        let candidates = adapter.step_event(&state, event);
        let mut local_diags = Vec::new();
        let mut local_inv_violation: Option<String> = None;
        let mut matched_any = false;

        // Push silent steps first so explicit event matches are explored first (LIFO).
        if silent_since < opts.max_silent_per_event && total_silent < opts.max_total_silent {
            let silent = adapter.silent_steps(&state, Some(event));
            for (act_name, next_state) in silent.into_iter().rev() {
                if let Some(inv) = check_invariants_for(&invariants, &next_state) {
                    local_diags.push(format!("silent action {act_name} violates invariant {inv}"));
                    local_inv_violation.get_or_insert(inv);
                    continue;
                }
                if record_visit(
                    &mut visited,
                    (cursor, next_state.clone()),
                    silent_since + 1,
                    total_silent + 1,
                ) {
                    let node_idx = arena.len();
                    arena.push(StepNode {
                        parent: tail,
                        action: act_name,
                        is_silent: true,
                    });
                    stack.push((
                        cursor,
                        next_state,
                        silent_since + 1,
                        total_silent + 1,
                        Some(node_idx),
                    ));
                }
            }
        }

        if candidates.is_empty() {
            local_diags.push(format!(
                "no transition enabled for event {:?} at line {}",
                event.event_name().unwrap_or("<unnamed>"),
                event.line
            ));
        }

        for (act_name, next_state) in candidates.into_iter().rev() {
            match adapter.validate_post_state(&next_state, event) {
                Ok(()) => {
                    if let Some(inv) = check_invariants_for(&invariants, &next_state) {
                        local_diags.push(format!(
                            "action {act_name} matched event but violated invariant {inv}"
                        ));
                        local_inv_violation.get_or_insert(inv);
                        continue;
                    }
                    matched_any = true;
                    if record_visit(&mut visited, (cursor + 1, next_state.clone()), 0, total_silent)
                    {
                        let node_idx = arena.len();
                        arena.push(StepNode {
                            parent: tail,
                            action: act_name,
                            is_silent: false,
                        });
                        stack.push((cursor + 1, next_state, 0, total_silent, Some(node_idx)));
                    }
                }
                Err(reason) => {
                    local_diags.push(format!("action {act_name}: post-state mismatch: {reason}"));
                }
            }
        }

        if !matched_any && cursor >= best_cursor {
            if cursor > best_cursor {
                best_cursor = cursor;
                best_diags.clear();
                best_inv_violation = None;
            }
            best_state_json = format_state_diagnostic(&state);
            if best_inv_violation.is_none() {
                best_inv_violation = local_inv_violation;
            }
            for d in local_diags {
                if best_diags.len() < 12 && !best_diags.contains(&d) {
                    best_diags.push(d);
                }
            }
        }
    }

    let failing_event = events.get(best_cursor);
    TraceValidationReport {
        passed: false,
        mode: TraceMode::CategoryA,
        events_total: total,
        events_matched: best_cursor,
        states_explored,
        action_coverage: BTreeMap::new(),
        silent_coverage: BTreeMap::new(),
        failure: Some(TraceFailure {
            matched_events: best_cursor,
            total_events: total,
            line: failing_event.map(|e| e.line),
            event_json: failing_event.map(|e| e.raw.to_string()),
            viable_pids: Vec::new(),
            last_state_json: best_state_json,
            diagnostics: best_diags,
            invariant_violation: best_inv_violation,
        }),
    }
}

/// Compute viable PIDs under Category B timebox partial-order semantics:
/// a thread `p` whose next event is `e_p` is viable iff there is NO other thread `q`
/// with a pending next event `e_q` such that `e_q.end < e_p.start`.
///
/// Precondition: every event in `streams` has already passed `validate_category_b_events`
/// so `start_ts()` and `end_ts()` are guaranteed present and valid.
pub fn viable_pids<'a>(
    streams: &'a BTreeMap<String, Vec<TraceEvent>>,
    cursors: &BTreeMap<String, usize>,
) -> Vec<&'a String> {
    let pending: Vec<(&String, i128, i128)> = streams
        .iter()
        .filter_map(|(pid, evs)| {
            let idx = *cursors.get(pid).unwrap_or(&0);
            evs.get(idx).map(|e| {
                (
                    pid,
                    e.start_ts().expect("validated start_ts"),
                    e.end_ts().expect("validated end_ts"),
                )
            })
        })
        .collect();

    let mut viable = Vec::new();
    for &(pid, p_start, _) in &pending {
        let blocked = pending
            .iter()
            .any(|&(qid, _, q_end)| qid != pid && q_end < p_start);
        if !blocked {
            viable.push(pid);
        }
    }
    viable
}

/// Strictly validate and partition Category B events into per-thread streams.
///
/// Rejects missing/empty thread IDs, missing or non-integer timestamps, inverted intervals
/// (`start > end`), and non-monotonic per-thread intervals (`prev_end > start`).
fn partition_category_b_events(
    events: &[TraceEvent],
) -> Result<BTreeMap<String, Vec<TraceEvent>>, (Option<usize>, Option<String>, String)> {
    let mut streams: BTreeMap<String, Vec<TraceEvent>> = BTreeMap::new();
    let mut prev_end_by_pid: BTreeMap<String, (usize, i128)> = BTreeMap::new();

    for ev in events {
        let Some(pid) = ev.pid() else {
            return Err((
                Some(ev.line),
                Some(ev.raw.to_string()),
                format!(
                    "Category B event at line {} is missing a valid thread ID (pid/tid/thread/worker/nid)",
                    ev.line
                ),
            ));
        };
        let Some(start) = ev.start_ts() else {
            return Err((
                Some(ev.line),
                Some(ev.raw.to_string()),
                format!(
                    "Category B event at line {} (pid={pid}) is missing a valid integer start timestamp",
                    ev.line
                ),
            ));
        };
        let Some(end) = ev.end_ts() else {
            return Err((
                Some(ev.line),
                Some(ev.raw.to_string()),
                format!(
                    "Category B event at line {} (pid={pid}) is missing a valid integer end timestamp",
                    ev.line
                ),
            ));
        };
        if start > end {
            return Err((
                Some(ev.line),
                Some(ev.raw.to_string()),
                format!(
                    "Category B event at line {} (pid={pid}) has inverted interval start={start} > end={end}",
                    ev.line
                ),
            ));
        }
        if let Some(&(prev_line, prev_end)) = prev_end_by_pid.get(&pid) {
            if prev_end > start {
                return Err((
                    Some(ev.line),
                    Some(ev.raw.to_string()),
                    format!(
                        "Category B thread {pid} has non-monotonic interval at line {} (start={start} < previous end={prev_end} at line {prev_line})",
                        ev.line
                    ),
                ));
            }
        }
        prev_end_by_pid.insert(pid.clone(), (ev.line, end));
        streams.entry(pid).or_default().push(ev.clone());
    }
    Ok(streams)
}

fn validate_category_b<T: TraceAdapter>(
    adapter: &T,
    events: &[TraceEvent],
    configs: &[TraceEvent],
    opts: &TraceOptions,
) -> TraceValidationReport {
    let total = events.len();
    let invariants = if opts.check_invariants {
        adapter.invariants()
    } else {
        Vec::new()
    };

    let init_states = adapter.init_states_with_config(events, configs);
    if total == 0 {
        return empty_trace_report::<T>(TraceMode::CategoryB, &init_states, &invariants);
    }

    let streams = match partition_category_b_events(events) {
        Ok(s) => s,
        Err((line, event_json, msg)) => {
            return TraceValidationReport {
                passed: false,
                mode: TraceMode::CategoryB,
                events_total: total,
                events_matched: 0,
                states_explored: 0,
                action_coverage: BTreeMap::new(),
                silent_coverage: BTreeMap::new(),
                failure: Some(TraceFailure {
                    matched_events: 0,
                    total_events: total,
                    line,
                    event_json,
                    viable_pids: Vec::new(),
                    last_state_json: init_states
                        .first()
                        .map(format_state_diagnostic)
                        .unwrap_or_else(|| "null".to_string()),
                    diagnostics: vec![msg],
                    invariant_violation: None,
                }),
            };
        }
    };

    if init_states.is_empty() {
        return TraceValidationReport {
            passed: false,
            mode: TraceMode::CategoryB,
            events_total: total,
            events_matched: 0,
            states_explored: 0,
            action_coverage: BTreeMap::new(),
            silent_coverage: BTreeMap::new(),
            failure: Some(TraceFailure {
                matched_events: 0,
                total_events: total,
                line: events.first().map(|e| e.line),
                event_json: events.first().map(|e| e.raw.to_string()),
                viable_pids: Vec::new(),
                last_state_json: "null".to_string(),
                diagnostics: vec!["init_states() returned no initial states".to_string()],
                invariant_violation: None,
            }),
        };
    }

    let init_cursors: BTreeMap<String, usize> =
        streams.keys().map(|pid| (pid.clone(), 0usize)).collect();
    let mut visited: HashMap<(BTreeMap<String, usize>, T::State), Vec<(usize, usize)>> =
        HashMap::new();
    let mut arena: Vec<StepNode> = Vec::new();
    let mut states_explored = 0usize;
    let mut last_pct = 0usize;
    let mut best_matched = 0usize;
    let mut best_viable: Vec<String> = Vec::new();
    let mut best_state_json = format_state_diagnostic(&init_states[0]);
    let mut best_line: Option<usize> = None;
    let mut best_event_json: Option<String> = None;
    let mut best_diags: Vec<String> = Vec::new();
    let mut best_inv_violation: Option<String> = None;

    let mut stack: Vec<(BTreeMap<String, usize>, usize, T::State, usize, usize, Option<usize>)> =
        Vec::new();
    for init in init_states.into_iter().rev() {
        if let Some(inv) = check_invariants_for(&invariants, &init) {
            best_inv_violation = Some(inv.clone());
            best_diags.push(format!("initial state violates invariant {inv}"));
            continue;
        }
        if record_visit(&mut visited, (init_cursors.clone(), init.clone()), 0, 0) {
            stack.push((init_cursors.clone(), 0, init, 0, 0, None));
        }
    }

    while let Some((cursors, matched, state, silent_since, total_silent, tail)) = stack.pop() {
        states_explored += 1;
        emit_progress_pct(matched, total, &mut last_pct, opts.emit_progress);

        if matched == total {
            let (action_coverage, silent_coverage) = reconstruct_coverage(&arena, tail);
            return TraceValidationReport {
                passed: true,
                mode: TraceMode::CategoryB,
                events_total: total,
                events_matched: total,
                states_explored,
                action_coverage,
                silent_coverage,
                failure: None,
            };
        }

        let viable = viable_pids(&streams, &cursors);
        let mut local_diags = Vec::new();
        let mut local_inv_violation: Option<String> = None;
        let mut matched_any = false;

        if silent_since < opts.max_silent_per_event && total_silent < opts.max_total_silent {
            let silent = adapter.silent_steps(&state, None);
            for (act_name, next_state) in silent.into_iter().rev() {
                if let Some(inv) = check_invariants_for(&invariants, &next_state) {
                    local_diags.push(format!("silent action {act_name} violates invariant {inv}"));
                    local_inv_violation.get_or_insert(inv);
                    continue;
                }
                if record_visit(
                    &mut visited,
                    (cursors.clone(), next_state.clone()),
                    silent_since + 1,
                    total_silent + 1,
                ) {
                    let node_idx = arena.len();
                    arena.push(StepNode {
                        parent: tail,
                        action: act_name,
                        is_silent: true,
                    });
                    stack.push((
                        cursors.clone(),
                        matched,
                        next_state,
                        silent_since + 1,
                        total_silent + 1,
                        Some(node_idx),
                    ));
                }
            }
        }

        for pid in viable.iter().rev() {
            let idx = cursors[*pid];
            let event = &streams[*pid][idx];
            let candidates = adapter.step_event(&state, event);
            if candidates.is_empty() {
                local_diags.push(format!(
                    "pid={pid} line={} event={:?}: no transition enabled",
                    event.line,
                    event.event_name().unwrap_or("<unnamed>")
                ));
                continue;
            }
            for (act_name, next_state) in candidates.into_iter().rev() {
                match adapter.validate_post_state(&next_state, event) {
                    Ok(()) => {
                        if let Some(inv) = check_invariants_for(&invariants, &next_state) {
                            local_diags.push(format!(
                                "pid={pid} action {act_name} violated invariant {inv}"
                            ));
                            local_inv_violation.get_or_insert(inv);
                            continue;
                        }
                        matched_any = true;
                        let mut next_cursors = cursors.clone();
                        *next_cursors.get_mut(*pid).unwrap() += 1;
                        if record_visit(
                            &mut visited,
                            (next_cursors.clone(), next_state.clone()),
                            0,
                            total_silent,
                        ) {
                            let node_idx = arena.len();
                            arena.push(StepNode {
                                parent: tail,
                                action: act_name,
                                is_silent: false,
                            });
                            stack.push((
                                next_cursors,
                                matched + 1,
                                next_state,
                                0,
                                total_silent,
                                Some(node_idx),
                            ));
                        }
                    }
                    Err(reason) => {
                        local_diags.push(format!(
                            "pid={pid} line={} action {act_name}: post-state mismatch: {reason}",
                            event.line
                        ));
                    }
                }
            }
        }

        if !matched_any && matched >= best_matched {
            if matched > best_matched {
                best_matched = matched;
                best_diags.clear();
                best_inv_violation = None;
            }
            best_viable = viable.iter().map(|p| (*p).clone()).collect();
            best_state_json = format_state_diagnostic(&state);
            if best_inv_violation.is_none() {
                best_inv_violation = local_inv_violation;
            }
            if let Some(first_pid) = viable.first() {
                let ev = &streams[*first_pid][cursors[*first_pid]];
                best_line = Some(ev.line);
                best_event_json = Some(ev.raw.to_string());
            }
            for d in local_diags {
                if best_diags.len() < 12 && !best_diags.contains(&d) {
                    best_diags.push(d);
                }
            }
        }
    }

    TraceValidationReport {
        passed: false,
        mode: TraceMode::CategoryB,
        events_total: total,
        events_matched: best_matched,
        states_explored,
        action_coverage: BTreeMap::new(),
        silent_coverage: BTreeMap::new(),
        failure: Some(TraceFailure {
            matched_events: best_matched,
            total_events: total,
            line: best_line,
            event_json: best_event_json,
            viable_pids: best_viable,
            last_state_json: best_state_json,
            diagnostics: best_diags,
            invariant_violation: best_inv_violation,
        }),
    }
}

/// Print a human-readable trace validation report to stdout/stderr.
pub fn print_trace_report(trace_label: &str, report: &TraceValidationReport) {
    let mode = match report.mode {
        TraceMode::CategoryA => "Category A (linear)",
        TraceMode::CategoryB => "Category B (timebox partial-order)",
    };
    if report.passed {
        println!(
            "TRACE PASS ({mode}): {trace_label} — {}/{} events matched ({} states explored)",
            report.events_matched, report.events_total, report.states_explored
        );
        if !report.action_coverage.is_empty() {
            println!("Action coverage:");
            for (action, count) in &report.action_coverage {
                println!("  {action}: {count}");
            }
        }
        if !report.silent_coverage.is_empty() {
            println!("Silent actions:");
            for (action, count) in &report.silent_coverage {
                println!("  {action}: {count}");
            }
        }
    } else {
        eprintln!(
            "TRACE FAIL ({mode}): {trace_label} — matched {}/{} events ({} states explored)",
            report.events_matched, report.events_total, report.states_explored
        );
        if let Some(fail) = &report.failure {
            if let Some(line) = fail.line {
                eprintln!("  Failing line: {line}");
            }
            if !fail.viable_pids.is_empty() {
                eprintln!("  Viable PIDs: {:?}", fail.viable_pids);
            }
            if let Some(ev) = &fail.event_json {
                eprintln!("  Event: {ev}");
            }
            eprintln!("  State at frontier: {}", fail.last_state_json);
            if let Some(inv) = &fail.invariant_violation {
                eprintln!("  Invariant violated: {inv}");
            }
            for diag in &fail.diagnostics {
                eprintln!("  - {diag}");
            }
        }
    }
}
