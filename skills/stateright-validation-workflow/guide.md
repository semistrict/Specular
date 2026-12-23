# Rust / Stateright Verification Workflow (Orchestration)

Iteratively refine a Rust/Stateright specification crate (`spec/`) by alternating between NDJSON trace validation and Stateright model checking until both pass simultaneously, then hunt for real implementation bugs across all `MC_hunt_*` and `MC_hunt_*_live` configurations.

## Why Iteration is Necessary

- **Trace validation** ensures: `Code ⊆ Model` (the spec covers all observed system executions).
- **Model checking** ensures: `Model ⊆ Allowed` (the spec permits no illegal states or unfair liveness cycles).

Convergence happens when all traces pass AND `MC` model checking passes in the same round with no spec edits.

## Running Commands Under Stateright

Specular's existing tooling supports `--checker=stateright` natively (no Java/TLC required):

- **Compile check**:
  ```bash
  cargo check --manifest-path spec/Cargo.toml
  ```
- **List registered configs**:
  ```bash
  cargo run --release --manifest-path spec/Cargo.toml -- list-configs
  ```
- **Parallel trace validation** (via `validate.sh`, which builds once in release mode and fans out traces — for Category B, pass ONLY the merged one-file-per-execution NDJSON captures, never separate per-thread files):
  ```bash
  "$SPECULAR_ROOT/scripts/tlc/validate.sh" -s spec/Cargo.toml -c Trace traces/*.ndjson
  ```
  Or for debugging a single trace with full mismatch diagnostics and action coverage:
  ```bash
  cargo run --release --manifest-path spec/Cargo.toml -- trace --config Trace --trace traces/foo.ndjson --check-invariants
  ```
- **Model checking & simulation** (prefer the `start_tlc` / `wait_tlc` MCP tools, or `run_model_check.sh` with `SPECULAR_TLC_BACKEND=stateright`):
  - Exhaustive check (BFS or Sym-DFS depending on config registration):
    `start_tlc(work_dir="<work_dir>/spec", spec_file="Cargo.toml", config_file="MC", options=["-w", "auto", "-t", "30"])`
  - Continue on error (find multiple violated invariants in one pass):
    `options=["-w", "auto", "-t", "30", "-C"]`
  - Deadlock check: add `"-D"`
  - Bounded depth: add `"-d", "20"`
  - JSON counterexample dump: add `"-j", "output/MC_hunt_s1.trace.json"`
  - Multi-threaded random simulation (when exhaustive check does not finish within budget):
    `options=["-S", "-n", "100000", "-p", "200", "-w", "auto", "-t", "30"]`
- **Counterexample log diffing**: `specular_stateright` prints TLC-compatible `State N:` / `/\ field = value` counterexamples, so `scripts/tlc/parse_tlc_log.py` works directly on saved logs.

## Required Artifacts (relative to `.specular-output/`)

| Artifact | Path | Description |
|----------|------|-------------|
| Changelog | `spec/changelog.md` | Unified record of all modifications across iterations |
| MC output | `spec/output/` | Saved model-checking / liveness / simulation logs and JSON traces |
| Bug report | `spec/bug-report.md` | Bug hunting results (written even if no bugs found) |
| Findings index | `spec/findings.json` | Machine-readable mirror of `bug-report.md` (same schema v2 as TLA+ `validation-workflow`: `workflow_complete`, `findings` array) |

---

## Phase 0: Initialization

