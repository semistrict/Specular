//! Exact finite-state TLA+ liveness (`P ~> Q`) checker under weak fairness (`WF_vars`)
//! and strong fairness (`SF_vars`) constraints over a Stateright `Model`,
//! with concrete lasso counterexample reconstruction.
//!
//! Because TLA+ `[][Next]_vars` always admits stuttering steps (`s' = s`), a counterexample
//! to `P ~> Q` exists if and only if some reachable state satisfying `P && !Q` can reach either:
//! - a state `s` in `!Q` where every `WF` and `SF` constraint is disabled (infinite stuttering), or
//! - a non-trivial strongly connected component `C` contained in `!Q` in which:
//!   - every `WF_i` is either disabled at some state in `C` or taken by some non-stuttering
//!     edge inside `C`, and
//!   - every `SF_j` is either disabled at every state in `C` or taken by some non-stuttering
//!     edge inside `C`.
//!
//! Exact liveness always builds the complete, concrete (unreduced, unbounded) reachable state
//! graph so per-process fairness clauses and reconstructed lasso transitions remain sound and
//! directly replayable.

use std::collections::{HashMap, VecDeque};
use std::hash::Hash;

use stateright::Model;

pub type ActionPred<S, A> = Box<dyn Fn(&S, &A) -> bool + Send + Sync>;

pub struct Fairness<S, A> {
    pub weak: Vec<ActionPred<S, A>>,
    pub strong: Vec<ActionPred<S, A>>,
}

impl<S, A> Fairness<S, A> {
    pub fn new() -> Self {
        Self {
            weak: Vec::new(),
            strong: Vec::new(),
        }
    }

    pub fn wf(mut self, f: impl Fn(&S, &A) -> bool + Send + Sync + 'static) -> Self {
        self.weak.push(Box::new(f));
        self
    }

    pub fn sf(mut self, f: impl Fn(&S, &A) -> bool + Send + Sync + 'static) -> Self {
        self.strong.push(Box::new(f));
        self
    }
}

impl<S, A> Default for Fairness<S, A> {
    fn default() -> Self {
        Self::new()
    }
}

/// Named `P ~> Q` leads-to temporal property.
pub struct LivenessProperty<S> {
    pub name: String,
    pub p: Box<dyn Fn(&S) -> bool + Send + Sync>,
    pub q: Box<dyn Fn(&S) -> bool + Send + Sync>,
}

impl<S> LivenessProperty<S> {
    pub fn new(
        name: impl Into<String>,
        p: impl Fn(&S) -> bool + Send + Sync + 'static,
        q: impl Fn(&S) -> bool + Send + Sync + 'static,
    ) -> Self {
        Self {
            name: name.into(),
            p: Box::new(p),
            q: Box::new(q),
        }
    }
}

/// Concrete lasso counterexample to `P ~> Q`.
#[derive(Clone, Debug)]
pub struct LassoCounterexample<S, A> {
    pub property: String,
    /// States from an initial state up to and including the loop entry state.
    /// `prefix[i].1` is the action taken from `prefix[i].0` to `prefix[i + 1].0`.
    pub prefix: Vec<(S, Option<A>)>,
    /// Edges `(state, action)` forming a fair cycle starting and ending at `prefix.last().unwrap().0`.
    /// Empty when `stuttering == true`.
    pub cycle: Vec<(S, A)>,
    /// True when the counterexample stutters forever at `prefix.last()`.
    pub stuttering: bool,
}

#[derive(Debug)]
pub struct LivenessResult<S, A> {
    pub distinct_states: usize,
    pub total_edges: usize,
    pub premise_reached: bool,
    pub violated: bool,
    pub counterexample: Option<LassoCounterexample<S, A>>,
}

