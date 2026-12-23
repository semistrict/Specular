//! Exhaustive BFS, symmetry-reduced DFS/BFS, deadlock checking, continue-on-error,
//! exact liveness checking, and multi-threaded random simulation over Stateright models.

use std::collections::{BTreeMap, HashSet, VecDeque};
use std::fmt::Debug;
use std::fs::{self, File};
use std::hash::Hash;
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use stateright::{Checker, Expectation, HasDiscoveries, Model, Representative};

use crate::format::{dump_trace_json, format_lasso, format_violation};
use crate::liveness::{Fairness, LassoCounterexample, LivenessProperty, StateGraph};

pub const EXIT_OK: i32 = 0;
pub const EXIT_ERROR: i32 = 1;
pub const EXIT_VIOLATION: i32 = 12;

pub const DEADLOCK_PROP: &str = "DeadlockFreedom";

pub fn default_threads() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1)
}

#[derive(Clone, Debug)]
pub struct CheckOptions {
    pub workers: usize,
    pub max_depth: Option<usize>,
    pub deadlock_check: bool,
    pub continue_on_error: bool,
    pub dump_trace_json: Option<PathBuf>,
}

impl Default for CheckOptions {
    fn default() -> Self {
        Self {
            workers: default_threads(),
            max_depth: None,
            deadlock_check: false,
            continue_on_error: false,
            dump_trace_json: None,
        }
    }
}

#[derive(Clone, Debug)]
pub struct SimulateOptions {
    pub workers: usize,
    pub num_traces: usize,
    pub max_depth: usize,
    pub deadlock_check: bool,
    pub continue_on_error: bool,
    pub trace_file: Option<PathBuf>,
    pub dump_trace_json: Option<PathBuf>,
    pub seed: Option<u64>,
}

