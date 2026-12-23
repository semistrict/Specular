use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use serde::Serialize;
use specular_stateright::check::{
    check_bfs, check_sym_dfs, check_with_liveness, check_with_liveness_nosym, format_outcome,
    simulate, CheckOptions, SearchMode, SimulateOptions, EXIT_ERROR, EXIT_OK, EXIT_VIOLATION,
};
use specular_stateright::cli::SpecApp;
use specular_stateright::format::{dump_trace_json, format_lasso, format_violation};
use specular_stateright::liveness::{check_leads_to, Fairness, LivenessProperty};
use specular_stateright::trace::{
    parse_ndjson, parse_ndjson_with_meta, validate_trace, validate_trace_parsed, TraceAdapter,
    TraceEvent, TraceMode, TraceOptions,
};
use stateright::{Model, Property, Representative};

fn temp_path(name: &str) -> PathBuf {
    let mut p = std::env::temp_dir();
    p.push(format!("specular_sr_test_{}_{}", std::process::id(), name));
    p
}

// ---------------------------------------------------------------------------
// 1. Toy distributed lock / leader protocol for BFS, Sym-DFS, Simulation, -C, -D, -d
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct LockState {
    holders: [bool; 2],
    epoch: u8,
    stalled: bool,
}

impl Representative for LockState {
    fn representative(&self) -> Self {
        let mut h = self.holders;
        h.sort_unstable();
        Self {
            holders: h,
            epoch: self.epoch,
            stalled: self.stalled,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum LockAction {
    Acquire(usize),
    Release(usize),
    Stall,
}

#[derive(Clone)]
struct LockModel {
    buggy_double_acquire: bool,
    buggy_epoch_overflow: bool,
    allow_stall: bool,
    max_epoch: u8,
}

impl Model for LockModel {
    type State = LockState;
    type Action = LockAction;

    fn init_states(&self) -> Vec<Self::State> {
        vec![LockState {
            holders: [false, false],
            epoch: 0,
            stalled: false,
        }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        if state.stalled {
            return;
        }
        for i in 0..2 {
            if !state.holders[i] {
                if self.buggy_double_acquire || !state.holders[1 - i] {
                    actions.push(LockAction::Acquire(i));
                }
            } else {
                actions.push(LockAction::Release(i));
            }
        }
        if self.allow_stall && state.epoch >= 1 {
            actions.push(LockAction::Stall);
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        let mut next = state.clone();
        match action {
            LockAction::Acquire(i) => {
                next.holders[i] = true;
                next.epoch = next.epoch.saturating_add(1);
            }
            LockAction::Release(i) => {
                next.holders[i] = false;
            }
            LockAction::Stall => {
                next.stalled = true;
            }
        }
        Some(next)
    }

    fn within_boundary(&self, state: &Self::State) -> bool {
        state.epoch <= self.max_epoch
    }

    fn properties(&self) -> Vec<Property<Self>> {
        let mut props = vec![Property::always("MutualExclusion", |_, s: &LockState| {
            !(s.holders[0] && s.holders[1])
        })];
        if self.buggy_epoch_overflow {
            props.push(Property::always("EpochBound", |_, s: &LockState| s.epoch <= 2));
        }
        props
    }
}

#[test]
fn bfs_and_sym_dfs_pass_on_intact_model_and_symmetry_reduces_states() {
    let model = LockModel {
        buggy_double_acquire: false,
        buggy_epoch_overflow: false,
        allow_stall: false,
        max_epoch: 3,
    };
    let opts = CheckOptions {
        workers: 2,
        ..Default::default()
    };
    let bfs = check_bfs(model.clone(), &opts);
    assert!(bfs.passed);
    assert_eq!(bfs.exit_code, EXIT_OK);

    let sym = check_sym_dfs(model, &opts);
    assert!(sym.passed);
    assert_eq!(sym.exit_code, EXIT_OK);
    let sym_distinct = sym.distinct_states.expect("sym distinct states");
    let bfs_distinct = bfs.distinct_states.expect("bfs distinct states");
    assert!(
        sym_distinct < bfs_distinct,
        "symmetry must reduce distinct states ({sym_distinct} vs {bfs_distinct})"
    );
}

#[test]
fn bfs_finds_bug_formats_tlc_trace_and_dumps_json() {
    let model = LockModel {
        buggy_double_acquire: true,
        buggy_epoch_overflow: false,
        allow_stall: false,
        max_epoch: 4,
    };
    let dump = temp_path("lock_bug.json");
    let _ = fs::remove_file(&dump);
    let opts = CheckOptions {
        workers: 1,
        dump_trace_json: Some(dump.clone()),
        ..Default::default()
    };
    let outcome = check_bfs(model, &opts);
    assert!(!outcome.passed);
    assert_eq!(outcome.exit_code, EXIT_VIOLATION);
    assert_eq!(outcome.violations.len(), 1);
    assert_eq!(outcome.violations[0].property, "MutualExclusion");

    let rendered = format_violation(
        &outcome.violations[0].property,
        outcome.violations[0].is_deadlock,
        &outcome.violations[0].path,
    );
    assert!(rendered.contains("Error: Invariant MutualExclusion is violated."));
    assert!(rendered.contains("State 1: <Initial predicate>"));
    assert!(rendered.contains("/\\ holders = [false,false]"));
    assert!(rendered.contains("/\\ holders = [true,true]"));

    let json_text = fs::read_to_string(&dump).expect("JSON trace file written");
    let parsed: serde_json::Value = serde_json::from_str(&json_text).unwrap();
    assert_eq!(parsed["property"], "MutualExclusion");
    assert_eq!(parsed["kind"], "invariant");
    assert!(parsed["states"].as_array().unwrap().len() >= 3);
    let _ = fs::remove_file(&dump);
}

#[test]
fn continue_on_error_collects_multiple_violations() {
    let model = LockModel {
        buggy_double_acquire: true,
        buggy_epoch_overflow: true,
        allow_stall: false,
        max_epoch: 4,
    };
    let opts = CheckOptions {
        workers: 1,
        continue_on_error: true,
        ..Default::default()
    };
    let outcome = check_bfs(model, &opts);
    assert!(!outcome.passed);
    assert_eq!(outcome.exit_code, EXIT_VIOLATION);
    let names: Vec<&str> = outcome
        .violations
        .iter()
        .map(|v| v.property.as_str())
        .collect();
    assert!(names.contains(&"MutualExclusion"), "got {names:?}");
    assert!(names.contains(&"EpochBound"), "got {names:?}");
}

#[test]
fn deadlock_check_and_bounded_depth_behave_as_expected() {
    let deadlocking = LockModel {
        buggy_double_acquire: false,
        buggy_epoch_overflow: false,
        allow_stall: true,
        max_epoch: 3,
    };
    let no_dl = check_bfs(
        deadlocking.clone(),
        &CheckOptions {
            workers: 1,
            deadlock_check: false,
            ..Default::default()
        },
    );
    assert!(no_dl.passed);

    let with_dl = check_bfs(
        deadlocking,
        &CheckOptions {
            workers: 1,
            deadlock_check: true,
            ..Default::default()
        },
    );
    assert!(!with_dl.passed);
    assert_eq!(with_dl.exit_code, EXIT_VIOLATION);
    assert!(with_dl.violations[0].is_deadlock);

    // Bounded depth: EpochBound (epoch <= 2) requires 5 transitions (Acquire/Release x2 + Acquire).
    let deep_bug = LockModel {
        buggy_double_acquire: false,
        buggy_epoch_overflow: true,
        allow_stall: false,
        max_epoch: 4,
    };
    let shallow = check_bfs(
        deep_bug.clone(),
        &CheckOptions {
            workers: 1,
            max_depth: Some(4),
            ..Default::default()
        },
    );
    assert!(shallow.passed, "depth 4 should not reach epoch 3");

    let exact_depth = check_bfs(
        deep_bug,
        &CheckOptions {
            workers: 1,
            max_depth: Some(5),
            ..Default::default()
        },
    );
    assert!(!exact_depth.passed, "inclusive depth 5 must reach epoch 3 violation");
}

#[test]
fn simulation_finds_bug_multithreaded() {
    let model = LockModel {
        buggy_double_acquire: true,
        buggy_epoch_overflow: false,
        allow_stall: false,
        max_epoch: 5,
    };
    let opts = SimulateOptions {
        workers: 2,
        num_traces: 200,
        max_depth: 20,
        seed: Some(42),
        ..Default::default()
    };
    let outcome = simulate(model, &opts);
    assert!(!outcome.passed);
    assert_eq!(outcome.exit_code, EXIT_VIOLATION);
    assert_eq!(outcome.violations[0].property, "MutualExclusion");
}

// ---------------------------------------------------------------------------
// 2. Exact TLA+ P ~> Q liveness under WF / SF + lasso reconstruction
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct StarveState {
    phase: u8, // 0 = ready, 1 = waiting_blocked, 2 = done
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum StarveAction {
    Toggle,
    Finish,
}

#[derive(Clone)]
struct StarveModel;

impl Model for StarveModel {
    type State = StarveState;
    type Action = StarveAction;

    fn init_states(&self) -> Vec<Self::State> {
        vec![StarveState { phase: 0 }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        match state.phase {
            0 => {
                actions.push(StarveAction::Toggle);
                actions.push(StarveAction::Finish);
            }
            1 => {
                actions.push(StarveAction::Toggle);
            }
            2 => {}
            _ => {}
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        match (state.phase, action) {
            (0, StarveAction::Toggle) => Some(StarveState { phase: 1 }),
            (1, StarveAction::Toggle) => Some(StarveState { phase: 0 }),
            (0, StarveAction::Finish) => Some(StarveState { phase: 2 }),
            _ => None,
        }
    }
}

#[test]
fn liveness_distinguishes_stuttering_wf_and_sf_and_builds_valid_lasso() {
    // No fairness: stuttering at phase 0 violates (phase == 0) ~> (phase == 2).
    let no_fair = Fairness::new();
    let res_none = check_leads_to(
        &StarveModel,
        "EventuallyDone",
        |s| s.phase == 0,
        |s| s.phase == 2,
        &no_fair,
    )
    .expect("non-empty graph");
    assert!(res_none.premise_reached);
    assert!(res_none.violated);
    let lasso = res_none.counterexample.expect("stuttering lasso");
    assert!(lasso.stuttering);
    assert!(format_lasso(&lasso).contains("Stuttering"));

    // WF(Finish) + WF(Toggle): Finish is disabled in phase 1, so Toggle can oscillate 0 <-> 1 forever!
    let wf_only = Fairness::new()
        .wf(|_, a| matches!(a, StarveAction::Finish))
        .wf(|_, a| matches!(a, StarveAction::Toggle));
    let res_wf = check_leads_to(
        &StarveModel,
        "EventuallyDone",
        |s| s.phase == 0,
        |s| s.phase == 2,
        &wf_only,
    )
    .expect("non-empty graph");
    assert!(res_wf.violated, "WF(Finish) alone cannot prevent 0 <-> 1 oscillation");
    let lasso_wf = res_wf.counterexample.expect("oscillation lasso");
    assert!(!lasso_wf.stuttering);
    assert!(lasso_wf.cycle.len() >= 2);
    let rendered = format_lasso(&lasso_wf);
    assert!(rendered.contains("Error: Temporal properties were violated (EventuallyDone)."));
    assert!(rendered.contains("Back to state "));

    // Verify concrete transitions along the lasso cycle close cleanly.
    let loop_entry = &lasso_wf.prefix.last().unwrap().0;
    let mut cur = loop_entry.clone();
    for (expected_s, act) in &lasso_wf.cycle {
        assert_eq!(&cur, expected_s);
        cur = StarveModel
            .next_state(&cur, act.clone())
            .expect("cycle edge must be valid");
    }
    assert_eq!(&cur, loop_entry, "cycle must return to loop_entry");

    // SF(Finish): since Finish is infinitely often enabled along 0 <-> 1, SF(Finish) forces phase 2!
    let sf_finish = Fairness::new()
        .sf(|_, a| matches!(a, StarveAction::Finish))
        .wf(|_, a| matches!(a, StarveAction::Toggle));
    let res_sf = check_leads_to(
        &StarveModel,
        "EventuallyDone",
        |s| s.phase == 0,
        |s| s.phase == 2,
        &sf_finish,
    )
    .expect("non-empty graph");
    assert!(res_sf.premise_reached);
    assert!(!res_sf.violated, "SF(Finish) must satisfy EventuallyDone");

    // Unreached premise is flagged in check_with_liveness_nosym.
    let unreached = check_with_liveness_nosym(
        StarveModel,
        &sf_finish,
        &[LivenessProperty::new(
            "Vacuous",
            |s: &StarveState| s.phase == 99,
            |s: &StarveState| s.phase == 2,
        )],
        &CheckOptions::default(),
    );
    assert!(unreached.passed);
    assert_eq!(unreached.unreached_premises, vec!["Vacuous"]);
}

// ---------------------------------------------------------------------------
// 3. Category A and Category B NDJSON Trace Validation
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct CounterState {
    val: i64,
    ready: bool,
}

struct CatAAdapter;

impl TraceAdapter for CatAAdapter {
    type State = CounterState;

    fn init_states(&self, _events: &[TraceEvent]) -> Vec<Self::State> {
        vec![CounterState {
            val: 0,
            ready: false,
        }]
    }

    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)> {
        match event.event_name() {
            Some("Inc") if state.ready => {
                let delta = event.i64_field("delta").unwrap_or(1);
                vec![(
                    "Inc".to_string(),
                    CounterState {
                        val: state.val + delta,
                        ready: true,
                    },
                )]
            }
            _ => Vec::new(),
        }
    }

    fn silent_steps(
        &self,
        state: &Self::State,
        _next_event: Option<&TraceEvent>,
    ) -> Vec<(String, Self::State)> {
        if !state.ready {
            vec![(
                "SilentInit".to_string(),
                CounterState {
                    val: state.val,
                    ready: true,
                },
            )]
        } else {
            Vec::new()
        }
    }

    fn validate_post_state(&self, state: &Self::State, event: &TraceEvent) -> Result<(), String> {
        if let Some(expected) = event.state_obj().get("val").and_then(|v| v.as_i64()) {
            if state.val != expected {
                return Err(format!("val: expected {expected}, got {}", state.val));
            }
        }
        Ok(())
    }

    fn invariants(&self) -> Vec<(&'static str, Box<dyn Fn(&Self::State) -> bool>)> {
        vec![("NonNegative", Box::new(|s: &CounterState| s.val <= 10))]
    }
}

#[test]
fn category_a_trace_validation_handles_silent_steps_mismatches_and_invariants() {
    let good_ndjson = r#"
{"tag":"config","note":"metadata ignored"}
{"event":"Inc","delta":2,"state":{"val":2}}
{"event":"Inc","delta":3,"state":{"val":5}}
"#;
    let events = parse_ndjson(good_ndjson).unwrap();
    let report = validate_trace(&CatAAdapter, &events, &TraceOptions::default());
    assert!(report.passed);
    assert_eq!(report.events_matched, 2);
    assert_eq!(report.action_coverage.get("Inc"), Some(&2));
    assert_eq!(report.silent_coverage.get("SilentInit"), Some(&1));

    // Post-state mismatch diagnostic.
    let bad_ndjson = r#"
{"event":"Inc","delta":2,"state":{"val":2}}
{"event":"Inc","delta":3,"state":{"val":99}}
"#;
    let bad_events = parse_ndjson(bad_ndjson).unwrap();
    let bad_report = validate_trace(&CatAAdapter, &bad_events, &TraceOptions::default());
    assert!(!bad_report.passed);
    let fail = bad_report.failure.unwrap();
    assert_eq!(fail.matched_events, 1);
    assert!(
        fail.diagnostics
            .iter()
            .any(|d| d.contains("val: expected 99, got 5")),
        "diagnostics: {:?}",
        fail.diagnostics
    );

    // Invariant check on trace.
    let inv_ndjson = r#"{"event":"Inc","delta":15,"state":{"val":15}}"#;
    let inv_events = parse_ndjson(inv_ndjson).unwrap();
    let inv_report = validate_trace(
        &CatAAdapter,
        &inv_events,
        &TraceOptions {
            check_invariants: true,
            ..Default::default()
        },
    );
    assert!(!inv_report.passed);
    assert_eq!(
        inv_report.failure.unwrap().invariant_violation.as_deref(),
        Some("NonNegative")
    );
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct RegState {
    reg: i64,
    seen: BTreeMap<String, i64>,
}

struct CatBAdapter;

impl TraceAdapter for CatBAdapter {
    type State = RegState;

    fn mode(&self) -> TraceMode {
        TraceMode::CategoryB
    }

    fn init_states(&self, _events: &[TraceEvent]) -> Vec<Self::State> {
        vec![RegState {
            reg: 0,
            seen: BTreeMap::new(),
        }]
    }

    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)> {
        let pid = event.pid().unwrap_or_default();
        match event.event_name() {
            Some("Write") => {
                let v = event.i64_field("val").unwrap_or(0);
                let mut next = state.clone();
                next.reg = v;
                vec![("Write".to_string(), next)]
            }
            Some("Read") => {
                let mut next = state.clone();
                next.seen.insert(pid, state.reg);
                vec![("Read".to_string(), next)]
            }
            _ => Vec::new(),
        }
    }

    fn validate_post_state(&self, state: &Self::State, event: &TraceEvent) -> Result<(), String> {
        if event.event_name() == Some("Read") {
            let pid = event.pid().unwrap_or_default();
            let expected = event.i64_field("ret").unwrap_or(-1);
            let actual = *state.seen.get(&pid).unwrap_or(&-1);
            if actual != expected {
                return Err(format!("Read({pid}): expected {expected}, got {actual}"));
            }
        }
        Ok(())
    }
}

#[test]
fn category_b_timebox_viable_pids_allows_overlapping_reordering_and_rejects_causal_violation() {
    // Thread t1 Read[10, 30] returning 42 overlaps with Thread t2 Write(42)[15, 25].
    // File order lists t1 first, but because [10,30] and [15,25] overlap, t2 is viable first!
    let overlapping = r#"
{"pid":"t1","event":"Read","ret":42,"start":10,"end":30}
{"pid":"t2","event":"Write","val":42,"start":15,"end":25}
"#;
    let evs = parse_ndjson(overlapping).unwrap();
    let ok = validate_trace(&CatBAdapter, &evs, &TraceOptions::default());
    assert!(ok.passed, "overlapping timeboxes should linearize Write before Read");

    // Non-overlapping: t1 Read[10, 14] finishes strictly before t2 Write(42)[15, 25] starts.
    // Therefore t1 MUST linearize before t2, so reading 42 is impossible!
    let non_overlapping = r#"
{"pid":"t1","event":"Read","ret":42,"start":10,"end":14}
{"pid":"t2","event":"Write","val":42,"start":15,"end":25}
"#;
    let bad_evs = parse_ndjson(non_overlapping).unwrap();
    let fail = validate_trace(&CatBAdapter, &bad_evs, &TraceOptions::default());
    assert!(!fail.passed, "strictly earlier Read cannot observe later Write");
    let info = fail.failure.unwrap();
    assert_eq!(info.viable_pids, vec!["t1"]);
}

// ---------------------------------------------------------------------------
// 4. Built-in SpecApp CLI smoke test
// ---------------------------------------------------------------------------

#[test]
fn spec_app_cli_dispatches_check_simulate_trace_and_list_configs() {
    let app = SpecApp::new("toy")
        .add_sym_model("MC", "intact model", || LockModel {
            buggy_double_acquire: false,
            buggy_epoch_overflow: false,
            allow_stall: false,
            max_epoch: 2,
        })
        .add_model("MC_hunt_bug", "buggy model", || LockModel {
            buggy_double_acquire: true,
            buggy_epoch_overflow: false,
            allow_stall: false,
            max_epoch: 3,
        })
        .add_trace("Trace", "cat A trace", || CatAAdapter);

    assert_eq!(app.run_args(&["list-configs".into()]), EXIT_OK);
    assert_eq!(
        app.run_args(&["check".into(), "--config".into(), "MC".into(), "--workers".into(), "1".into()]),
        EXIT_OK
    );
    assert_eq!(
        app.run_args(&["check".into(), "--config".into(), "MC_hunt_bug".into(), "--workers".into(), "1".into()]),
        EXIT_VIOLATION
    );
    assert_eq!(
        app.run_args(&[
            "simulate".into(),
            "--config".into(),
            "MC_hunt_bug".into(),
            "--num-traces".into(),
            "100".into(),
            "--max-depth".into(),
            "10".into(),
            "--seed".into(),
            "7".into(),
        ]),
        EXIT_VIOLATION
    );

    let trace_file = temp_path("cli_trace.ndjson");
    fs::write(&trace_file, "{\"event\":\"Inc\",\"delta\":4,\"state\":{\"val\":4}}\n").unwrap();
    assert_eq!(
        app.run_args(&[
            "trace".into(),
            "--config".into(),
            "Trace".into(),
            "--trace".into(),
            trace_file.to_string_lossy().into_owned(),
            "--progress".into(),
        ]),
        EXIT_OK
    );
    let _ = fs::remove_file(&trace_file);
}

// ---------------------------------------------------------------------------
// 5. Regression tests for review #1644 findings (#6734-#6741, #6749-#6753)
// ---------------------------------------------------------------------------

// #6734: Symmetric owners alternating Toggle with per-owner WF(Finish(i)).
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct SymOwnerState {
    owner: Option<u8>,
    done: bool,
}

impl Representative for SymOwnerState {
    fn representative(&self) -> Self {
        Self {
            owner: self.owner.map(|_| 0),
            done: self.done,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
enum SymOwnerAction {
    Toggle,
    Finish(u8),
}

#[derive(Clone)]
struct SymOwnerModel;

impl Model for SymOwnerModel {
    type State = SymOwnerState;
    type Action = SymOwnerAction;

    fn init_states(&self) -> Vec<Self::State> {
        vec![SymOwnerState {
            owner: Some(0),
            done: false,
        }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        if state.done {
            return;
        }
        if let Some(o) = state.owner {
            actions.push(SymOwnerAction::Toggle);
            actions.push(SymOwnerAction::Finish(o));
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        if state.done {
            return None;
        }
        match (state.owner, action) {
            (Some(o), SymOwnerAction::Toggle) => Some(SymOwnerState {
                owner: Some(1 - o),
                done: false,
            }),
            (Some(o), SymOwnerAction::Finish(i)) if o == i => Some(SymOwnerState {
                owner: None,
                done: true,
            }),
            _ => None,
        }
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![Property::always("Trivial", |_, _| true)]
    }
}

#[test]
fn liveness_keeps_concrete_states_for_fairness_and_replayable_lasso_and_rejects_depth_bound() {
    let fairness = Fairness::new()
        .wf(|_, a| matches!(a, SymOwnerAction::Toggle))
        .wf(|_, a| matches!(a, SymOwnerAction::Finish(0)))
        .wf(|_, a| matches!(a, SymOwnerAction::Finish(1)));
    let props = vec![LivenessProperty::new(
        "EventuallyDone",
        |s: &SymOwnerState| !s.done,
        |s: &SymOwnerState| s.done,
    )];

    // #6734: even with symmetry=true on safety, exact liveness uses the concrete graph
    // so alternating 0 <-> 1 is detected as a valid WF violation with replayable cycle.
    let res = check_with_liveness(SymOwnerModel, &fairness, &props, true, &CheckOptions::default());
    assert!(!res.passed);
    assert_eq!(res.exit_code, EXIT_VIOLATION);
    assert_eq!(res.liveness_violations.len(), 1);
    let lasso = &res.liveness_violations[0];
    assert!(!lasso.stuttering);
    let entry = &lasso.prefix.last().unwrap().0;
    let mut cur = entry.clone();
    for (expected, act) in &lasso.cycle {
        assert_eq!(&cur, expected);
        cur = SymOwnerModel
            .next_state(&cur, act.clone())
            .expect("concrete cycle edge must replay");
    }
    assert_eq!(&cur, entry);

    // #6735: bounded depth must be rejected with EXIT_ERROR for exact liveness.
    let bounded = check_with_liveness(
        SymOwnerModel,
        &fairness,
        &props,
        false,
        &CheckOptions {
            max_depth: Some(1),
            ..Default::default()
        },
    );
    assert!(!bounded.passed);
    assert_eq!(bounded.exit_code, EXIT_ERROR);
    assert!(bounded.error.as_deref().unwrap_or("").contains("depth"));
}

// #6736, #6737, #6750, #6752: Bounded safety, deadlock-only with empty properties,
// simulation deadlock at depth boundary, and zero in-bound initial states.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct ChainState(u8);

impl Representative for ChainState {
    fn representative(&self) -> Self {
        self.clone()
    }
}

#[derive(Clone)]
struct ChainModel {
    init: u8,
    max: u8,
    bound: u8,
    with_props: bool,
    fail_at: Option<u8>,
}

impl Model for ChainModel {
    type State = ChainState;
    type Action = ();

    fn init_states(&self) -> Vec<Self::State> {
        vec![ChainState(self.init)]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        if state.0 < self.max {
            actions.push(());
        }
    }

    fn next_state(&self, state: &Self::State, _: Self::Action) -> Option<Self::State> {
        if state.0 < self.max {
            Some(ChainState(state.0 + 1))
        } else {
            None
        }
    }

    fn within_boundary(&self, state: &Self::State) -> bool {
        state.0 <= self.bound
    }

    fn properties(&self) -> Vec<Property<Self>> {
        if !self.with_props {
            return Vec::new();
        }
        vec![Property::always("NotFail", |m: &Self, s: &ChainState| {
            m.fail_at != Some(s.0)
        })]
    }
}

#[test]
fn bounded_safety_deadlock_only_sim_boundary_and_empty_init_behave_soundly() {
    // #6736: invariant false at init (depth 0) is caught with max_depth=1.
    let fail_init = check_bfs(
        ChainModel {
            init: 0,
            max: 2,
            bound: 2,
            with_props: true,
            fail_at: Some(0),
        },
        &CheckOptions {
            max_depth: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(fail_init.exit_code, EXIT_VIOLATION);

    // #6736: invariant false after 1 transition (depth 1) is caught with max_depth=1.
    let fail_d1 = check_bfs(
        ChainModel {
            init: 0,
            max: 2,
            bound: 2,
            with_props: true,
            fail_at: Some(1),
        },
        &CheckOptions {
            max_depth: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(fail_d1.exit_code, EXIT_VIOLATION);

    // #6737: empty properties() with -D still explores 0 -> 1 and catches deadlock at 1.
    let dl_only = check_bfs(
        ChainModel {
            init: 0,
            max: 1,
            bound: 1,
            with_props: false,
            fail_at: None,
        },
        &CheckOptions {
            deadlock_check: true,
            ..Default::default()
        },
    );
    assert_eq!(dl_only.exit_code, EXIT_VIOLATION);
    assert!(dl_only.violations[0].is_deadlock);

    // #6750: simulation -p 1 -D catches deadlock at depth boundary 1.
    let sim_dl = simulate(
        ChainModel {
            init: 0,
            max: 1,
            bound: 1,
            with_props: false,
            fail_at: None,
        },
        &SimulateOptions {
            workers: 1,
            num_traces: 5,
            max_depth: 1,
            deadlock_check: true,
            seed: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(sim_dl.exit_code, EXIT_VIOLATION);
    assert!(sim_dl.violations[0].is_deadlock);

    // #6752: zero in-bound initial states returns EXIT_ERROR (not EXIT_OK).
    let empty_init_bfs = check_bfs(
        ChainModel {
            init: 5,
            max: 5,
            bound: 2,
            with_props: true,
            fail_at: None,
        },
        &CheckOptions::default(),
    );
    assert_eq!(empty_init_bfs.exit_code, EXIT_ERROR);

    let empty_init_sim = simulate(
        ChainModel {
            init: 5,
            max: 5,
            bound: 2,
            with_props: true,
            fail_at: None,
        },
        &SimulateOptions::default(),
    );
    assert_eq!(empty_init_sim.exit_code, EXIT_ERROR);
}

// #6738: Budget-aware memoization for silent steps.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
enum SilentNode {
    S,
    A,
    B,
    C,
    X,
    Y,
    Done,
}

struct SilentBudgetAdapter;

impl TraceAdapter for SilentBudgetAdapter {
    type State = SilentNode;

    fn init_states(&self, _events: &[TraceEvent]) -> Vec<Self::State> {
        vec![SilentNode::S]
    }

    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)> {
        if matches!(state, SilentNode::Y) && event.event_name() == Some("Go") {
            vec![("Go".into(), SilentNode::Done)]
        } else {
            Vec::new()
        }
    }

    fn silent_steps(
        &self,
        state: &Self::State,
        _next_event: Option<&TraceEvent>,
    ) -> Vec<(String, Self::State)> {
        match state {
            // DFS pops in reverse, so putting C before A makes A->B->X explore first (cost 3),
            // leaving 0 budget at X; then S->C->X arrives at X with cost 2 and must reach Y!
            SilentNode::S => vec![
                ("to_A".into(), SilentNode::A),
                ("to_C".into(), SilentNode::C),
            ],
            SilentNode::A => vec![("to_B".into(), SilentNode::B)],
            SilentNode::B => vec![("to_X".into(), SilentNode::X)],
            SilentNode::C => vec![("to_X".into(), SilentNode::X)],
            SilentNode::X => vec![("to_Y".into(), SilentNode::Y)],
            _ => Vec::new(),
        }
    }
}

#[test]
fn trace_regression_silent_budget_envelope_empty_catb_validation_and_deep_inv() {
    // #6738: silent budget memoization must not prune the cheaper route to X.
    let go_ev = parse_ndjson("{\"event\":\"Go\"}\n").unwrap();
    let res = validate_trace(
        &SilentBudgetAdapter,
        &go_ev,
        &TraceOptions {
            max_silent_per_event: 3,
            ..Default::default()
        },
    );
    assert!(res.passed, "shorter silent path S->C->X->Y must succeed within budget 3");

    // #6740: Specular Category A nested envelope {"tag":"trace","event":{"name":...,"state":...}}.
    let envelope_ndjson =
        "{\"tag\":\"trace\",\"ts\":1,\"event\":{\"name\":\"Inc\",\"delta\":3,\"state\":{\"val\":3}}}\n";
    let env_evs = parse_ndjson(envelope_ndjson).unwrap();
    let env_res = validate_trace(&CatAAdapter, &env_evs, &TraceOptions::default());
    assert!(env_res.passed, "Category A envelope must match cleanly");

    // #6741: empty trace (config header only) must fail AND check invariants on initial states.
    let empty_evs = parse_ndjson("{\"tag\":\"config\",\"servers\":[\"s1\"]}\n").unwrap();
    let empty_res = validate_trace(&CatAAdapter, &empty_evs, &TraceOptions::default());
    assert!(!empty_res.passed, "empty capture must not pass validation");

    // #6751: invariant violation at cursor > 0 preserves failure.invariant_violation.
    let deep_inv = parse_ndjson(
        "{\"event\":\"Inc\",\"delta\":5,\"state\":{\"val\":5}}\n\
         {\"event\":\"Inc\",\"delta\":10,\"state\":{\"val\":15}}\n",
    )
    .unwrap();
    let deep_inv_res = validate_trace(
        &CatAAdapter,
        &deep_inv,
        &TraceOptions {
            check_invariants: true,
            ..Default::default()
        },
    );
    assert!(!deep_inv_res.passed);
    let fail = deep_inv_res.failure.unwrap();
    assert_eq!(fail.matched_events, 1);
    assert_eq!(fail.invariant_violation.as_deref(), Some("NonNegative"));

    // #6739: Category B rejects missing pid, string timestamps, inverted intervals, and
    // handles u64 timestamps above i64::MAX.
    for bad in [
        "{\"event\":\"Read\",\"ret\":0,\"start\":1,\"end\":2}\n",
        "{\"pid\":\"t1\",\"event\":\"Read\",\"ret\":0,\"start\":\"1\",\"end\":2}\n",
        "{\"pid\":\"t1\",\"event\":\"Read\",\"ret\":0,\"start\":10,\"end\":5}\n",
        "{\"pid\":\"t1\",\"event\":\"Read\",\"ret\":0,\"start\":10,\"end\":20}\n\
         {\"pid\":\"t1\",\"event\":\"Read\",\"ret\":0,\"start\":15,\"end\":25}\n",
    ] {
        let evs = parse_ndjson(bad).unwrap();
        let r = validate_trace(&CatBAdapter, &evs, &TraceOptions::default());
        assert!(!r.passed, "malformed Category B trace must fail: {bad}");
    }

    let hi1 = (i64::MAX as u64) + 10;
    let hi2 = (i64::MAX as u64) + 20;
    let hi3 = (i64::MAX as u64) + 30;
    let hi4 = (i64::MAX as u64) + 40;
    let u64_bad = format!(
        "{{\"pid\":\"t1\",\"event\":\"Read\",\"ret\":42,\"start\":{hi1},\"end\":{hi2}}}\n\
         {{\"pid\":\"t2\",\"event\":\"Write\",\"val\":42,\"start\":{hi3},\"end\":{hi4}}}\n"
    );
    let u64_evs = parse_ndjson(&u64_bad).unwrap();
    let u64_res = validate_trace(&CatBAdapter, &u64_evs, &TraceOptions::default());
    assert!(!u64_res.passed, "u64 timestamps > i64::MAX must still enforce causal order");

    // #6749: 5,000-event linear trace validates without quadratic Vec cloning.
    let mut big = String::new();
    for i in 1..=5000 {
        big.push_str(&format!("{{\"event\":\"Inc\",\"delta\":1,\"state\":{{\"val\":{i}}}}}\n"));
    }
    let big_evs = parse_ndjson(&big).unwrap();
    let big_res = validate_trace(&CatAAdapter, &big_evs, &TraceOptions::default());
    assert!(big_res.passed);
    assert_eq!(big_res.action_coverage.get("Inc"), Some(&5000));
}

// #6753: Unserializable state (tuple map key) must not silently render/dump as null.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
struct TupleKeyState {
    map: BTreeMap<(u8, u8), u8>,
}

#[test]
fn unserializable_state_reports_error_instead_of_null() {
    let mut map = BTreeMap::new();
    map.insert((1, 2), 9);
    let s = TupleKeyState { map };
    let rendered = format_violation("BadMap", false, &[(s.clone(), None::<()>)]);
    assert!(!rendered.contains("state = null"));
    assert!(rendered.contains("JSON serialization error"));
    assert!(rendered.contains("(1, 2): 9"));

    let dump = temp_path("bad_map.json");
    let _ = fs::remove_file(&dump);
    let err = dump_trace_json(&dump, "BadMap", "invariant", &[s], &[] as &[()], None);
    assert!(err.is_err(), "dump_trace_json must return Err on unserializable state");
    assert!(!dump.exists(), "must not write a corrupted JSON file of nulls");
}

// ---------------------------------------------------------------------------
// 6. Regression tests for review #1645 findings (#6756, #6757, #6763, #6764, #6766, #6767, #6768)
// ---------------------------------------------------------------------------

// #6756: Filtered init_states([0, 1]) with within_boundary(s != 0) must not mis-index init state 1 as 0.
#[derive(Clone)]
struct FilteredInitModel;

impl Model for FilteredInitModel {
    type State = ChainState;
    type Action = ();

    fn init_states(&self) -> Vec<Self::State> {
        vec![ChainState(0), ChainState(1)]
    }

    fn actions(&self, _state: &Self::State, _actions: &mut Vec<Self::Action>) {}

    fn next_state(&self, _state: &Self::State, _action: Self::Action) -> Option<Self::State> {
        None
    }

    fn within_boundary(&self, state: &Self::State) -> bool {
        state.0 != 0
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![Property::always("NotOne", |_, s: &ChainState| s.0 != 1)]
    }
}

// #6757: Native Property::eventually must be rejected with EXIT_ERROR across all check/simulate modes.
#[derive(Clone)]
struct EventuallyModel;

impl Model for EventuallyModel {
    type State = ChainState;
    type Action = ();

    fn init_states(&self) -> Vec<Self::State> {
        vec![ChainState(0)]
    }

    fn actions(&self, _state: &Self::State, _actions: &mut Vec<Self::Action>) {}

    fn next_state(&self, _state: &Self::State, _action: Self::Action) -> Option<Self::State> {
        None
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![Property::eventually("EventuallyOne", |_, s: &ChainState| {
            s.0 == 1
        })]
    }
}

// #6772: Native Property::sometimes must also be rejected with EXIT_ERROR across all modes.
#[derive(Clone)]
struct SometimesModel {
    holds_at_init: bool,
}

impl Model for SometimesModel {
    type State = ChainState;
    type Action = ();

    fn init_states(&self) -> Vec<Self::State> {
        vec![ChainState(0)]
    }

    fn actions(&self, _state: &Self::State, _actions: &mut Vec<Self::Action>) {}

    fn next_state(&self, _state: &Self::State, _action: Self::Action) -> Option<Self::State> {
        None
    }

    fn properties(&self) -> Vec<Property<Self>> {
        if self.holds_at_init {
            vec![Property::sometimes("SometimesZero", |_, s: &ChainState| {
                s.0 == 0
            })]
        } else {
            vec![Property::sometimes("SometimesOne", |_, s: &ChainState| {
                s.0 == 1
            })]
        }
    }
}

#[test]
fn filtered_init_states_and_eventually_property_and_empty_liveness_graph() {
    // #6756: BFS and sym-DFS must report the concrete violating initial state ChainState(1), never ChainState(0).
    let bfs = check_bfs(FilteredInitModel, &CheckOptions::default());
    assert_eq!(bfs.exit_code, EXIT_VIOLATION);
    assert_eq!(bfs.violations[0].path[0].0, ChainState(1));

    let sym = check_sym_dfs(FilteredInitModel, &CheckOptions::default());
    assert_eq!(sym.exit_code, EXIT_VIOLATION);
    assert_eq!(sym.violations[0].path[0].0, ChainState(1));

    // #6757: Property::eventually must be rejected with EXIT_ERROR rather than silently skipped or unsound.
    let ev_bfs = check_bfs(EventuallyModel, &CheckOptions::default());
    assert_eq!(ev_bfs.exit_code, EXIT_ERROR);
    assert!(ev_bfs.error.as_deref().unwrap_or("").contains("add_liveness"));

    let ev_sym = check_sym_dfs(EventuallyModel, &CheckOptions::default());
    assert_eq!(ev_sym.exit_code, EXIT_ERROR);

    let ev_bounded = check_bfs(
        EventuallyModel,
        &CheckOptions {
            max_depth: Some(2),
            ..Default::default()
        },
    );
    assert_eq!(ev_bounded.exit_code, EXIT_ERROR);

    let ev_sim = simulate(EventuallyModel, &SimulateOptions::default());
    assert_eq!(ev_sim.exit_code, EXIT_ERROR);

    // #6772: Property::sometimes must be rejected with EXIT_ERROR whether initially false or true.
    for holds_at_init in [false, true] {
        let sm = SometimesModel { holds_at_init };
        let s_bfs = check_bfs(sm.clone(), &CheckOptions::default());
        assert_eq!(s_bfs.exit_code, EXIT_ERROR);
        assert!(s_bfs.error.as_deref().unwrap_or("").contains("sometimes"));
        assert_eq!(check_sym_dfs(sm.clone(), &CheckOptions::default()).exit_code, EXIT_ERROR);
        assert_eq!(
            check_bfs(
                sm.clone(),
                &CheckOptions {
                    max_depth: Some(1),
                    ..Default::default()
                },
            )
            .exit_code,
            EXIT_ERROR
        );
        assert_eq!(simulate(sm, &SimulateOptions::default()).exit_code, EXIT_ERROR);
    }

    // #6768: Empty liveness graph (zero in-bound initial states) must return Err, not Ok(vacuous).
    let empty_model = ChainModel {
        init: 5,
        max: 5,
        bound: 2,
        with_props: false,
        fail_at: None,
    };
    let live_err = check_leads_to(
        &empty_model,
        "Empty",
        |s| s.0 == 0,
        |s| s.0 == 1,
        &Fairness::new(),
    );
    assert!(live_err.is_err(), "empty StateGraph must return Err");
}

#[test]
fn simulation_trace_includes_failing_state_surfaces_write_errors_and_reports_honest_stats() {
    // #6763: Simulation stop-on-error violation at step 1 must write the failing state into the trace file.
    let prefix = temp_path("sim_fail_trace");
    let expected_file = PathBuf::from(format!("{}_0_0.ndjson", prefix.display()));
    let _ = fs::remove_file(&expected_file);
    let sim = simulate(
        ChainModel {
            init: 0,
            max: 2,
            bound: 2,
            with_props: true,
            fail_at: Some(1),
        },
        &SimulateOptions {
            workers: 1,
            num_traces: 5,
            max_depth: 5,
            trace_file: Some(prefix.clone()),
            seed: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(sim.exit_code, EXIT_VIOLATION);
    assert!(!sim.exhausted);
    assert_eq!(sim.distinct_states, None);
    let contents = fs::read_to_string(&expected_file).expect("simulation trace file must exist");
    let lines: Vec<serde_json::Value> = contents
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(lines.len(), 2, "trace must contain init state 0 AND failing state 1: {lines:?}");
    assert_eq!(lines[0]["state"], serde_json::json!(0));
    assert_eq!(lines[1]["state"], serde_json::json!(1));
    let _ = fs::remove_file(&expected_file);

    // #6763: Simulation stop-on-error violation at init (step 0) must still write the failing initial state.
    let prefix_init = temp_path("sim_init_fail_trace");
    let expected_init = PathBuf::from(format!("{}_0_0.ndjson", prefix_init.display()));
    let _ = fs::remove_file(&expected_init);
    let sim_init = simulate(
        ChainModel {
            init: 0,
            max: 2,
            bound: 2,
            with_props: true,
            fail_at: Some(0),
        },
        &SimulateOptions {
            workers: 1,
            num_traces: 1,
            max_depth: 2,
            trace_file: Some(prefix_init.clone()),
            seed: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(sim_init.exit_code, EXIT_VIOLATION);
    let init_contents = fs::read_to_string(&expected_init).expect("init trace file must exist");
    assert_eq!(init_contents.lines().count(), 1);
    let _ = fs::remove_file(&expected_init);

    // #6764: Unwritable simulation trace destination must surface EXIT_ERROR.
    let bad_dir = temp_path("sim_bad_dest_dir");
    let bad_target = PathBuf::from(format!("{}_0_0.ndjson", bad_dir.display()));
    let _ = fs::create_dir_all(&bad_target); // File::create on an existing directory fails!
    let sim_err = simulate(
        ChainModel {
            init: 0,
            max: 1,
            bound: 1,
            with_props: true,
            fail_at: None,
        },
        &SimulateOptions {
            workers: 1,
            num_traces: 1,
            max_depth: 1,
            trace_file: Some(bad_dir.clone()),
            seed: Some(1),
            ..Default::default()
        },
    );
    assert_eq!(sim_err.exit_code, EXIT_ERROR);
    assert!(sim_err.error.is_some());
    let _ = fs::remove_dir_all(&bad_target);

    // #6767: Bounded check hitting depth cutoff is NOT exhaustive; simulation has distinct_states=None;
    // exhaustive native BFS and explore_bfs agree on 0-based max_depth.
    let bounded = check_bfs(
        ChainModel {
            init: 0,
            max: 4,
            bound: 4,
            with_props: true,
            fail_at: None,
        },
        &CheckOptions {
            workers: 1,
            max_depth: Some(2),
            ..Default::default()
        },
    );
    assert!(bounded.passed);
    assert!(!bounded.exhausted);
    assert_eq!(bounded.search_mode, SearchMode::BoundedBfs(2));
    assert_eq!(bounded.max_depth, 2);
    let bounded_out = format_outcome("MC", "bfs", &bounded);
    assert!(bounded_out.contains("state space not exhausted"), "{bounded_out}");
    assert!(!bounded_out.contains("complete state graph search"), "{bounded_out}");

    let native_ex = check_bfs(
        ChainModel {
            init: 0,
            max: 3,
            bound: 3,
            with_props: true,
            fail_at: None,
        },
        &CheckOptions {
            workers: 1,
            ..Default::default()
        },
    );
    assert!(native_ex.passed && native_ex.exhausted);
    assert_eq!(native_ex.max_depth, 3, "0->1->2->3 has 0-based transition depth 3");
    let native_out = format_outcome("MC", "bfs", &native_ex);
    assert!(native_out.contains("The depth of the complete state graph search is 3."), "{native_out}");

    let sim_pass = simulate(
        ChainModel {
            init: 0,
            max: 2,
            bound: 2,
            with_props: true,
            fail_at: None,
        },
        &SimulateOptions {
            workers: 1,
            num_traces: 3,
            max_depth: 5,
            seed: Some(1),
            ..Default::default()
        },
    );
    assert!(sim_pass.passed && !sim_pass.exhausted);
    assert_eq!(sim_pass.distinct_states, None);
    let sim_out = format_outcome("MC", "simulate", &sim_pass);
    assert!(sim_out.contains("distinct states not tracked in simulation"), "{sim_out}");
    assert!(!sim_out.contains("complete state graph search"), "{sim_out}");
}

// #6766: TraceAdapter::init_states_with_config receives preserved "tag":"config" header records.
struct ConfigInitAdapter;

impl TraceAdapter for ConfigInitAdapter {
    type State = i64;

    fn init_states(&self, _events: &[TraceEvent]) -> Vec<Self::State> {
        vec![0]
    }

    fn init_states_with_config(
        &self,
        _events: &[TraceEvent],
        configs: &[TraceEvent],
    ) -> Vec<Self::State> {
        let start = configs
            .first()
            .and_then(|c| c.i64_field("initial"))
            .unwrap_or(0);
        vec![start]
    }

    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)> {
        if event.event_name() == Some("Add") {
            let delta = event.i64_field("delta").unwrap_or(1);
            vec![("Add".into(), *state + delta)]
        } else {
            Vec::new()
        }
    }

    fn validate_post_state(&self, state: &Self::State, event: &TraceEvent) -> Result<(), String> {
        if let Some(expected) = event.state_obj().get("val").and_then(|v| v.as_i64()) {
            if *state != expected {
                return Err(format!("expected {expected}, got {state}"));
            }
        }
        Ok(())
    }
}

#[test]
fn trace_config_headers_are_preserved_for_init_states_with_config() {
    let ndjson = r#"
{"tag":"config","initial":10}
{"event":"Add","delta":5,"state":{"val":15}}
"#;
    let parsed = parse_ndjson_with_meta(ndjson).unwrap();
    assert_eq!(parsed.configs.len(), 1);
    assert_eq!(parsed.events.len(), 1);

    let report = validate_trace_parsed(&ConfigInitAdapter, &parsed, &TraceOptions::default());
    assert!(report.passed, "config initial=10 + delta=5 must match val=15: {:?}", report.failure);

    // Config-only capture must still fail as empty.
    let cfg_only = parse_ndjson_with_meta("{\"tag\":\"config\",\"initial\":10}\n").unwrap();
    let empty_report = validate_trace_parsed(&ConfigInitAdapter, &cfg_only, &TraceOptions::default());
    assert!(!empty_report.passed, "config-only capture must fail validation");
}