/// Complete, concrete finite state graph labeled with enabled/taken fairness masks and BFS parents.
pub struct StateGraph<S, A> {
    states: Vec<S>,
    init_ids: Vec<usize>,
    parent: Vec<Option<(usize, A)>>,
    adj: Vec<Vec<(usize, A, u64, u64)>>,
    wf_enabled: Vec<u64>,
    sf_enabled: Vec<u64>,
    n_wf: usize,
    n_sf: usize,
    total_edges: usize,
    max_depth: usize,
}

impl<S, A> StateGraph<S, A>
where
    S: Clone + Eq + Hash,
    A: Clone,
{
    /// Build the complete, concrete reachable state graph for exact liveness checking.
    pub fn build<M>(model: &M, fairness: &Fairness<S, A>) -> Self
    where
        M: Model<State = S, Action = A>,
    {
        let n_wf = fairness.weak.len();
        let n_sf = fairness.strong.len();
        assert!(n_wf <= 64 && n_sf <= 64, "at most 64 WF and 64 SF clauses");

        let mut id_of: HashMap<S, usize> = HashMap::new();
        let mut states: Vec<S> = Vec::new();
        let mut init_ids: Vec<usize> = Vec::new();
        let mut parent: Vec<Option<(usize, A)>> = Vec::new();
        let mut depths: Vec<usize> = Vec::new();
        let mut queue: VecDeque<usize> = VecDeque::new();

        for init in model.init_states() {
            if !model.within_boundary(&init) {
                continue;
            }
            if let std::collections::hash_map::Entry::Vacant(e) = id_of.entry(init.clone()) {
                let id = states.len();
                e.insert(id);
                states.push(init);
                init_ids.push(id);
                parent.push(None);
                depths.push(0);
                queue.push_back(id);
            }
        }

        let mut adj: Vec<Vec<(usize, A, u64, u64)>> = Vec::new();
        let mut wf_enabled: Vec<u64> = Vec::new();
        let mut sf_enabled: Vec<u64> = Vec::new();
        let mut actions = Vec::new();
        let mut total_edges = 0usize;
        let mut max_depth = 0usize;

        while let Some(u) = queue.pop_front() {
            let depth = depths[u];
            max_depth = max_depth.max(depth);
            let state = states[u].clone();
            actions.clear();
            model.actions(&state, &mut actions);
            let mut u_wf_en = 0u64;
            let mut u_sf_en = 0u64;
            let mut edges = Vec::new();

            for act in actions.drain(..) {
                let Some(next) = model.next_state(&state, act.clone()) else {
                    continue;
                };
                if !model.within_boundary(&next) {
                    continue;
                }
                let non_stutter = next != state;
                let mut wf_taken = 0u64;
                let mut sf_taken = 0u64;
                if non_stutter {
                    for (i, pred) in fairness.weak.iter().enumerate() {
                        if pred(&state, &act) {
                            wf_taken |= 1u64 << i;
                        }
                    }
                    for (i, pred) in fairness.strong.iter().enumerate() {
                        if pred(&state, &act) {
                            sf_taken |= 1u64 << i;
                        }
                    }
                    u_wf_en |= wf_taken;
                    u_sf_en |= sf_taken;
                }
                let v = match id_of.entry(next.clone()) {
                    std::collections::hash_map::Entry::Occupied(e) => *e.get(),
                    std::collections::hash_map::Entry::Vacant(e) => {
                        let id = states.len();
                        e.insert(id);
                        states.push(next);
                        parent.push(Some((u, act.clone())));
                        depths.push(depth + 1);
                        queue.push_back(id);
                        id
                    }
                };
                edges.push((v, act, wf_taken, sf_taken));
                total_edges += 1;
            }

            let cur_len = states.len();
            if adj.len() < cur_len {
                adj.resize_with(cur_len, Vec::new);
                wf_enabled.resize(cur_len, 0);
                sf_enabled.resize(cur_len, 0);
            }
            adj[u] = edges;
            wf_enabled[u] = u_wf_en;
            sf_enabled[u] = u_sf_en;
        }

        let cur_len = states.len();
        adj.resize_with(cur_len, Vec::new);
        wf_enabled.resize(cur_len, 0);
        sf_enabled.resize(cur_len, 0);

        Self {
            states,
            init_ids,
            parent,
            adj,
            wf_enabled,
            sf_enabled,
            n_wf,
            n_sf,
            total_edges,
            max_depth,
        }
    }

    pub fn distinct_states(&self) -> usize {
        self.states.len()
    }

    pub fn total_edges(&self) -> usize {
        self.total_edges
    }

    pub fn init_count(&self) -> usize {
        self.init_ids.len()
    }

    pub fn max_depth(&self) -> usize {
        self.max_depth
    }

    /// Checks `p(s) ~> q(s)` on this complete concrete state graph and reconstructs a concrete
    /// replayable lasso counterexample if violated.
    ///
    /// Returns `Err` if the state graph has zero initial states within boundary.
    pub fn check_leads_to(
        &self,
        property_name: impl Into<String>,
        p: impl Fn(&S) -> bool,
        q: impl Fn(&S) -> bool,
    ) -> Result<LivenessResult<S, A>, String> {
        if self.init_ids.is_empty() {
            return Err("Model has zero initial states within boundary.".to_string());
        }
        let property = property_name.into();
        let n = self.states.len();
        let in_q: Vec<bool> = self.states.iter().map(&q).collect();
        let in_p: Vec<bool> = self.states.iter().map(&p).collect();
        let premise_reached = in_p.iter().any(|&v| v);

        // BFS from all states satisfying `P && !Q` staying within `!Q`.
        let mut active = vec![false; n];
        let mut from_p_parent: Vec<Option<(usize, A)>> = vec![None; n];
        let mut bfs = VecDeque::new();
        for u in 0..n {
            if !in_q[u] && in_p[u] {
                active[u] = true;
                bfs.push_back(u);
            }
        }
        while let Some(u) = bfs.pop_front() {
            for (v, act, _, _) in &self.adj[u] {
                if !in_q[*v] && !active[*v] {
                    active[*v] = true;
                    from_p_parent[*v] = Some((u, act.clone()));
                    bfs.push_back(*v);
                }
            }
        }

        // Case 1: infinite stuttering at a state in `active` with no WF/SF enabled.
        for u in 0..n {
            if active[u] && self.wf_enabled[u] == 0 && self.sf_enabled[u] == 0 {
                let prefix = self.build_prefix(u, &from_p_parent);
                return Ok(LivenessResult {
                    distinct_states: n,
                    total_edges: self.total_edges,
                    premise_reached,
                    violated: true,
                    counterexample: Some(LassoCounterexample {
                        property,
                        prefix,
                        cycle: Vec::new(),
                        stuttering: true,
                    }),
                });
            }
        }

        // Case 2: non-trivial fair SCC contained in `active`.
        let initial_nodes: Vec<usize> = (0..n).filter(|&u| active[u]).collect();
        if let Some(fair_scc) = find_fair_scc(
            &initial_nodes,
            &self.adj,
            &self.wf_enabled,
            &self.sf_enabled,
            self.n_wf,
            self.n_sf,
            n,
        ) {
            let entry = fair_scc[0];
            let prefix = self.build_prefix(entry, &from_p_parent);
            let cycle = self.build_fair_cycle(&fair_scc, entry);
            return Ok(LivenessResult {
                distinct_states: n,
                total_edges: self.total_edges,
                premise_reached,
                violated: true,
                counterexample: Some(LassoCounterexample {
                    property,
                    prefix,
                    cycle,
                    stuttering: false,
                }),
            });
        }

        Ok(LivenessResult {
            distinct_states: n,
            total_edges: self.total_edges,
            premise_reached,
            violated: false,
            counterexample: None,
        })
    }

    /// Reconstruct a path from an initial state through a `P && !Q` state to `target`.
    fn build_prefix(
        &self,
        target: usize,
        from_p_parent: &[Option<(usize, A)>],
    ) -> Vec<(S, Option<A>)> {
        let mut p_segment: Vec<(usize, A)> = Vec::new();
        let mut cur = target;
        while let Some((prev, act)) = &from_p_parent[cur] {
            p_segment.push((*prev, act.clone()));
            cur = *prev;
        }
        p_segment.reverse();

        let mut init_segment: Vec<(usize, A)> = Vec::new();
        let mut anchor = cur;
        while let Some((prev, act)) = &self.parent[anchor] {
            init_segment.push((*prev, act.clone()));
            anchor = *prev;
        }
        init_segment.reverse();

        let mut prefix: Vec<(S, Option<A>)> = Vec::new();
        for (node, act) in init_segment.into_iter().chain(p_segment.into_iter()) {
            prefix.push((self.states[node].clone(), Some(act)));
        }
        prefix.push((self.states[target].clone(), None));
        prefix
    }

    /// Construct a concrete fair cycle inside `scc` starting and ending at `entry`.
    fn build_fair_cycle(&self, scc: &[usize], entry: usize) -> Vec<(S, A)> {
        let n = self.states.len();
        let mut in_scc = vec![false; n];
        for &u in scc {
            in_scc[u] = true;
        }

        let wf_all = if self.n_wf == 64 {
            u64::MAX
        } else {
            (1u64 << self.n_wf) - 1
        };
        let sf_all = if self.n_sf == 64 {
            u64::MAX
        } else {
            (1u64 << self.n_sf) - 1
        };

        let mut wf_always_en = wf_all;
        let mut sf_some_en = 0u64;
        for &u in scc {
            wf_always_en &= self.wf_enabled[u];
            sf_some_en |= self.sf_enabled[u];
        }
        sf_some_en &= sf_all;

        let mut cycle: Vec<(S, A)> = Vec::new();
        let mut curr = entry;
        let mut wf_taken_walk = 0u64;
        let mut sf_taken_walk = 0u64;
        let mut wf_disabled_visited = !self.wf_enabled[entry] & wf_all;

        let append_path = |from: usize,
                           to: usize,
                           cycle: &mut Vec<(S, A)>,
                           wf_t: &mut u64,
                           sf_t: &mut u64,
                           wf_dis: &mut u64| {
            if from == to {
                return;
            }
            let path = self.shortest_path_in_scc(from, to, &in_scc);
            for (u, act, w, s, v) in path {
                cycle.push((self.states[u].clone(), act));
                *wf_t |= w;
                *sf_t |= s;
                *wf_dis |= !self.wf_enabled[v] & wf_all;
            }
        };

        for i in 0..self.n_wf {
            let bit = 1u64 << i;
            if (wf_always_en & bit) != 0 {
                if (wf_taken_walk & bit) == 0 {
                    if let Some((x, act, w, s, y)) =
                        self.find_edge_in_scc(scc, &in_scc, |w, _| (w & bit) != 0)
                    {
                        append_path(
                            curr,
                            x,
                            &mut cycle,
                            &mut wf_taken_walk,
                            &mut sf_taken_walk,
                            &mut wf_disabled_visited,
                        );
                        cycle.push((self.states[x].clone(), act));
                        wf_taken_walk |= w;
                        sf_taken_walk |= s;
                        wf_disabled_visited |= !self.wf_enabled[y] & wf_all;
                        curr = y;
                    }
                }
            } else if (wf_taken_walk & bit) == 0 && (wf_disabled_visited & bit) == 0 {
                if let Some(&w_node) = scc.iter().find(|&&u| (self.wf_enabled[u] & bit) == 0) {
                    append_path(
                        curr,
                        w_node,
                        &mut cycle,
                        &mut wf_taken_walk,
                        &mut sf_taken_walk,
                        &mut wf_disabled_visited,
                    );
                    curr = w_node;
                }
            }
        }

        for j in 0..self.n_sf {
            let bit = 1u64 << j;
            if (sf_some_en & bit) != 0 && (sf_taken_walk & bit) == 0 {
                if let Some((x, act, w, s, y)) =
                    self.find_edge_in_scc(scc, &in_scc, |_, s| (s & bit) != 0)
                {
                    append_path(
                        curr,
                        x,
                        &mut cycle,
                        &mut wf_taken_walk,
                        &mut sf_taken_walk,
                        &mut wf_disabled_visited,
                    );
                    cycle.push((self.states[x].clone(), act));
                    wf_taken_walk |= w;
                    sf_taken_walk |= s;
                    wf_disabled_visited |= !self.wf_enabled[y] & wf_all;
                    curr = y;
                }
            }
        }

        if cycle.is_empty() {
            if let Some((x, act, _, _, y)) = self.find_edge_in_scc(scc, &in_scc, |_, _| true) {
                append_path(
                    curr,
                    x,
                    &mut cycle,
                    &mut wf_taken_walk,
                    &mut sf_taken_walk,
                    &mut wf_disabled_visited,
                );
                cycle.push((self.states[x].clone(), act));
                curr = y;
            }
        }

        append_path(
            curr,
            entry,
            &mut cycle,
            &mut wf_taken_walk,
            &mut sf_taken_walk,
            &mut wf_disabled_visited,
        );
        cycle
    }

    fn find_edge_in_scc(
        &self,
        scc: &[usize],
        in_scc: &[bool],
        pred: impl Fn(u64, u64) -> bool,
    ) -> Option<(usize, A, u64, u64, usize)> {
        for &u in scc {
            for (v, act, w, s) in &self.adj[u] {
                if in_scc[*v] && pred(*w, *s) {
                    return Some((u, act.clone(), *w, *s, *v));
                }
            }
        }
        None
    }

    fn shortest_path_in_scc(
        &self,
        src: usize,
        dst: usize,
        in_scc: &[bool],
    ) -> Vec<(usize, A, u64, u64, usize)> {
        let mut prev: HashMap<usize, (usize, A, u64, u64)> = HashMap::new();
        let mut queue = VecDeque::new();
        queue.push_back(src);
        let mut visited = HashMap::new();
        visited.insert(src, ());

        while let Some(u) = queue.pop_front() {
            if u == dst {
                break;
            }
            for (v, act, w, s) in &self.adj[u] {
                if in_scc[*v] && !visited.contains_key(v) {
                    visited.insert(*v, ());
                    prev.insert(*v, (u, act.clone(), *w, *s));
                    queue.push_back(*v);
                }
            }
        }

        let mut path = Vec::new();
        let mut cur = dst;
        while cur != src {
            let (u, act, w, s) = prev.remove(&cur).expect("SCC must be strongly connected");
            path.push((u, act, w, s, cur));
            cur = u;
        }
        path.reverse();
        path
    }
}