impl Default for SimulateOptions {
    fn default() -> Self {
        Self {
            workers: default_threads(),
            num_traces: 1000,
            max_depth: 200,
            deadlock_check: false,
            continue_on_error: false,
            trace_file: None,
            dump_trace_json: None,
            seed: None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SearchMode {
    ExhaustiveBfs,
    ExhaustiveSymDfs,
    BoundedBfs(usize),
    BoundedSymBfs(usize),
    Simulation { num_traces: usize, max_depth: usize },
}

#[derive(Clone, Debug)]
pub struct Violation<S, A> {
    pub property: String,
    pub is_deadlock: bool,
    pub path: Vec<(S, Option<A>)>,
}

#[derive(Debug)]
pub struct CheckOutcome<S, A> {
    pub passed: bool,
    pub exit_code: i32,
    pub error: Option<String>,
    pub search_mode: SearchMode,
    /// True only when the entire reachable state space was explored without hitting a depth cutoff,
    /// sampling limit, or early termination.
    pub exhausted: bool,
    pub states_generated: usize,
    /// `None` in simulation mode, where distinct states are not deduplicated.
    pub distinct_states: Option<usize>,
    /// Maximum 0-based transition depth reached (initial state = depth 0).
    pub max_depth: usize,
    pub elapsed_secs: f64,
    pub violations: Vec<Violation<S, A>>,
    pub liveness_violations: Vec<LassoCounterexample<S, A>>,
    pub unreached_premises: Vec<String>,
}

impl<S, A> CheckOutcome<S, A> {
    fn error_outcome(search_mode: SearchMode, msg: impl Into<String>, elapsed_secs: f64) -> Self {
        Self {
            passed: false,
            exit_code: EXIT_ERROR,
            error: Some(msg.into()),
            search_mode,
            exhausted: false,
            states_generated: 0,
            distinct_states: None,
            max_depth: 0,
            elapsed_secs,
            violations: Vec::new(),
            liveness_violations: Vec::new(),
            unreached_premises: Vec::new(),
        }
    }
}

fn finish_mode(continue_on_error: bool) -> HasDiscoveries {
    if continue_on_error {
        HasDiscoveries::AllFailures
    } else {
        HasDiscoveries::AnyFailures
    }
}

fn validate_model_for_check<M: Model>(model: &M) -> Result<bool, String> {
    for prop in model.properties() {
        match prop.expectation {
            Expectation::Always => {}
            Expectation::Eventually => {
                return Err(format!(
                    "Stateright's native Property::eventually ('{}') is unsupported (unsound on cycles and skipped under bounds/simulation); register exact finite-state liveness via SpecApp::add_liveness / LivenessProperty instead.",
                    prop.name
                ));
            }
            Expectation::Sometimes => {
                return Err(format!(
                    "Stateright's native Property::sometimes ('{}') is unsupported (reachability witnesses are not tracked and can short-circuit exhaustive search); express safety as Property::always or liveness via SpecApp::add_liveness / LivenessProperty instead.",
                    prop.name
                ));
            }
        }
    }
    let inits = model.init_states();
    let valid_count = inits.iter().filter(|s| model.within_boundary(s)).count();
    if valid_count == 0 {
        return Err("Model has zero initial states within boundary.".to_string());
    }
    // Stateright 0.31 numbers only in-boundary initial states during exploration, but
    // Path::from_action_indices indexes into the unfiltered init_states() slice.
    // Signal whether all initial states are in-boundary so callers fall back to `explore_bfs`
    // whenever any initial state is filtered out.
    Ok(valid_count == inits.len())
}

fn maybe_dump_violation<S, A>(
    dump_path: &Option<PathBuf>,
    violation: &Violation<S, A>,
) -> Option<String>
where
    S: Clone + Debug + Serialize,
    A: Clone + Debug,
{
    let Some(path) = dump_path else {
        return None;
    };
    let states: Vec<S> = violation.path.iter().map(|(s, _)| s.clone()).collect();
    let actions: Vec<A> = violation
        .path
        .iter()
        .filter_map(|(_, a)| a.clone())
        .collect();
    let kind = if violation.is_deadlock {
        "deadlock"
    } else {
        "invariant"
    };
    dump_trace_json(path, &violation.property, kind, &states, &actions, None).err()
}

/// Exact inclusive-depth BFS explorer supporting:
/// - inclusive depth bound `0..=max_depth` (depth 0 = initial states, never skipping init or depth 1)
/// - symmetry canonicalization via `Representative` (BFS guarantees shortest-path-first deduplication)
/// - independent deadlock checking even when `model.properties()` is empty or under `-C`
/// - exact concrete state storage (safe even when `within_boundary` excludes some initial states)
fn explore_bfs<M>(
    model: &M,
    symmetry_fn: Option<fn(&M::State) -> M::State>,
    opts: &CheckOptions,
) -> CheckOutcome<M::State, M::Action>
where
    M: Model,
    M::State: Clone + Debug + Eq + Hash + Serialize,
    M::Action: Clone + Debug + PartialEq,
{
    let t0 = Instant::now();
    let search_mode = match (symmetry_fn.is_some(), opts.max_depth) {
        (false, None) => SearchMode::ExhaustiveBfs,
        (true, None) => SearchMode::ExhaustiveSymDfs,
        (false, Some(d)) => SearchMode::BoundedBfs(d),
        (true, Some(d)) => SearchMode::BoundedSymBfs(d),
    };
    if let Err(err) = validate_model_for_check(model) {
        return CheckOutcome::error_outcome(search_mode, err, t0.elapsed().as_secs_f64());
    }

    let inits: Vec<M::State> = model
        .init_states()
        .into_iter()
        .filter(|s| model.within_boundary(s))
        .collect();

    let props = model.properties();
    let always_props: Vec<_> = props
        .iter()
        .filter(|p| matches!(p.expectation, Expectation::Always))
        .collect();
    let total_failure_targets = always_props.len() + usize::from(opts.deadlock_check);

    let mut states: Vec<M::State> = Vec::new();
    let mut parents: Vec<Option<(usize, M::Action)>> = Vec::new();
    let mut depths: Vec<usize> = Vec::new();
    let mut seen: HashSet<M::State> = HashSet::new();
    let mut queue: VecDeque<usize> = VecDeque::new();
    let mut states_generated = 0usize;
    let mut max_depth_seen = 0usize;

    for init in inits {
        states_generated += 1;
        let key = match symmetry_fn {
            Some(f) => f(&init),
            None => init.clone(),
        };
        if seen.insert(key) {
            let id = states.len();
            states.push(init);
            parents.push(None);
            depths.push(0);
            queue.push_back(id);
        }
    }

    let mut found_violations: BTreeMap<String, Violation<M::State, M::Action>> = BTreeMap::new();
    let mut actions = Vec::new();
    let mut stopped_early = false;
    let mut hit_depth_cutoff = false;

    let reconstruct_path =
        |target_id: usize, states: &[M::State], parents: &[Option<(usize, M::Action)>]| {
            let mut rev: Vec<(usize, Option<M::Action>)> = Vec::new();
            rev.push((target_id, None));
            let mut cur = target_id;
            while let Some((p, act)) = &parents[cur] {
                rev.push((*p, Some(act.clone())));
                cur = *p;
            }
            rev.reverse();
            rev.into_iter()
                .map(|(id, act)| (states[id].clone(), act))
                .collect::<Vec<_>>()
        };

    while let Some(u) = queue.pop_front() {
        let depth = depths[u];
        max_depth_seen = max_depth_seen.max(depth);
        let state = states[u].clone();

        for prop in &always_props {
            if !found_violations.contains_key(prop.name) && !(prop.condition)(model, &state) {
                found_violations.insert(
                    prop.name.to_string(),
                    Violation {
                        property: prop.name.to_string(),
                        is_deadlock: false,
                        path: reconstruct_path(u, &states, &parents),
                    },
                );
                if !opts.continue_on_error
                    || (total_failure_targets > 0
                        && found_violations.len() >= total_failure_targets)
                {
                    stopped_early = true;
                    break;
                }
            }
        }
        if stopped_early {
            break;
        }

        let at_limit = opts.max_depth.is_some_and(|limit| depth >= limit);

        actions.clear();
        model.actions(&state, &mut actions);
        let mut has_valid_successor = false;

        for act in actions.drain(..) {
            let Some(next) = model.next_state(&state, act.clone()) else {
                continue;
            };
            if !model.within_boundary(&next) {
                continue;
            }
            has_valid_successor = true;
            if at_limit {
                hit_depth_cutoff = true;
                break;
            }
            states_generated += 1;
            let key = match symmetry_fn {
                Some(f) => f(&next),
                None => next.clone(),
            };
            if seen.insert(key) {
                let id = states.len();
                states.push(next);
                parents.push(Some((u, act)));
                depths.push(depth + 1);
                queue.push_back(id);
            }
        }

        if opts.deadlock_check
            && !has_valid_successor
            && !found_violations.contains_key(DEADLOCK_PROP)
        {
            found_violations.insert(
                DEADLOCK_PROP.to_string(),
                Violation {
                    property: DEADLOCK_PROP.to_string(),
                    is_deadlock: true,
                    path: reconstruct_path(u, &states, &parents),
                },
            );
            if !opts.continue_on_error
                || (total_failure_targets > 0 && found_violations.len() >= total_failure_targets)
            {
                stopped_early = true;
                break;
            }
        }
    }

    let violations: Vec<Violation<M::State, M::Action>> = found_violations.into_values().collect();
    let mut dump_err = None;
    if let Some(first) = violations.first() {
        dump_err = maybe_dump_violation(&opts.dump_trace_json, first);
    }

    let passed = violations.is_empty() && dump_err.is_none();
    let exit_code = if !violations.is_empty() {
        EXIT_VIOLATION
    } else if dump_err.is_some() {
        EXIT_ERROR
    } else {
        EXIT_OK
    };

    CheckOutcome {
        passed,
        exit_code,
        error: dump_err,
        search_mode,
        exhausted: !stopped_early && !hit_depth_cutoff,
        states_generated,
        distinct_states: Some(states.len()),
        max_depth: max_depth_seen,
        elapsed_secs: t0.elapsed().as_secs_f64(),
        violations,
        liveness_violations: Vec::new(),
        unreached_premises: Vec::new(),
    }
}

fn collect_checker_outcome<M, C>(
    checker: &C,
    search_mode: SearchMode,
    elapsed_secs: f64,
    opts: &CheckOptions,
) -> CheckOutcome<M::State, M::Action>
where
    M: Model,
    M::State: Clone + Debug + PartialEq + Serialize,
    M::Action: Clone + Debug + PartialEq,
    C: Checker<M>,
{
    let states_generated = checker.state_count();
    let distinct_states = checker.unique_state_count();
    // Stateright 0.31 counts initial state as depth 1; normalize to 0-based transition depth.
    let max_depth = checker.max_depth().saturating_sub(1);
    let mut discoveries = checker.discoveries();
    let mut violations = Vec::new();

    for prop in checker.model().properties() {
        if matches!(prop.expectation, Expectation::Always) {
            if let Some(path) = discoveries.remove(prop.name) {
                violations.push(Violation {
                    property: prop.name.to_string(),
                    is_deadlock: prop.name == DEADLOCK_PROP,
                    path: path.into_vec(),
                });
            }
        }
    }

    let mut dump_err = None;
    if let Some(first) = violations.first() {
        dump_err = maybe_dump_violation(&opts.dump_trace_json, first);
    }

    let passed = violations.is_empty() && dump_err.is_none();
    let exit_code = if !violations.is_empty() {
        EXIT_VIOLATION
    } else if dump_err.is_some() {
        EXIT_ERROR
    } else {
        EXIT_OK
    };
    CheckOutcome {
        passed,
        exit_code,
        error: dump_err,
        search_mode,
        // Native Stateright stops early when any/all failures are discovered.
        exhausted: violations.is_empty(),
        states_generated,
        distinct_states: Some(distinct_states),
        max_depth,
        elapsed_secs,
        violations,
        liveness_violations: Vec::new(),
        unreached_premises: Vec::new(),
    }
}

/// Exhaustively check a model using BFS.
pub fn check_bfs<M>(model: M, opts: &CheckOptions) -> CheckOutcome<M::State, M::Action>
where
    M: Model + Send + Sync + 'static,
    M::State: Clone + Debug + Eq + Hash + Serialize + Send + Sync + 'static,
    M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
{
    let t0 = Instant::now();
    let search_mode = match opts.max_depth {
        Some(d) => SearchMode::BoundedBfs(d),
        None => SearchMode::ExhaustiveBfs,
    };
    let all_inits_in_bound = match validate_model_for_check(&model) {
        Ok(ok) => ok,
        Err(err) => return CheckOutcome::error_outcome(search_mode, err, t0.elapsed().as_secs_f64()),
    };
    if opts.max_depth.is_some()
        || opts.deadlock_check
        || model.properties().is_empty()
        || !all_inits_in_bound
    {
        return explore_bfs(&model, None, opts);
    }
    let checker = model
        .checker()
        .threads(opts.workers.max(1))
        .finish_when(finish_mode(opts.continue_on_error))
        .spawn_bfs()
        .join();
    collect_checker_outcome(&checker, search_mode, t0.elapsed().as_secs_f64(), opts)
}

/// Exhaustively check a model with `Representative` symmetry reduction.
pub fn check_sym_dfs<M>(model: M, opts: &CheckOptions) -> CheckOutcome<M::State, M::Action>
where
    M: Model + Send + Sync + 'static,
    M::State: Clone + Debug + Eq + Hash + Representative + Serialize + Send + Sync + 'static,
    M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
{
    let t0 = Instant::now();
    let search_mode = match opts.max_depth {
        Some(d) => SearchMode::BoundedSymBfs(d),
        None => SearchMode::ExhaustiveSymDfs,
    };
    let all_inits_in_bound = match validate_model_for_check(&model) {
        Ok(ok) => ok,
        Err(err) => return CheckOutcome::error_outcome(search_mode, err, t0.elapsed().as_secs_f64()),
    };
    if opts.max_depth.is_some()
        || opts.deadlock_check
        || model.properties().is_empty()
        || !all_inits_in_bound
    {
        return explore_bfs(&model, Some(Representative::representative), opts);
    }
    let checker = model
        .checker()
        .symmetry()
        .threads(opts.workers.max(1))
        .finish_when(finish_mode(opts.continue_on_error))
        .spawn_dfs()
        .join();
    collect_checker_outcome(&checker, search_mode, t0.elapsed().as_secs_f64(), opts)
}

fn run_concrete_liveness<M>(
    model: &M,
    fairness: &Fairness<M::State, M::Action>,
    liveness_props: &[LivenessProperty<M::State>],
    opts: &CheckOptions,
    outcome: &mut CheckOutcome<M::State, M::Action>,
) where
    M: Model,
    M::State: Clone + Debug + Eq + Hash + Serialize,
    M::Action: Clone + Debug + PartialEq,
{
    if liveness_props.is_empty() {
        return;
    }
    let t0 = Instant::now();
    let graph = StateGraph::build(model, fairness);
    if graph.init_count() == 0 {
        outcome.passed = false;
        outcome.exhausted = false;
        outcome.exit_code = EXIT_ERROR;
        outcome.error = Some("Model has zero initial states within boundary.".to_string());
        return;
    }
    let prev_distinct = outcome.distinct_states.unwrap_or(0);
    outcome.distinct_states = Some(prev_distinct.max(graph.distinct_states()));
    outcome.max_depth = outcome.max_depth.max(graph.max_depth());

    for prop in liveness_props {
        let res = match graph.check_leads_to(&prop.name, |s| (prop.p)(s), |s| (prop.q)(s)) {
            Ok(r) => r,
            Err(err) => {
                outcome.passed = false;
                outcome.exhausted = false;
                outcome.exit_code = EXIT_ERROR;
                outcome.error = Some(err);
                break;
            }
        };
        if !res.premise_reached {
            outcome.unreached_premises.push(prop.name.clone());
        }
        if let Some(lasso) = res.counterexample {
            if let Some(dump_path) = &opts.dump_trace_json {
                if outcome.liveness_violations.is_empty() && outcome.violations.is_empty() {
                    let mut states: Vec<M::State> =
                        lasso.prefix.iter().map(|(s, _)| s.clone()).collect();
                    let mut actions: Vec<M::Action> = lasso
                        .prefix
                        .iter()
                        .filter_map(|(_, a)| a.clone())
                        .collect();
                    let loop_start = Some(lasso.prefix.len());
                    if !lasso.stuttering && !lasso.cycle.is_empty() {
                        actions.push(lasso.cycle[0].1.clone());
                        for (s, a) in lasso.cycle.iter().skip(1) {
                            states.push(s.clone());
                            actions.push(a.clone());
                        }
                    }
                    if let Err(err) = dump_trace_json(
                        dump_path,
                        &lasso.property,
                        "liveness",
                        &states,
                        &actions,
                        loop_start,
                    ) {
                        outcome.error = Some(err);
                    }
                }
            }
            outcome.liveness_violations.push(lasso);
            outcome.passed = false;
            outcome.exit_code = EXIT_VIOLATION;
            if !opts.continue_on_error {
                break;
            }
        }
    }
    outcome.elapsed_secs += t0.elapsed().as_secs_f64();
}

/// Check safety invariants (optionally with symmetry reduction) and exact concrete
/// finite-state `P ~> Q` liveness properties under `WF`/`SF`.
pub fn check_with_liveness<M>(
    model: M,
    fairness: &Fairness<M::State, M::Action>,
    liveness_props: &[LivenessProperty<M::State>],
    symmetry: bool,
    opts: &CheckOptions,
) -> CheckOutcome<M::State, M::Action>
where
    M: Model + Clone + Send + Sync + 'static,
    M::State: Clone + Debug + Eq + Hash + Representative + Serialize + Send + Sync + 'static,
    M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
{
    let mode = if symmetry {
        SearchMode::ExhaustiveSymDfs
    } else {
        SearchMode::ExhaustiveBfs
    };
    if opts.max_depth.is_some() && !liveness_props.is_empty() {
        return CheckOutcome::error_outcome(
            mode,
            "Exact liveness checking cannot use a depth bound (-d/--max-depth); omit -d for complete graph exploration.",
            0.0,
        );
    }
    let mut outcome = if symmetry {
        check_sym_dfs(model.clone(), opts)
    } else {
        check_bfs(model.clone(), opts)
    };
    if outcome.error.is_some() || (!outcome.passed && !opts.continue_on_error) {
        return outcome;
    }
    run_concrete_liveness(&model, fairness, liveness_props, opts, &mut outcome);
    outcome
}

/// Non-symmetry variant of `check_with_liveness` for models whose state does not implement `Representative`.
pub fn check_with_liveness_nosym<M>(
    model: M,
    fairness: &Fairness<M::State, M::Action>,
    liveness_props: &[LivenessProperty<M::State>],
    opts: &CheckOptions,
) -> CheckOutcome<M::State, M::Action>
where
    M: Model + Clone + Send + Sync + 'static,
    M::State: Clone + Debug + Eq + Hash + Serialize + Send + Sync + 'static,
    M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
{
    if opts.max_depth.is_some() && !liveness_props.is_empty() {
        return CheckOutcome::error_outcome(
            SearchMode::ExhaustiveBfs,
            "Exact liveness checking cannot use a depth bound (-d/--max-depth); omit -d for complete graph exploration.",
            0.0,
        );
    }
    let mut outcome = check_bfs(model.clone(), opts);
    if outcome.error.is_some() || (!outcome.passed && !opts.continue_on_error) {
        return outcome;
    }
    run_concrete_liveness(&model, fairness, liveness_props, opts, &mut outcome);
    outcome
}

/// Fast deterministic SplitMix64 PRNG (no external `rand` crate needed).
struct Rng(u64);

impl Rng {
    fn new(seed: u64) -> Self {
        Self(seed)
    }

    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn gen_range(&mut self, bound: usize) -> usize {
        if bound <= 1 {
            return 0;
        }
        (self.next_u64() as usize) % bound
    }
}

/// Multi-threaded random simulation over a Stateright `Model`.
pub fn simulate<M>(model: M, opts: &SimulateOptions) -> CheckOutcome<M::State, M::Action>
where
    M: Model + Send + Sync + 'static,
    M::State: Clone + Debug + PartialEq + Serialize + Send + Sync + 'static,
    M::Action: Clone + Debug + PartialEq + Send + Sync + 'static,
{
    let t0 = Instant::now();
    let num_traces = opts.num_traces.max(1);
    let max_depth = if opts.max_depth == 0 {
        500
    } else {
        opts.max_depth
    };
    let search_mode = SearchMode::Simulation {
        num_traces,
        max_depth,
    };
    if let Err(err) = validate_model_for_check(&model) {
        return CheckOutcome::error_outcome(search_mode, err, t0.elapsed().as_secs_f64());
    }

    let workers = opts.workers.max(1);
    let base_seed = opts.seed.unwrap_or_else(|| {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0x5eed_cafe_1234_5678)
    });

    let model = Arc::new(model);
    let next_trace = Arc::new(AtomicUsize::new(0));
    let total_states = Arc::new(AtomicUsize::new(0));
    let max_seen_depth = Arc::new(AtomicUsize::new(0));
    let stop = Arc::new(AtomicBool::new(false));
    let violations_map: Arc<Mutex<BTreeMap<String, Violation<M::State, M::Action>>>> =
        Arc::new(Mutex::new(BTreeMap::new()));
    let io_error: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));

