# Rust / Stateright Spec Generation

Model the requested system behavior and contracts in **Rust + Stateright** (`stateright = "0.31"` + Specular's shared `specular_stateright` runtime crate), using the Modeling Brief and its Scenarios to guide verification. Baseline behavior and component interactions do not require a prior bug hypothesis. Every action's logic MUST faithfully follow the implementation's control flow, with every logic block annotated to its source `file:line`.

## Input / Output

**Input**: `modeling-brief.md`, companion `modeling-brief-*.md` documents, target-specific scope guidance when provided, and source code access.

**Output** (a Rust binary crate under `spec/`):

| Phase | Output | Description |
|-------|--------|-------------|
| 0 | `spec/Cargo.toml` | Crate manifest depending on `specular_stateright` (path to `$SPECULAR_ROOT/tools/specular_stateright`), `stateright = "0.31"`, `serde`, `serde_json` |
| 1 | `spec/src/base.rs` | Base state machine (`State`, `Action`, `BaseModel`), safety & extension invariants, structural invariants, and `Fairness` / `LivenessProperty` definitions |
| 2 | `spec/src/mc.rs` | Model-checking wrapper with counter-bounded fault injection, `Representative` symmetry reduction, and named configs (`MC`, `MC_hunt_<scenario>`, `MC_hunt_<scenario>_live`) |
| 2.5 | `spec/brief-coverage.md` | **Mandatory** self-audit mapping scope, baseline behavior, Scenarios, and properties to `mc.rs` configs and invariants |
| 3 | `spec/src/trace.rs` | `TraceAdapter` implementation (Category A linear cursor or Category B timebox `viable_pids`) with real `validate_post_state` checks and tightly constrained silent actions |
| 3.5 | `spec/src/main.rs` | `SpecApp` CLI entrypoint registering all MC, liveness, and trace configs |
| 4 | `spec/instrumentation-spec.md` | Action-to-code mapping for harness generation |

Before finishing spec generation, **verify `cargo check --manifest-path spec/Cargo.toml` succeeds cleanly**.

---

## Step 0: Determine System Category & Crate Setup

Read `modeling-brief.md` and confirm whether the target is:
- **Category A (Distributed / Message-Passing)**: linear total-order trace validation (`TraceMode::CategoryA`, the default).
- **Category B (Concurrent / Lock-Free / Runtime)**: per-thread timebox interval partial-order trace validation (`TraceMode::CategoryB` via `viable_pids`). Model per-thread PCs, cached snapshots, linearization points, memory visibility, and retire/reclaim windows rather than forcing a message-passing template.

Create `spec/Cargo.toml`:
```toml
[package]
name = "<target>_spec"
version = "0.1.0"
edition = "2021"

[dependencies]
serde = { version = "1", features = ["derive"] }
serde_json = "1"
specular_stateright = { path = "<path-to-specular>/tools/specular_stateright" }
stateright = "0.31"
```

---

## Phase 1: Base Spec (`spec/src/base.rs`)

1. **Design deterministic, hashable state**:
   - Derive `#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]` on `State` (and `PartialOrd, Ord` where helpful for symmetry canonicalization).
   - **Never use `HashMap` or `HashSet` inside `State`!** Their iteration order is nondeterministic, breaking Stateright path reconstruction and hashing. Always use `BTreeMap`, `BTreeSet`, fixed arrays `[T; N]`, or `Vec<T>`.
2. **Design actions**:
   - Name `Action` enum variants after implementation functions (`HandleAppendEntries`, `CommitEntry`, etc.).
   - Split actions where implementation code paths diverge; merging hides bugs.
   - Annotate every guard, branch, and state update with `// file:line` comments citing the real source code.
   - Keep `init_states`, `actions`, and `next_state` pure and deterministic.
3. **Write invariants & liveness**:
   - Standard safety invariants, structural/type invariants, and Scenario-specific extension invariants as plain `pub fn inv_*(model: &M, state: &State) -> bool` functions.
   - For each Liveness property in brief §5, define a `Fairness<State, Action>` (with `.wf(...)` and `.sf(...)` clauses grounded in code guarantees) and `LivenessProperty::new("Name", p, q)`.

---

## Phase 2: MC Spec (`spec/src/mc.rs`)

1. **Counter-bound only fault-injection actions** (timeouts, crashes, message loss/duplication, restarts). Do NOT bound normal reactive/deterministic transitions.
2. **Symmetry reduction**: implement `stateright::Representative` on `McState` (canonicalizing symmetric node/client IDs) so `add_sym_model` / `add_sym_liveness` run symmetry-reduced DFS (in `stateright 0.31`, `spawn_dfs` uses `.symmetry()` while `spawn_bfs` ignores it).
3. **Define named configs**:
   - **`MC`**: convergence config — standard safety + structural invariants only (extension invariants disabled until convergence).
   - **`MC_hunt_<scenario>`**: one per Scenario / cross-component interaction — enable target extension invariants **alongside** all standard safety & structural invariants. Do NOT shrink fault bounds that make the bug reachable.
   - **`MC_hunt_<scenario>_live`**: one per Liveness property in brief §5, paired with justified `Fairness` and `LivenessProperty` definitions.

---

## Phase 2.5: Brief Coverage Self-Audit (`spec/brief-coverage.md`)

Read the actual `spec/src/base.rs`, `spec/src/mc.rs`, and `spec/src/main.rs` files and audit that:
- Every Safety invariant in brief §5 is enabled in at least one `MC_hunt_*` config.
- Every Liveness property in brief §5 has a registered `MC_hunt_*_live` config.
- Every brief §2 Scenario and §6.1 finding has a targeting hunt config whose fault limits allow reaching it (or an explicit written justification if out of scope).

---

## Phase 3: Trace Spec (`spec/src/trace.rs`)

Implement `specular_stateright::TraceAdapter`:
- `mode(&self) -> TraceMode`: `TraceMode::CategoryA` (linear cursor) or `TraceMode::CategoryB` (timebox intervals `[start, end]` per `pid` via `viable_pids`).
- `TraceEvent` supports both Specular's Category A envelope (`{"tag":"trace","ts":...,"event":{"name":"...","nid":"...","state":{...},"msg":{...}}}`) and flat NDJSON objects transparently via `event_name()`, `state_obj()`, `msg_obj()`, and `field()`.
- For Category B, every event MUST carry a valid non-empty thread ID (`pid`/`tid`/`thread`/`worker`/`nid`) and valid integer timestamps (`start` <= `end`, monotonic per thread; supports full `u64` / `i64` timestamps). All per-thread events from one concurrent execution MUST be merged into a single NDJSON file per execution (preserving per-thread order) so `viable_pids` sees every thread together.
- `init_states(&self, events: &[TraceEvent]) -> Vec<Self::State>` or `init_states_with_config(&self, events: &[TraceEvent], configs: &[TraceEvent]) -> Vec<Self::State>`: reconstruct initial state, reading `"tag": "config"` header records from `configs` when cluster membership or tuning parameters are dynamic.
- `step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)>`: dispatch by `event.event_name()` to base model transitions; return `(action_name, next_state)` pairs.
- `silent_steps(&self, state: &Self::State, next_event: Option<&TraceEvent>) -> Vec<(String, Self::State)>`: tightly constrained silent actions for uninstrumented internal transitions. Unconstrained silent actions cause search blowup.
- **`validate_post_state(&self, state: &Self::State, event: &TraceEvent) -> Result<(), String>`**: MUST NOT be a stub! Check every captured post-state field against `state` and return a descriptive `Err("field: expected X, got Y")` on mismatch.
- `invariants(&self)`: expose key safety invariants so `--check-invariants` can detect code defects directly on traces.

---

## Phase 3.5: CLI Entrypoint (`spec/src/main.rs`)

Register every config via `specular_stateright::SpecApp`:
```rust
mod base;
mod mc;
mod trace;

use specular_stateright::SpecApp;
use std::process::ExitCode;

fn main() -> ExitCode {
    SpecApp::new("<target>")
        .add_sym_model("MC", "Convergence safety + structural invariants", mc::mc_convergence)
        .add_sym_model("MC_hunt_s1", "Scenario 1 bug hunt", mc::mc_hunt_s1)
        .add_sym_liveness("MC_hunt_s1_live", "Scenario 1 liveness", mc::mc_hunt_s1_live)
        .add_trace("Trace", "NDJSON trace validation", trace::TraceValidator::new)
        .run_from_env()
}
```

Verify everything compiles cleanly:
```bash
cargo check --manifest-path spec/Cargo.toml
cargo run --release --manifest-path spec/Cargo.toml -- list-configs
```

---

## Phase 4: Instrumentation Spec (`spec/instrumentation-spec.md`)

Write `spec/instrumentation-spec.md` with the exact 1:1 mapping from each spec action in `src/base.rs` / `src/trace.rs` to source code `file:line`, trigger point (before/after operation), and NDJSON event fields (including `pid`, `start`, `end` for Category B).

---

## Critical Rules

1. **Model the implementation, not the paper.** Deviations from the textbook algorithm are where bugs hide.
2. **Annotate every logic block with `file:line`.** Not optional.
3. **Never put `HashMap`/`HashSet` in `State`.** Use `BTreeMap`/`BTreeSet` for deterministic hashing and path reconstruction.
4. **`validate_post_state` must be real.** Never leave it returning `Ok(())` without checking captured trace fields.
5. **Tightly constrain silent actions.** Never allow unbounded silent loops.
6. **Compile-check before handoff.** `cargo check --manifest-path spec/Cargo.toml` must exit 0.