/// Checks `p(s) ~> q(s)` on the complete concrete finite state graph of `model` under `fairness`.
///
/// Returns `Err` if the model has zero initial states within boundary.
pub fn check_leads_to<M>(
    model: &M,
    property_name: impl Into<String>,
    p: impl Fn(&M::State) -> bool,
    q: impl Fn(&M::State) -> bool,
    fairness: &Fairness<M::State, M::Action>,
) -> Result<LivenessResult<M::State, M::Action>, String>
where
    M: Model,
    M::State: Clone + Eq + Hash,
    M::Action: Clone,
{
    StateGraph::build(model, fairness).check_leads_to(property_name, p, q)
}

fn find_fair_scc<A>(
    initial_nodes: &[usize],
    adj: &[Vec<(usize, A, u64, u64)>],
    wf_enabled: &[u64],
    sf_enabled: &[u64],
    n_wf: usize,
    n_sf: usize,
    total_n: usize,
) -> Option<Vec<usize>> {
    let wf_all = if n_wf == 64 {
        u64::MAX
    } else {
        (1u64 << n_wf) - 1
    };
    let sf_all = if n_sf == 64 {
        u64::MAX
    } else {
        (1u64 << n_sf) - 1
    };

    let mut worklist: Vec<Vec<usize>> = vec![initial_nodes.to_vec()];
    let mut allowed = vec![false; total_n];
    let mut in_scc = vec![false; total_n];

    let mut index = vec![0u32; total_n];
    let mut lowlink = vec![0u32; total_n];
    let mut on_stack = vec![false; total_n];

    while let Some(nodes) = worklist.pop() {
        if nodes.is_empty() {
            continue;
        }
        for &u in &nodes {
            allowed[u] = true;
            index[u] = 0;
            on_stack[u] = false;
        }

        let sccs = tarjan_sccs(&nodes, adj, &allowed, &mut index, &mut lowlink, &mut on_stack);

        for &u in &nodes {
            allowed[u] = false;
        }

        for scc in sccs {
            for &u in &scc {
                in_scc[u] = true;
            }

            let mut has_internal_edge = false;
            let mut wf_always_en = wf_all;
            let mut sf_some_en = 0u64;
            let mut wf_taken = 0u64;
            let mut sf_taken = 0u64;

            for &u in &scc {
                wf_always_en &= wf_enabled[u];
                sf_some_en |= sf_enabled[u];
                for &(v, _, w_t, s_t) in &adj[u] {
                    if in_scc[v] {
                        has_internal_edge = true;
                        wf_taken |= w_t;
                        sf_taken |= s_t;
                    }
                }
            }

            for &u in &scc {
                in_scc[u] = false;
            }

            if !has_internal_edge {
                continue;
            }

            let bad_wf = wf_always_en & !wf_taken;
            if bad_wf != 0 {
                continue;
            }

            let bad_sf = (sf_some_en & sf_all) & !sf_taken;
            if bad_sf == 0 {
                return Some(scc);
            }

            let reduced: Vec<usize> = scc
                .into_iter()
                .filter(|&u| (sf_enabled[u] & bad_sf) == 0)
                .collect();
            if !reduced.is_empty() {
                worklist.push(reduced);
            }
        }
    }
    None
}

