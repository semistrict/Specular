The Output section below is this session's contract. Its required outputs must exist and be valid when you request confirmation. The other files the skills describe are recommendations: write them when they help you or a later reader, for example to keep working state across compaction or to record why the model looks as it does. Only the set of files is relaxed; the skills' steps and depth are not.

## Output

Write each output to the path below, in the format its stage's skill describes. Specular, the confirmation agents, and later runs read them there.

### Required

`request_bug_confirmation` checks these and returns any problem instead of requesting confirmation, and Specular checks them again before it starts confirmation: each file must be non-empty, `{{spec_dir}}/Cargo.toml` must pass `cargo check`, and `findings.json` must follow the validation skill's findings format with every counterexample saved under `{{work_dir}}`.

- `{{work_dir}}/modeling-brief.md` — Modeling brief, including the code-review Scenarios that confirmation reads
- `{{spec_dir}}/Cargo.toml` — Stateright spec crate manifest depending on `specular_stateright` at `{{runtime_crate}}`
- `{{spec_dir}}/src/base.rs` — Base Stateright specification (state, actions, invariants, fairness)
- `{{spec_dir}}/src/mc.rs` — Model checking wrapper with bounded fault injection and named configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`)
- `{{spec_dir}}/src/trace.rs` — Trace validation adapter (Category A or B) implementing `validate_post_state`
- `{{spec_dir}}/src/main.rs` — `SpecApp` CLI entrypoint registering MC, liveness, and trace configs
- `{{work_dir}}/harness/run.sh` — One-command build + run + collect traces
- `{{work_dir}}/traces/*.ndjson` — Trace files from test runs. Required whenever the harness can run; if it cannot, explain why in `bug-report.md`, and Specular records in the summary that trace validation did not run
- `{{spec_dir}}/bug-report.md` — Bug hunting results, also when no bug was found
- `{{spec_dir}}/findings.json` — Machine-readable mirror of the bug report (`"findings": []` when there is none)

### Recommended

Specular does not require these. Write them when they are useful, at the paths the skills use:

- `{{work_dir}}/analysis-report.md` — Detailed audit trail of the analysis
- `{{spec_dir}}/brief-coverage.md` — Coverage audit mapping the brief to hunt configs and invariants
- `{{spec_dir}}/instrumentation-spec.md` — Instrumentation mapping
- `{{work_dir}}/harness/src/` and `{{work_dir}}/harness/apply.sh` — The harness layout the skill describes behind `run.sh`
- `{{work_dir}}/harness/INSTRUMENTATION.md` — Guide for adjusting the instrumentation
- `{{work_dir}}/harness/trace-coverage.md` — Which model actions real executions cover, action by action
- `{{spec_dir}}/changelog.md` — Record of model fixes across validation rounds