    let mut handles = Vec::with_capacity(workers);
    for worker_id in 0..workers {
        let model = Arc::clone(&model);
        let next_trace = Arc::clone(&next_trace);
        let total_states = Arc::clone(&total_states);
        let max_seen_depth = Arc::clone(&max_seen_depth);
        let stop = Arc::clone(&stop);
        let violations_map = Arc::clone(&violations_map);
        let io_error = Arc::clone(&io_error);
        let deadlock_check = opts.deadlock_check;
        let continue_on_error = opts.continue_on_error;
        let trace_file = opts.trace_file.clone();

        handles.push(std::thread::spawn(move || {
            let mut rng = Rng::new(base_seed.wrapping_add((worker_id as u64 + 1) * 0x9e37_79b9));
            let init_states: Vec<M::State> = model
                .init_states()
                .into_iter()
                .filter(|s| model.within_boundary(s))
                .collect();
            if init_states.is_empty() {
                return;
            }
            let props = model.properties();
            let mut actions = Vec::new();
            let mut candidates = Vec::new();

            loop {
                if stop.load(Ordering::Relaxed) {
                    break;
                }
                let trace_idx = next_trace.fetch_add(1, Ordering::Relaxed);
                if trace_idx >= num_traces {
                    break;
                }

                let init = init_states[rng.gen_range(init_states.len())].clone();
                let mut path: Vec<(M::State, Option<M::Action>)> = Vec::with_capacity(max_depth + 1);
                let mut current = init;

                for step in 0..=max_depth {
                    total_states.fetch_add(1, Ordering::Relaxed);
                    max_seen_depth.fetch_max(step, Ordering::Relaxed);

                    let mut violated_here = false;
                    for prop in &props {
                        if matches!(prop.expectation, Expectation::Always)
                            && !(prop.condition)(&model, &current)
                        {
                            let mut vpath = path.clone();
                            vpath.push((current.clone(), None));
                            let mut map = violations_map.lock().unwrap();
                            map.entry(prop.name.to_string()).or_insert_with(|| Violation {
                                property: prop.name.to_string(),
                                is_deadlock: false,
                                path: vpath,
                            });
                            violated_here = true;
                            if !continue_on_error {
                                stop.store(true, Ordering::Relaxed);
                                break;
                            }
                        }
                    }
                    if violated_here && !continue_on_error {
                        path.push((current, None));
                        break;
                    }

                    if step == max_depth {
                        if deadlock_check {
                            actions.clear();
                            model.actions(&current, &mut actions);
                            let has_succ = actions.drain(..).any(|act| {
                                model
                                    .next_state(&current, act)
                                    .is_some_and(|next| model.within_boundary(&next))
                            });
                            if !has_succ {
                                let mut vpath = path.clone();
                                vpath.push((current.clone(), None));
                                let mut map = violations_map.lock().unwrap();
                                map.entry(DEADLOCK_PROP.to_string()).or_insert_with(|| {
                                    Violation {
                                        property: DEADLOCK_PROP.to_string(),
                                        is_deadlock: true,
                                        path: vpath,
                                    }
                                });
                                if !continue_on_error {
                                    stop.store(true, Ordering::Relaxed);
                                }
                            }
                        }
                        path.push((current, None));
                        break;
                    }

                    actions.clear();
                    candidates.clear();
                    model.actions(&current, &mut actions);
                    for act in actions.drain(..) {
                        if let Some(next) = model.next_state(&current, act.clone()) {
                            if model.within_boundary(&next) {
                                candidates.push((act, next));
                            }
                        }
                    }

                    if candidates.is_empty() {
                        if deadlock_check {
                            let mut vpath = path.clone();
                            vpath.push((current.clone(), None));
                            let mut map = violations_map.lock().unwrap();
                            map.entry(DEADLOCK_PROP.to_string()).or_insert_with(|| Violation {
                                property: DEADLOCK_PROP.to_string(),
                                is_deadlock: true,
                                path: vpath,
                            });
                            if !continue_on_error {
                                stop.store(true, Ordering::Relaxed);
                            }
                        }
                        path.push((current, None));
                        break;
                    }

                    let chosen = rng.gen_range(candidates.len());
                    let (act, next) = candidates.swap_remove(chosen);
                    path.push((current, Some(act)));
                    current = next;
                }

                if let Some(prefix) = &trace_file {
                    let out_path = PathBuf::from(format!(
                        "{}_{}_{}.ndjson",
                        prefix.display(),
                        worker_id,
                        trace_idx
                    ));
                    let write_res: Result<(), String> = (|| {
                        if let Some(parent) = out_path.parent() {
                            if !parent.as_os_str().is_empty() {
                                fs::create_dir_all(parent).map_err(|e| {
                                    format!("failed to create directory {}: {e}", parent.display())
                                })?;
                            }
                        }
                        let file = File::create(&out_path).map_err(|e| {
                            format!("failed to create trace file {}: {e}", out_path.display())
                        })?;
                        let mut writer = BufWriter::new(file);
                        for (idx, (state, action)) in path.iter().enumerate() {
                            let state_val = serde_json::to_value(state).map_err(|e| {
                                format!(
                                    "failed to serialize simulated state at step {idx} in {}: {e}",
                                    out_path.display()
                                )
                            })?;
                            let rec = serde_json::json!({
                                "step": idx,
                                "action": action.as_ref().map(|a| format!("{a:?}")),
                                "state": state_val,
                            });
                            writeln!(writer, "{rec}").map_err(|e| {
                                format!("failed writing trace {}: {e}", out_path.display())
                            })?;
                        }
                        writer.flush().map_err(|e| {
                            format!("failed flushing trace {}: {e}", out_path.display())
                        })
                    })();
                    if let Err(err) = write_res {
                        let mut err_slot = io_error.lock().unwrap();
                        err_slot.get_or_insert(err);
                    }
                }
            }
        }));
    }

