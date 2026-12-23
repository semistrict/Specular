## Output

Write each stage's outputs to the same paths, in the same formats, as the separate Specular phases. Specular, the confirmation agents, and later runs read them there. Every output below is required. `request_bug_confirmation` checks them and returns any problem instead of requesting confirmation, and Specular checks them again before it starts confirmation: each file must be non-empty, `{{spec_dir}}/Cargo.toml` must pass `cargo check`, and `findings.json` must follow the validation skill's findings format with every counterexample saved under `{{work_dir}}`. Traces are required whenever the harness can run; if it cannot, explain why in `{{spec_dir}}/bug-report.md`, and Specular records in the summary that trace validation did not run.

Code analysis:
- `{{work_dir}}/modeling-brief.md` — The primary deliverable (input to spec generation and confirmation)
- `{{work_dir}}/analysis-report.md` — Detailed audit trail of all findings

Spec generation (create Rust crate in `{{spec_dir}}/` depending on `specular_stateright` at `{{runtime_crate}}`):
- `{{spec_dir}}/Cargo.toml` — Crate manifest
- `{{spec_dir}}/src/base.rs` — Base Stateright specification
- `{{spec_dir}}/src/mc.rs` — Model checking wrapper and named configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`)
- `{{spec_dir}}/src/trace.rs` — Trace validation adapter with `validate_post_state`
- `{{spec_dir}}/src/main.rs` — `SpecApp` CLI entrypoint
- `{{spec_dir}}/brief-coverage.md` — Coverage audit mapping brief §2/§5/§6.1 to hunt configs and invariants
- `{{spec_dir}}/instrumentation-spec.md` — Instrumentation mapping

Harness generation (harness files in `{{work_dir}}/harness/`, traces in `{{work_dir}}/traces/`):
- `{{work_dir}}/harness/src/` — Trace emission module + test scenarios
- `{{work_dir}}/harness/apply.sh` — Apply instrumentation to artifact
- `{{work_dir}}/harness/run.sh` — One-command build + run + collect traces
- `{{work_dir}}/harness/INSTRUMENTATION.md` — Guide for adjusting the instrumentation during validation
- `{{work_dir}}/harness/trace-coverage.md` — Which model actions real executions cover, action by action
- `{{work_dir}}/traces/*.ndjson` — Trace files from test runs

Validation: every artifact the validation skill requires, including `{{spec_dir}}/changelog.md`, `{{spec_dir}}/bug-report.md`, and `{{spec_dir}}/findings.json`.