1. Verify `spec/Cargo.toml`, `spec/src/{base,mc,trace,main}.rs`, `spec/instrumentation-spec.md`, `harness/run.sh`, and `traces/*.ndjson` exist.
2. Run `cargo check --manifest-path spec/Cargo.toml` and `list-configs` to verify all configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`, `Trace`) are registered.
3. Read `spec/instrumentation-spec.md`, `harness/INSTRUMENTATION.md`, and `harness/trace-coverage.md`.
4. Verify `spec/src/trace.rs` has a real `validate_post_state` implementation (not a stub).
5. Open or create `spec/changelog.md`.

---

## Phase 1: Trace Validation Round

1. Run `validate.sh -s spec/Cargo.toml -c Trace traces/*.ndjson` on all trace files.
2. For each failing trace, run the single-trace command directly to inspect:
   - Failing line number and JSON event
   - Viable PIDs (Category B)
   - Model state at the deepest matched frontier
   - Exact `validate_post_state` mismatch or "no transition enabled" diagnostic
3. Classify each failure against the real source code:
   - **Spec bug**: fix `src/base.rs` or `src/trace.rs`, record `[fix]` in `spec/changelog.md`.
   - **Harness bug**: fix `harness/` and re-collect traces via `harness/run.sh`, record `[fix-harness]`.
   - **Code defect**: the real trace violates a system contract — keep the spec faithful to the code, add/enable an invariant catching it, and record `[bug]`.
4. Never weaken `validate_post_state`, drop traces, or add unconstrained silent actions to make a trace pass.
5. Re-run `validate.sh` across ALL traces to catch regressions, and update `harness/trace-coverage.md` using the action coverage output.

---

## Phase 2: Model Checking Round (Convergence)

1. Run `MC` (standard safety + structural invariants only — NOT `MC_hunt_*`) via `start_tlc` / `run_model_check.sh`.
2. For each violation (exit code `12`), inspect the counterexample trace and classify:
   - **Case A (Invariant bug)**: invariant is too strong or misstated → fix invariant (`[fix-inv]`).
   - **Case B (Spec / fault-model bug)**: spec permits a transition the implementation forbids → cross-check source code, fix `src/base.rs` / `src/mc.rs` (`[fix-spec]`).
   - **Case C (Real implementation bug)**: every transition in the counterexample matches real code → save log to `spec/output/`, record `[bug]` in `spec/changelog.md`, and continue checking (`-C` or filtering known bug).
3. Repeat until `MC` completes with exit code `0` (`Model checking completed. No error has been found.`).

---

## Phase 3: Convergence Check

- If Phase 2 modified `src/base.rs` or `src/mc.rs` in a way that affects base transitions → return to Phase 1 and re-validate all traces.
- If both Phase 1 and Phase 2 pass in the same round with no spec changes → **converged**. Proceed to Bug Hunting.

---

## Phase 4: Bug Hunting

1. **Safety configs (`MC_hunt_*`) first**:
   - Run exhaustive BFS/Sym-DFS (up to 30 min budget). Record states generated, distinct states, max depth, and whether the state space was exhausted.
   - If a violation is found (exit code `12`): save the counterexample log under `spec/output/`, verify every step against implementation `file:line`, and re-run with `-C` (or after disabling only the confirmed property) to find remaining bugs in the same config.
   - If exhaustive checking did not finish within budget, run multi-threaded simulation (`-S -n 1000000 -p 200`) on the same config. Do NOT shrink fault bounds to force exhaustion.
2. **Liveness configs (`MC_hunt_*_live`) next** (at most ~30% of bug-hunting budget):
   - Run exhaustive check (no `-S`).
   - Verify the output does NOT print `Warning: Liveness property ... premise was never reached (vacuously true)` — a vacuous pass does not verify liveness!
   - If a lasso counterexample (`Error: Temporal properties were violated`) is found, inspect whether every fairness assumption matches the implementation's real guarantees (Case B `[fix-fairness]` vs Case C real liveness bug).
3. **Write `spec/bug-report.md` and `spec/findings.json`**:
   - Follow the exact `findings.json` v2 format (`schema_version`, `system`, `generated_by: "stateright-validation-workflow"`, `workflow_complete`, `findings` array with saved counterexample paths under `.specular-output/`).
   - Emit `"findings": []` if no bugs were found, and document state-space coverage and diameter per config in `spec/bug-report.md`.
   - Set `workflow_complete: true` only after all required checks on the current model are done.
   - Ensure `cargo check --manifest-path spec/Cargo.toml` passes before requesting confirmation.