/// Iterative Tarjan SCC algorithm on the induced subgraph of `nodes` (marked in `allowed`).
fn tarjan_sccs<A>(
    nodes: &[usize],
    adj: &[Vec<(usize, A, u64, u64)>],
    allowed: &[bool],
    index: &mut [u32],
    lowlink: &mut [u32],
    on_stack: &mut [bool],
) -> Vec<Vec<usize>> {
    let mut next_index = 1u32;
    let mut tarjan_stack: Vec<usize> = Vec::new();
    let mut call_stack: Vec<(usize, usize)> = Vec::new();
    let mut sccs: Vec<Vec<usize>> = Vec::new();

    for &start in nodes {
        if index[start] != 0 {
            continue;
        }
        index[start] = next_index;
        lowlink[start] = next_index;
        next_index += 1;
        tarjan_stack.push(start);
        on_stack[start] = true;
        call_stack.push((start, 0));

        while let Some((u, edge_idx)) = call_stack.last_mut() {
            let u = *u;
            if *edge_idx < adj[u].len() {
                let v = adj[u][*edge_idx].0;
                *edge_idx += 1;
                if !allowed[v] {
                    continue;
                }
                if index[v] == 0 {
                    index[v] = next_index;
                    lowlink[v] = next_index;
                    next_index += 1;
                    tarjan_stack.push(v);
                    on_stack[v] = true;
                    call_stack.push((v, 0));
                } else if on_stack[v] {
                    lowlink[u] = lowlink[u].min(index[v]);
                }
            } else {
                call_stack.pop();
                if lowlink[u] == index[u] {
                    let mut scc = Vec::new();
                    while let Some(w) = tarjan_stack.pop() {
                        on_stack[w] = false;
                        scc.push(w);
                        if w == u {
                            break;
                        }
                    }
                    sccs.push(scc);
                }
                if let Some(&(parent, _)) = call_stack.last() {
                    lowlink[parent] = lowlink[parent].min(lowlink[u]);
                }
            }
        }
    }
    sccs
}
