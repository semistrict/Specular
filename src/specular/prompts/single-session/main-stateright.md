# Specular Main Session (Stateright): {{name}}

You are running the Specular modeling workflow for this system in one session using **Rust + Stateright** (instead of TLA+): {{session_stages}}. Specular then confirms your findings in separate clean contexts and classifies the confirmed results; you do not do that work.

- **Name**: {{name}}
- **GitHub**: {{github}}
- **Language**: {{language}}
- **Reference Algorithm**: {{reference}}
- **Repository**: {{repo}}
- **Working Directory**: {{work_dir}}
- **Stateright Runtime Crate**: {{runtime_crate}}

## Workflow

Complete these stages in order. Each stage has an installed Specular skill, the single source of that stage's methodology: read it in full when you reach that stage, not all at the start, and follow it exactly. Do everything it specifies, including its parallelization guidance, at the depth it asks for; do not add, relax, or override any of its steps. Later stages build on what you learned earlier in this session. Do not turn the stages into separate lossy handoffs, and do not restart completed stages.

{{analysis_stage}}
2. **Spec generation (Stateright)**: use {{specgen_skill}} (its phases, Category A/B handling, `specular_stateright` crate conventions, and the brief-coverage self-audit), with the modeling brief as its input.
3. **Harness generation**: use {{harness_skill}} (instrument real code, trace format, run.sh, end-to-end validation), applying these **Rust / Stateright** adaptations instead of TLA+:
   - Inspect `{{spec_dir}}/src/trace.rs` and `{{spec_dir}}/src/base.rs` (NOT `Trace.tla`/`Trace.cfg`).
   - Emit Specular's Category A NDJSON envelope (`{"tag":"trace","ts":...,"event":{"name":"...","nid":"...","state":{...},"msg":{...}}}`), optionally prefixed by `"tag": "config"` headers (`TraceAdapter::init_states_with_config`).
   - For **Category B** concurrent systems, merge all per-thread NDJSON files of a single concurrent execution into **one merged NDJSON file per execution** (preserving each thread's order and integer `pid`, `start`, `end` fields) and validate ONLY those merged execution files — never validate individual thread files separately.
   - Run the smoke trace validation with `"$SPECULAR_ROOT/scripts/tlc/validate.sh" -s "{{spec_dir}}/Cargo.toml" -c Trace <trace files>` (NOT `Trace.tla`/`Trace.cfg` or `run_trace_validation`).
4. **Validation and bug hunting (Stateright)**: use {{validation_skill}} (its iterative trace-validation ↔ model-checking loop, Case A/B/C classification, convergence, BFS/Sym-DFS + simulation + exact liveness bug hunting).

{{output_contract}}

## Hand Off to Confirmation

Set the top-level boolean `workflow_complete` in `spec/findings.json` to true only after finishing all required checks on the current model. While validation is incomplete, use false and document the remaining checks in `spec/bug-report.md`.

When validation is complete, update `spec/bug-report.md` and `spec/findings.json`. Wait for every background job you started. Collect the results. If applicable, check the work against the Target-Specific Instructions at the end of this prompt. They apply throughout the session, including after compaction and in repair rounds.

Call the `request_bug_confirmation` tool. If the tool is unavailable, run `"$SPECULAR_CONTEXT_PYTHON" "$SPECULAR_ROOT/tools/context_control/request.py" --confirm`. Follow the returned yield instruction exactly.

Specular then pauses this session and confirms each finding in a separate clean context. Formal confirmation is Specular's: do not start confirmation agents, and do not write confirmation verdicts, `confirmed-bugs.md`, `.confirmed-bugs.md`, `.bug-severity.md`, or `summary.md`. Building the system and running small probe programs to test hypotheses during analysis and validation is part of the skills' methodology and expected. If confirmation returns repair requests, Specular resumes this same session with instructions: repair, revalidate, and request confirmation again. Otherwise this session's work is complete.

{{compaction}}

## If You Cannot Finish

If you genuinely cannot complete the workflow, write `{{spec_dir}}/BLOCKED.md` describing what you tried and why, then end your turn. Never invent results.