    for h in handles {
        h.join().expect("simulation worker panicked");
    }

    let violations: Vec<Violation<M::State, M::Action>> = violations_map
        .lock()
        .unwrap()
        .values()
        .cloned()
        .collect();

    let mut err = io_error.lock().unwrap().take();
    if let Some(first) = violations.first() {
        if let Some(dump_err) = maybe_dump_violation(&opts.dump_trace_json, first) {
            err = Some(dump_err);
        }
    }

    let states_generated = total_states.load(Ordering::Relaxed);
    let max_depth_seen = max_seen_depth.load(Ordering::Relaxed);
    let passed = violations.is_empty() && err.is_none();
    let exit_code = if !violations.is_empty() {
        EXIT_VIOLATION
    } else if err.is_some() {
        EXIT_ERROR
    } else {
        EXIT_OK
    };

    CheckOutcome {
        passed,
        exit_code,
        error: err,
        search_mode,
        exhausted: false,
        states_generated,
        distinct_states: None,
        max_depth: max_depth_seen,
        elapsed_secs: t0.elapsed().as_secs_f64(),
        violations,
        liveness_violations: Vec::new(),
        unreached_premises: Vec::new(),
    }
}

/// Format the TLC-compatible stdout summary and counterexamples for a [`CheckOutcome`],
/// preserving search mode, exhaustion status, and consistent 0-based transition depth.
pub fn format_outcome<S, A>(
    config_name: &str,
    mode_label: &str,
    outcome: &CheckOutcome<S, A>,
) -> String
where
    S: Serialize + Debug,
    A: Debug,
{
    use std::fmt::Write as _;
    let mut out = String::new();
    let _ = writeln!(out, "Specular Stateright ({mode_label}) — config: {config_name}");
    for v in &outcome.violations {
        out.push_str(&format_violation(&v.property, v.is_deadlock, &v.path));
    }
    for lasso in &outcome.liveness_violations {
        out.push_str(&format_lasso(lasso));
    }
    for prop in &outcome.unreached_premises {
        let _ = writeln!(
            out,
            "Warning: Liveness property {prop} premise was never reached (vacuously true)."
        );
    }
    if outcome.passed {
        match outcome.search_mode {
            SearchMode::ExhaustiveBfs | SearchMode::ExhaustiveSymDfs if outcome.exhausted => {
                let _ = writeln!(out, "Model checking completed. No error has been found.");
            }
            SearchMode::BoundedBfs(d) | SearchMode::BoundedSymBfs(d) if !outcome.exhausted => {
                let _ = writeln!(
                    out,
                    "Bounded model checking completed up to depth {d} (state space not exhausted). No error found within depth bound."
                );
            }
            SearchMode::BoundedBfs(_) | SearchMode::BoundedSymBfs(_) => {
                let _ = writeln!(out, "Model checking completed. No error has been found.");
            }
            SearchMode::Simulation {
                num_traces,
                max_depth,
            } => {
                let _ = writeln!(
                    out,
                    "Simulation completed ({num_traces} trace(s), max depth {max_depth}; state space not exhausted). No error found during simulation."
                );
            }
            _ => {
                let _ = writeln!(
                    out,
                    "Model checking stopped before exhaustion. No error has been found so far."
                );
            }
        }
    }
    match outcome.distinct_states {
        Some(distinct) if outcome.exhausted => {
            let _ = writeln!(
                out,
                "{} states generated, {} distinct states found, 0 states left on queue.",
                outcome.states_generated, distinct
            );
            let _ = writeln!(
                out,
                "The depth of the complete state graph search is {}.",
                outcome.max_depth
            );
        }
        Some(distinct) => {
            let _ = writeln!(
                out,
                "{} states generated, {} distinct states found (search not exhaustive).",
                outcome.states_generated, distinct
            );
            let _ = writeln!(
                out,
                "Maximum depth reached: {} (search not exhaustive).",
                outcome.max_depth
            );
        }
        None => {
            let _ = writeln!(
                out,
                "{} states sampled (distinct states not tracked in simulation).",
                outcome.states_generated
            );
            let _ = writeln!(
                out,
                "Maximum depth reached: {} (simulation; not exhaustive).",
                outcome.max_depth
            );
        }
    }
    let _ = writeln!(out, "Finished in {:.3}s.", outcome.elapsed_secs);
    out
}

/// Print a TLC-compatible summary and any counterexamples to stdout, preserving
/// search mode, exhaustion status, and consistent 0-based transition depth.
pub fn print_outcome<S, A>(
    config_name: &str,
    mode_label: &str,
    outcome: &CheckOutcome<S, A>,
) where
    S: Serialize + Debug,
    A: Debug,
{
    if let Some(err) = &outcome.error {
        eprintln!("Error: {err}");
    }
    print!("{}", format_outcome(config_name, mode_label, outcome));
}
