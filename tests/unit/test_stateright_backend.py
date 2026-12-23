"""Unit and end-to-end integration tests for the Rust/Stateright backend."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from specular import (
    ci_init,
    model_backend,
    output_contract,
    output_index,
    phaselib,
    pipelinelib,
    runtime,
    single_session,
    tlc_tasks,
)
from specular.ci_identity import check_key
from specular.ci_workflow import CIPipeline

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_CRATE = REPO_ROOT / "tools/specular_stateright"
RUN_MODEL_CHECK = REPO_ROOT / "scripts/tlc/run_model_check.sh"
VALIDATE_SCRIPT = REPO_ROOT / "scripts/tlc/validate.sh"
PARSE_TLC_LOG = REPO_ROOT / "scripts/tlc/parse_tlc_log.py"

TOY_CARGO_TOML = """\
[package]
name = "toy_sr_spec"
version = "0.1.0"
edition = "2021"

[dependencies]
serde = { version = "1", features = ["derive"] }
serde_json = "1"
specular_stateright = { path = "__RUNTIME_CRATE__" }
stateright = "0.31"
"""

TOY_BASE_RS = """\
use serde::Serialize;
use stateright::{Model, Property, Representative};

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize)]
pub struct State {
    pub count: u8,
    pub flagged: bool,
}

impl Representative for State {
    fn representative(&self) -> Self {
        self.clone()
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Action {
    Step,
    Flag,
}

#[derive(Clone)]
pub struct ToyModel {
    pub max_count: u8,
    pub allow_flag: bool,
}

impl Model for ToyModel {
    type State = State;
    type Action = Action;

    fn init_states(&self) -> Vec<Self::State> {
        vec![State { count: 0, flagged: false }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        if state.count < self.max_count {
            actions.push(Action::Step);
        }
        if self.allow_flag && state.count >= 1 && !state.flagged {
            actions.push(Action::Flag);
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        let mut next = state.clone();
        match action {
            Action::Step => next.count += 1,
            Action::Flag => next.flagged = true,
        }
        Some(next)
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![Property::always("NeverFlagged", |_, s: &State| !s.flagged)]
    }
}
"""

TOY_MC_RS = """\
use specular_stateright::{Fairness, LivenessProperty};

use crate::base::{Action, State, ToyModel};

pub fn mc_pass() -> ToyModel {
    ToyModel { max_count: 2, allow_flag: false }
}

pub fn mc_hunt_bug() -> ToyModel {
    ToyModel { max_count: 2, allow_flag: true }
}

pub fn mc_hunt_live() -> (ToyModel, Fairness<State, Action>, Vec<LivenessProperty<State>>) {
    let model = ToyModel { max_count: 2, allow_flag: false };
    let fairness = Fairness::new();
    let props = vec![LivenessProperty::new(
        "EventuallyMax",
        |s: &State| s.count == 0,
        |s: &State| s.count == 2,
    )];
    (model, fairness, props)
}
"""

TOY_TRACE_RS = """\
use specular_stateright::{TraceAdapter, TraceEvent};

use crate::base::State;

pub struct ToyTrace;

impl TraceAdapter for ToyTrace {
    type State = State;

    fn init_states(&self, _events: &[TraceEvent]) -> Vec<Self::State> {
        vec![State { count: 0, flagged: false }]
    }

    fn step_event(&self, state: &Self::State, event: &TraceEvent) -> Vec<(String, Self::State)> {
        match event.event_name() {
            Some("Step") => vec![(
                "Step".to_string(),
                State { count: state.count + 1, flagged: state.flagged },
            )],
            _ => Vec::new(),
        }
    }

    fn validate_post_state(&self, state: &Self::State, event: &TraceEvent) -> Result<(), String> {
        if let Some(expected) = event.state_obj().get("count").and_then(|v| v.as_u64()) {
            if u64::from(state.count) != expected {
                return Err(format!("count: expected {expected}, got {}", state.count));
            }
        }
        Ok(())
    }
}
"""

TOY_MAIN_RS = """\
mod base;
mod mc;
mod trace;

use std::process::ExitCode;

use specular_stateright::SpecApp;

fn main() -> ExitCode {
    SpecApp::new("toy")
        .add_sym_model("MC", "passing safety model", mc::mc_pass)
        .add_model("MC_hunt_bug", "buggy safety model", mc::mc_hunt_bug)
        .add_liveness("MC_hunt_live", "stuttering liveness violation", mc::mc_hunt_live)
        .add_trace("Trace", "toy Category A trace", || trace::ToyTrace)
        .run_from_env()
}
"""


def write_toy_stateright_spec(work: Path, *, broken: bool = False) -> Path:
    spec_dir = work / "spec"
    src_dir = spec_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "Cargo.toml").write_text(
        TOY_CARGO_TOML.replace("__RUNTIME_CRATE__", str(RUNTIME_CRATE)),
        encoding="utf-8",
    )
    (src_dir / "base.rs").write_text(
        "pub fn broken( { }\n" if broken else TOY_BASE_RS,
        encoding="utf-8",
    )
    (src_dir / "mc.rs").write_text(TOY_MC_RS, encoding="utf-8")
    (src_dir / "trace.rs").write_text(TOY_TRACE_RS, encoding="utf-8")
    (src_dir / "main.rs").write_text(TOY_MAIN_RS, encoding="utf-8")
    return spec_dir


def write_full_stateright_handoff(work: Path, *, broken: bool = False) -> None:
    write_toy_stateright_spec(work, broken=broken)
    (work / "modeling-brief.md").write_text("# Brief\n", encoding="utf-8")
    (work / "harness").mkdir(parents=True, exist_ok=True)
    (work / "harness/run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (work / "spec/bug-report.md").write_text("# Report\nNo bugs.\n", encoding="utf-8")
    (work / "spec/findings.json").write_text(
        json.dumps({"workflow_complete": True, "findings": []}),
        encoding="utf-8",
    )
    (work / "traces").mkdir(parents=True, exist_ok=True)
    (work / "traces/basic.ndjson").write_text(
        '{"event":"Step","state":{"count":1}}\n',
        encoding="utf-8",
    )


def test_stateright_registered_as_checker_and_skips_java_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "stateright" in pipelinelib.CHECKERS
    assert runtime.components({"spec_generation"}, checker="stateright") == frozenset()
    assert runtime.components({"main"}, checker="stateright") == frozenset({"context_control", "tlc_tools"})

    # Fake cargo & rustc so this unit test needs no real toolchain.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cargo = bindir / "cargo"
    rustc = bindir / "rustc"
    cargo.write_text("#!/bin/sh\necho 'cargo 1.99.0 (fake)'\n")
    rustc.write_text("#!/bin/sh\necho 'rustc 1.99.0 (fake)'\n")
    cargo.chmod(0o755)
    rustc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    monkeypatch.delenv("SPECULAR_CARGO_BIN", raising=False)
    monkeypatch.delenv("RUSTC", raising=False)

    resolved = runtime.native_checker("stateright")
    assert resolved == cargo.resolve() or resolved == cargo
    env = runtime.native_checker_env("stateright", resolved)
    assert Path(env["RUSTC"]).name == "rustc"
    version = runtime.checker_version(resolved, env=env)
    assert version is not None and version.startswith(
        "cargo 1.99.0 (fake) / rustc 1.99.0 (fake) / specular_stateright:"
    )

    p = CIPipeline()
    assert p.parse_args(["--incremental", f"--ci-dir={tmp_path}", "--checker=stateright", "--model=test"]) is None
    assert p.checker == "stateright"
    assert check_key(p, "") is not None
    assert p.checker_version == version


def test_model_backend_and_phase_prompts_switch_for_stateright(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")
    assert model_backend.is_stateright()
    assert model_backend.formalism() == "stateright"
    assert model_backend.skills_for().spec_generation == "stateright-spec-generation"
    assert model_backend.skills_for().validation_workflow == "stateright-validation-workflow"

    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = tmp_path / "run"
    ws = phaselib.Workspace(["demo|o/r|Rust|Raft"], artifact=str(repo), run_dir=run_dir)
    work = ws.work_dir("demo")
    work.mkdir(parents=True)
    (work / "modeling-brief.md").write_text("# Brief\n")

    specgen_prompt = phaselib.SpecGenerationPhase().build_prompt(ws, "demo")
    assert "stateright-spec-generation" in specgen_prompt
    assert "Cargo.toml" in specgen_prompt
    assert "src/base.rs" in specgen_prompt

    write_toy_stateright_spec(work)
    (work / "spec/instrumentation-spec.md").write_text("# Map\n")

    assert phaselib.HarnessGenerationPhase().check(ws, ["demo"]) is True
    assert phaselib.SpecValidationPhase().check(ws, ["demo"]) is True
    val_prompt = phaselib.SpecValidationPhase().build_prompt(ws, "demo")
    assert "stateright-validation-workflow" in val_prompt
    assert "src/mc.rs" in val_prompt

    ws_repair = phaselib.Workspace(["demo"], artifact=str(repo), run_dir=run_dir, opts={"repair": True})
    repair_prompt = phaselib.SpecValidationPhase().build_prompt(ws_repair, "demo")
    assert "stateright-validation-workflow" in repair_prompt

    main_prompt = single_session.SingleSessionPhase()._main_prompt(ws, "demo|o/r|Rust|Raft")
    assert "stateright-spec-generation" in main_prompt
    assert "stateright-validation-workflow" in main_prompt
    assert "cargo check" in main_prompt


def test_ci_init_and_output_index_support_stateright_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPECULAR_TLC_BACKEND", raising=False)
    run_dir = tmp_path / "run"
    work = run_dir / "demo/.specular-output"
    write_full_stateright_handoff(work)
    (work / "spec/instrumentation-spec.md").write_text("# Map\n")
    inputs_dir = run_dir / "ci-init/inputs/abc"
    inputs_dir.mkdir(parents=True)

    registered = ci_init.register_baseline(
        run_dir,
        work,
        target="demo",
        invocation="inv1",
        inputs_dir=inputs_dir,
        source={"commit": "deadbeef"},
        pipeline_exit_code=0,
    )
    assert registered is not None
    record = json.loads(registered.read_text())
    assert record["missing_artifacts"] == []
    assert "spec/Cargo.toml" in record["files_sha256"]
    assert "spec/src/base.rs" in record["files_sha256"]

    rendered = output_index.render_target_index("demo", work)
    assert "Stateright models:" in rendered
    assert "Cargo.toml" in rendered
    assert "src/base.rs" in rendered


def test_tlc_tasks_accepts_stateright_config_name_and_forwards_rust_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    spec_dir = write_toy_stateright_spec(work)
    monkeypatch.setenv("SPECULAR_WORK_DIR", str(work))
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")

    # Reject path traversal as config name even in stateright mode.
    with pytest.raises(ValueError, match="Stateright config"):
        asyncio.run(tlc_tasks.start_tlc(str(spec_dir), "Cargo.toml", "../escape"))

    # Verify prepare_environment includes CARGO_TARGET_DIR when stateright is active.
    fake_root = tmp_path / "root"
    py = fake_root / "tools/tlc_tools/.venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "SPECULAR_WORK_DIR": str(work),
        "SPECULAR_TLC_BACKEND": "stateright",
        "CARGO_TARGET_DIR": "/tmp/custom-target",
        "RUSTC": "/usr/bin/rustc",
    }
    tlc_tasks.prepare_environment(env, work / "main.log", root=fake_root)
    cfg = json.loads(Path(env["SPECULAR_TLC_TOOL_CONFIG"]).read_text())
    tool_env = cfg["mcpServers"]["specular_tlc"]["env"]
    assert tool_env["CARGO_TARGET_DIR"] == "/tmp/custom-target"
    assert tool_env["RUSTC"] == "/usr/bin/rustc"


@pytest.mark.skipif(shutil.which("cargo") is None or shutil.which("rustc") is None, reason="Rust toolchain required")
def test_stateright_end_to_end_contract_model_check_simulation_liveness_and_trace_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    write_full_stateright_handoff(work)

    # Share target dir with runtime crate to keep compilation fast.
    shared_target = str(RUNTIME_CRATE / "target")
    monkeypatch.setenv("CARGO_TARGET_DIR", shared_target)
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")

    # 1. Output contract checks Stateright required files + runs real `cargo check`.
    assert output_contract.handoff_problems(work, strict=False, checker="stateright") == []

    # Broken Rust code is caught by `cargo check` in output_contract.
    broken_work = tmp_path / "broken"
    write_full_stateright_handoff(broken_work, broken=True)
    problems = output_contract.handoff_problems(broken_work, strict=False, checker="stateright")
    assert len(problems) == 1
    assert "fails `cargo check`" in problems[0]

    # 2. Build a PATH without java to prove Stateright never touches JVM/JARs.
    cargo_dir = str(Path(shutil.which("cargo") or "").parent)
    rustc_dir = str(Path(shutil.which("rustc") or "").parent)
    py_dir = str(Path(sys.executable).parent)
    env = os.environ.copy()
    env.update(
        {
            "PATH": os.pathsep.join([cargo_dir, rustc_dir, py_dir, "/usr/bin", "/bin"]),
            "SPECULAR_ROOT": str(REPO_ROOT),
            "SPECULAR_PYTHON": sys.executable,
            "SPECULAR_TLC_BACKEND": "stateright",
            "SPECULAR_TLC_MEMORY_LIMIT": "4G",
            "SPECULAR_TLC_RESOURCE_DIR": str(tmp_path / "resources"),
            "SPECULAR_TLC_SCOPE": str(tmp_path / "scope"),
            "CARGO_TARGET_DIR": shared_target,
        }
    )
    spec_dir = work / "spec"

    # 3. Model check passing config (MC) -> exit 0.
    mc_pass = subprocess.run(
        ["bash", str(RUN_MODEL_CHECK), "-s", "Cargo.toml", "-c", "MC", "-w", "1", "-t", "5", "-o", "mc_pass.log"],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert mc_pass.returncode == 0, mc_pass.stdout + mc_pass.stderr
    assert "No error has been found." in (spec_dir / "mc_pass.log").read_text()

    # 4. Model check buggy config (MC_hunt_bug) with -j -> exit 12 + JSON dump + parse_tlc_log compatibility.
    trace_json = spec_dir / "bug.trace.json"
    mc_bug = subprocess.run(
        [
            "bash",
            str(RUN_MODEL_CHECK),
            "-s",
            "Cargo.toml",
            "-c",
            "MC_hunt_bug",
            "-w",
            "1",
            "-t",
            "5",
            "-j",
            str(trace_json),
            "-o",
            "mc_bug.log",
        ],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert mc_bug.returncode == 12, mc_bug.stdout + mc_bug.stderr
    assert "Invariant NeverFlagged is violated." in (spec_dir / "mc_bug.log").read_text()
    dumped = json.loads(trace_json.read_text())
    assert dumped["property"] == "NeverFlagged"
    assert len(dumped["states"]) >= 3

    parsed_log = subprocess.run(
        [sys.executable, str(PARSE_TLC_LOG), str(spec_dir / "mc_bug.log")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert parsed_log.returncode == 0, parsed_log.stderr
    assert "State 1:" in parsed_log.stdout
    assert "flagged" in parsed_log.stdout

    # 5. Simulation mode (-S) catches the bug -> exit 12.
    sim_bug = subprocess.run(
        [
            "bash",
            str(RUN_MODEL_CHECK),
            "-s",
            "Cargo.toml",
            "-c",
            "MC_hunt_bug",
            "-S",
            "-n",
            "100",
            "-p",
            "10",
            "-w",
            "2",
            "-t",
            "5",
            "-o",
            "sim_bug.log",
        ],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert sim_bug.returncode == 12, sim_bug.stdout + sim_bug.stderr

    # 6. Liveness config (MC_hunt_live) reports lasso violation -> exit 12.
    live_bug = subprocess.run(
        [
            "bash",
            str(RUN_MODEL_CHECK),
            "-s",
            "Cargo.toml",
            "-c",
            "MC_hunt_live",
            "-w",
            "1",
            "-t",
            "5",
            "-o",
            "live_bug.log",
        ],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert live_bug.returncode == 12, live_bug.stdout + live_bug.stderr
    assert "Temporal properties were violated (EventuallyMax)" in (spec_dir / "live_bug.log").read_text()

    # 7. Parallel trace validation via validate.sh (pass + fail) without Java/JARs.
    pass_trace = work / "traces/pass.ndjson"
    pass_trace.write_text(
        '{"event":"Step","state":{"count":1}}\n{"event":"Step","state":{"count":2}}\n',
        encoding="utf-8",
    )
    val_pass = subprocess.run(
        ["bash", str(VALIDATE_SCRIPT), "-p", "2", "-s", str(spec_dir / "Cargo.toml"), "-c", "Trace", str(pass_trace)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert val_pass.returncode == 0, val_pass.stdout + val_pass.stderr
    assert "1 of 1 trace(s) passed" in val_pass.stdout

    fail_trace = work / "traces/fail.ndjson"
    fail_trace.write_text('{"event":"Step","state":{"count":99}}\n', encoding="utf-8")
    val_fail = subprocess.run(
        ["bash", str(VALIDATE_SCRIPT), "-p", "1", "-s", str(spec_dir / "Cargo.toml"), "-c", "Trace", str(fail_trace)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert val_fail.returncode == 1, val_fail.stdout + val_fail.stderr
    assert "0 of 1 trace(s) passed" in val_fail.stdout


def test_review_regressions_context_preflight_ci_confirmation_byom_and_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib
    from unittest.mock import patch

    from specular import ci_identity, ci_phase, confirmlib, context_control

    # #6742: context_control.mcp_config forwards Stateright backend & toolchain env for main,
    # and output_contract auto-detects Stateright from work when SPECULAR_TLC_BACKEND is unset.
    cfg = context_control.mcp_config(
        Path("/usr/bin/python3"),
        Path("/srv/mcp.py"),
        {
            context_control.REQUEST_ENV: "/tmp/req.json",
            context_control.TOKEN_ENV: "tok",
            "SPECULAR_WORK_DIR": str(tmp_path),
            "SPECULAR_PHASE": "main",
            "SPECULAR_TLC_BACKEND": "stateright",
            "CARGO_TARGET_DIR": "/tmp/target",
        },
    )
    mcp_env = cfg["mcpServers"]["specular_context"]["env"]
    assert mcp_env["SPECULAR_TLC_BACKEND"] == "stateright"
    assert mcp_env["CARGO_TARGET_DIR"] == "/tmp/target"

    work_auto = tmp_path / "auto-work"
    write_full_stateright_handoff(work_auto)
    monkeypatch.delenv("SPECULAR_TLC_BACKEND", raising=False)
    assert output_contract.handoff_problems(work_auto, strict=False, sany_optional=True) == []

    # #6743 & #6744: preflight_requirements for Stateright-only queue needs no Java.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("git", "cargo", "rustc", "claude"):
        exe = bindir / tool
        exe.write_text("#!/bin/sh\necho 'ok 1.0'\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    with (
        contextlib.ExitStack() as stack,
        patch.object(runtime, "check_java", side_effect=AssertionError("Java must not be checked")),
        patch.object(runtime.Runtime, "inspect", return_value={}),
    ):
        runtime.preflight(
            stack,
            {"spec_generation"},
            {"claude-code"},
            interactive=False,
            requirements=[({"spec_generation"}, {"claude-code"}, "stateright")],
        )

    # #6746: checker_version includes specular_stateright content hash, and method_digest hashes Rust crate.
    ver = runtime.checker_version(bindir / "cargo", env={"RUSTC": str(bindir / "rustc")})
    assert ver is not None and "specular_stateright:" in ver
    assert ci_identity.method_digest()

    # #6747: confirmlib._spec_identity hashes Rust sources and Cargo.toml, excluding target/.
    ws = phaselib.Workspace(["demo"], artifact=str(tmp_path), run_dir=tmp_path / "run")
    confirm_work = ws.work_dir("demo")
    write_toy_stateright_spec(confirm_work)
    (confirm_work / "spec/target/release").mkdir(parents=True)
    (confirm_work / "spec/target/release/ignored.rs").write_text("// build artifact\n")
    confirm_cfg = confirmlib.ConfirmConfig(
        name="demo",
        ws=ws,
        adapter=Path("/bin/true"),
        repo_dir=str(tmp_path),
        dry_run=True,
    )
    finding = confirmlib.Finding(data={"id": "MC-1"}, fdir=confirm_work / "confirmation/MC-1")
    ident1 = confirmlib._spec_identity(confirm_cfg, finding)
    assert "spec/Cargo.toml" in ident1 and "spec/src/mc.rs" in ident1
    assert not any("target" in k for k in ident1)
    (confirm_work / "spec/src/mc.rs").write_text(TOY_MC_RS + "\n// edited\n")
    ident2 = confirmlib._spec_identity(confirm_cfg, finding)
    assert ident1["spec/src/mc.rs"] != ident2["spec/src/mc.rs"]

    # #6745: incremental prompt routes Rust baselines to Stateright override instructions.
    inc_run = tmp_path / "inc-run"
    old_model = tmp_path / "old-model"
    write_toy_stateright_spec(old_model)
    inc_run.mkdir()
    (inc_run / "ci-input.json").write_text(
        json.dumps({"old_source": str(tmp_path), "old_model": str(old_model), "ci_result": True})
    )
    inc_ws = phaselib.Workspace(["demo"], artifact=str(tmp_path), run_dir=inc_run)
    inc_prompt = ci_phase.IncrementalPhase().build_prompt(inc_ws, "demo")
    assert "Rust / Stateright Formalism Override" in inc_prompt
    assert "stateright-spec-generation" in inc_prompt

    # #6754 & #6740: BYOM + Stateright prompts route to Stateright spec-gen and trace validation.
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")
    monkeypatch.setenv("SPECULAR_BYOM_PATH", str(old_model))
    byom_spec = phaselib.SpecGenerationPhase().build_prompt(inc_ws, "demo")
    assert "stateright-spec-generation" in byom_spec
    assert "Cargo.toml" in byom_spec
    byom_harness = phaselib.HarnessGenerationPhase().build_prompt(inc_ws, "demo")
    assert "validate.sh -s" in byom_harness and "Cargo.toml" in byom_harness


@pytest.mark.skipif(shutil.which("cargo") is None or shutil.which("rustc") is None, reason="Rust toolchain required")
def test_stateright_workspace_member_binary_discovery(tmp_path: Path) -> None:
    """#6748: Cargo workspace member compiles into <workspace>/target/release, not <member>/target/release."""
    ws_root = tmp_path / "ws"
    member_work = ws_root / "member"
    spec_dir = write_toy_stateright_spec(member_work)
    (ws_root / "Cargo.toml").write_text('[workspace]\nmembers = ["member/spec"]\nresolver = "2"\n', encoding="utf-8")
    trace = member_work / "traces/env.ndjson"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text(
        '{"tag":"trace","ts":1,"event":{"name":"Step","state":{"count":1}}}\n',
        encoding="utf-8",
    )

    cargo_dir = str(Path(shutil.which("cargo") or "").parent)
    rustc_dir = str(Path(shutil.which("rustc") or "").parent)
    py_dir = str(Path(sys.executable).parent)
    env = os.environ.copy()
    env.pop("CARGO_TARGET_DIR", None)  # Force workspace target/ resolution!
    env.update(
        {
            "PATH": os.pathsep.join([cargo_dir, rustc_dir, py_dir, "/usr/bin", "/bin"]),
            "SPECULAR_ROOT": str(REPO_ROOT),
            "SPECULAR_PYTHON": sys.executable,
            "SPECULAR_TLC_BACKEND": "stateright",
            "SPECULAR_TLC_MEMORY_LIMIT": "4G",
            "SPECULAR_TLC_RESOURCE_DIR": str(tmp_path / "resources"),
            "SPECULAR_TLC_SCOPE": str(tmp_path / "scope"),
        }
    )

    mc = subprocess.run(
        ["bash", str(RUN_MODEL_CHECK), "-s", "Cargo.toml", "-c", "MC", "-w", "1", "-t", "5", "-o", "ws_mc.log"],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert mc.returncode == 0, mc.stdout + mc.stderr
    assert not (spec_dir / "target").exists(), "workspace member should build into workspace target/"

    val = subprocess.run(
        ["bash", str(VALIDATE_SCRIPT), "-p", "1", "-s", str(spec_dir / "Cargo.toml"), "-c", "Trace", str(trace)],
        cwd=member_work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert val.returncode == 0, val.stdout + val.stderr
    assert "1 of 1 trace(s) passed" in val.stdout


def test_round2_review_regressions_prompts_ci_formalism_registrations_and_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for review #1645: #6755, #6759, #6760, #6761, #6762, #6769."""
    from unittest.mock import patch

    from specular import ci_phase, registrations
    from specular.ci_store import CIError, CIStore

    repo = tmp_path / "repo"
    repo.mkdir()
    run_dir = tmp_path / "run"
    ws = phaselib.Workspace(["demo|o/r|Rust|Raft"], artifact=str(repo), run_dir=run_dir)
    work = ws.work_dir("demo")
    work.mkdir(parents=True)
    (work / "modeling-brief.md").write_text("# Brief\n", encoding="utf-8")
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")

    # #6755 & #6762: main-stateright.md and HarnessGenerationPhase (normal + BYOM) describe
    # Stateright trace harness and Category B merged-NDJSON-per-execution contract.
    main_prompt = single_session.SingleSessionPhase()._main_prompt(ws, "demo|o/r|Rust|Raft")
    assert "src/trace.rs" in main_prompt
    assert "one merged NDJSON file per execution" in main_prompt
    assert "validate.sh" in main_prompt and "Cargo.toml" in main_prompt

    harness_prompt = phaselib.HarnessGenerationPhase().build_prompt(ws, "demo")
    assert "one merged NDJSON file per execution" in harness_prompt
    assert "validate.sh -s" in harness_prompt

    byom_src = tmp_path / "byom"
    write_toy_stateright_spec(byom_src)
    monkeypatch.setenv("SPECULAR_BYOM_PATH", str(byom_src))
    byom_harness_prompt = phaselib.HarnessGenerationPhase().build_prompt(ws, "demo")
    assert "one merged NDJSON file per execution" in byom_harness_prompt
    monkeypatch.delenv("SPECULAR_BYOM_PATH", raising=False)

    # #6761: HarnessGenerationPhase.check, SpecGenerationPhase.finalize_outputs,
    # SpecValidationPhase.finalize_outputs, and CIStore.publish enforce all 5 Stateright files + cargo check.
    write_toy_stateright_spec(work)
    (work / "spec/instrumentation-spec.md").write_text("# Map\n", encoding="utf-8")
    (work / "spec/findings.json").write_text(json.dumps({"workflow_complete": True, "findings": []}), encoding="utf-8")
    (work / "spec/src/mc.rs").unlink()
    assert phaselib.HarnessGenerationPhase().check(ws, ["demo"]) is False
    assert phaselib.SpecGenerationPhase().finalize_outputs(ws, ["demo"], adapter=Path("/bin/true"), dry_run=False) == [
        ("demo", 1)
    ]
    assert phaselib.SpecValidationPhase().finalize_outputs(ws, ["demo"], adapter=Path("/bin/true"), dry_run=False) == [
        ("demo", 1)
    ]

    # #6759: CIPipeline.sync_baseline_formalism inherits baseline formalism when --checker is omitted
    # (even if ambient SPECULAR_TLC_BACKEND differs) and rejects cross-formalism mismatches.
    rust_base = tmp_path / "rust-base"
    write_toy_stateright_spec(rust_base)
    tla_base = tmp_path / "tla-base"
    (tla_base / "spec").mkdir(parents=True)
    (tla_base / "spec/base.tla").write_text("---- MODULE base ----\n====\n", encoding="utf-8")

    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "tlc")
    p_auto = CIPipeline()
    assert p_auto.parse_args(["--incremental", f"--ci-dir={tmp_path / 'ci1'}", "--model=test"]) is None
    assert p_auto.checker == "tlc"
    p_auto.sync_baseline_formalism(rust_base)
    assert p_auto.checker == "stateright"

    p_mismatch_tlc = CIPipeline()
    assert (
        p_mismatch_tlc.parse_args(["--incremental", f"--ci-dir={tmp_path / 'ci2'}", "--checker=tlc", "--model=test"])
        is None
    )
    with pytest.raises(CIError, match="Stateright"):
        p_mismatch_tlc.sync_baseline_formalism(rust_base)

    p_mismatch_sr = CIPipeline()
    assert (
        p_mismatch_sr.parse_args(
            ["--incremental", f"--ci-dir={tmp_path / 'ci3'}", "--checker=stateright", "--model=test"]
        )
        is None
    )
    with pytest.raises(CIError, match="TLA\\+"):
        p_mismatch_sr.sync_baseline_formalism(tla_base)

    # #6760: registrations.diagnose(..., include_tla_servers=False) skips TLA+ MCP server checks.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    with patch.object(registrations, "inspect_servers", return_value=True) as mock_inspect:
        assert registrations.diagnose(REPO_ROOT, repo, include_tla_servers=True) is True
        assert mock_inspect.called
    with patch.object(registrations, "inspect_servers", return_value=True) as mock_inspect:
        assert registrations.diagnose(REPO_ROOT, repo, include_tla_servers=False) is False
        assert not mock_inspect.called

    # #6769: IncrementalPhase.finalize_outputs catches CargoUnavailable cleanly (returns failure tuple, does not crash).
    inc_run = tmp_path / "inc-run-err"
    inc_run.mkdir()
    inc_ws = phaselib.Workspace(["demo"], artifact=str(repo), run_dir=inc_run)
    inc_work = inc_ws.work_dir("demo")
    write_toy_stateright_spec(inc_work)
    (inc_work / "harness").mkdir(parents=True, exist_ok=True)
    (inc_work / "harness/run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (inc_work / "spec/bug-report.md").write_text("# Report\n", encoding="utf-8")
    (inc_work / "spec/findings.json").write_text(json.dumps({"workflow_complete": True, "findings": []}))
    (inc_work / "traces").mkdir(parents=True, exist_ok=True)
    (inc_work / "traces/basic.ndjson").write_text('{"event":"Step","state":{"count":1}}\n')
    (inc_work / "modeling-brief.md").write_text("# Brief\n")
    (inc_run / "ci-input.json").write_text(
        json.dumps({"old_source": str(repo), "old_model": str(rust_base), "ci_result": True})
    )
    with patch.object(model_backend, "cargo_tools", side_effect=model_backend.CargoUnavailable("cargo missing")):
        assert ci_phase.IncrementalPhase().finalize_outputs(
            inc_ws, ["demo"], adapter=Path("/bin/true"), dry_run=False
        ) == [("demo", 1)]

    # #6761: CIStore.publish rejects Stateright workspace when cargo_tools raises CargoUnavailable.
    store = CIStore(tmp_path / "ci-store")
    store.root.mkdir(parents=True, exist_ok=True)
    with (
        patch.object(model_backend, "cargo_tools", side_effect=model_backend.CargoUnavailable("cargo missing")),
        pytest.raises(CIError, match="cargo missing"),
    ):
        store.publish(
            inc_run,
            inc_work,
            {"previous": None, "target": "demo", "artifact": str(repo), "source": "s", "source_commit": "abc"},
        )


@pytest.mark.skipif(shutil.which("cargo") is None or shutil.which("rustc") is None, reason="Rust toolchain required")
def test_stateright_default_run_toml_parsing_and_staged_binary_snapshot(tmp_path: Path) -> None:
    """#6758 & #6765: Cargo.toml default-run (single-quoted) with multiple [[bin]] targets builds and runs staged binary."""
    work = tmp_path / "multi_bin"
    spec_dir = write_toy_stateright_spec(work)
    # Replace Cargo.toml with two binaries and single-quoted default-run = 'verify'.
    (spec_dir / "Cargo.toml").write_text(
        f"""\
[package]
name = "multi_bin_spec"
version = "0.1.0"
edition = "2021"
default-run = 'verify'

[[bin]]
name = "wrong_bin"
path = "src/wrong.rs"

[[bin]]
name = "verify"
path = "src/main.rs"

[dependencies]
serde = {{ version = "1", features = ["derive"] }}
serde_json = "1"
specular_stateright = {{ path = "{RUNTIME_CRATE}" }}
stateright = "0.31"
""",
        encoding="utf-8",
    )
    (spec_dir / "src/wrong.rs").write_text('fn main() { panic!("wrong binary executed"); }\n', encoding="utf-8")

    shared_target = str(RUNTIME_CRATE / "target")
    cargo_dir = str(Path(shutil.which("cargo") or "").parent)
    rustc_dir = str(Path(shutil.which("rustc") or "").parent)
    py_dir = str(Path(sys.executable).parent)
    env = os.environ.copy()
    env.update(
        {
            "PATH": os.pathsep.join([cargo_dir, rustc_dir, py_dir, "/usr/bin", "/bin"]),
            "SPECULAR_ROOT": str(REPO_ROOT),
            "SPECULAR_PYTHON": sys.executable,
            "SPECULAR_TLC_BACKEND": "stateright",
            "SPECULAR_TLC_MEMORY_LIMIT": "4G",
            "SPECULAR_TLC_RESOURCE_DIR": str(tmp_path / "resources"),
            "SPECULAR_TLC_SCOPE": str(tmp_path / "scope"),
            "CARGO_TARGET_DIR": shared_target,
        }
    )

    mc = subprocess.run(
        ["bash", str(RUN_MODEL_CHECK), "-s", "Cargo.toml", "-c", "MC", "-w", "1", "-t", "5", "-o", "mc.log"],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert mc.returncode == 0, mc.stdout + mc.stderr
    assert "No error has been found." in (spec_dir / "mc.log").read_text()

    trace = work / "traces/t.ndjson"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text('{"event":"Step","state":{"count":1}}\n', encoding="utf-8")
    val = subprocess.run(
        ["bash", str(VALIDATE_SCRIPT), "-p", "1", "-s", str(spec_dir / "Cargo.toml"), "-c", "Trace", str(trace)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert val.returncode == 0, val.stdout + val.stderr
    assert "1 of 1 trace(s) passed" in val.stdout
    assert (Path(shared_target) / ".specular-stateright-build.lock").exists()


def test_round3_review_regressions_formalism_binding_toml_free_and_bash32_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for review #1647: #6774, #6775, #6776."""
    from specular.ci_store import CIError, CIStore

    # #6774: Selected SPECULAR_TLC_BACKEND=stateright wins over rogue spec/base.tla in phased gates.
    repo = tmp_path / "repo"
    repo.mkdir()
    ws = phaselib.Workspace(["demo"], artifact=str(repo), run_dir=tmp_path / "run")
    work = ws.work_dir("demo")
    (work / "spec").mkdir(parents=True)
    (work / "spec/base.tla").write_text("---- MODULE base ----\n====\n", encoding="utf-8")
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "stateright")
    assert model_backend.is_stateright(work=work) is True
    assert phaselib.SpecGenerationPhase().finalize_outputs(ws, ["demo"], adapter=Path("/bin/true"), dry_run=False) == [
        ("demo", 1)
    ]

    # #6774: Ambiguous legacy baseline (both Cargo.toml and base.tla, no recorded formalism) fails closed,
    # while a baseline with recorded formalism="stateright" resolves deterministically even if both files exist.
    mixed = tmp_path / "mixed"
    write_toy_stateright_spec(mixed)
    (mixed / "spec/base.tla").write_text("---- MODULE base ----\n====\n", encoding="utf-8")
    monkeypatch.delenv("SPECULAR_TLC_BACKEND", raising=False)
    p = CIPipeline()
    assert p.parse_args(["--incremental", f"--ci-dir={tmp_path / 'ci-ambig'}", "--model=test"]) is None
    with pytest.raises(CIError, match="ambiguous"):
        p.sync_baseline_formalism(mixed)
    p.sync_baseline_formalism({"model_path": str(mixed), "formalism": "stateright"})
    assert p.checker == "stateright"

    # #6774: CIStore.publish rejects ambiguous workspace when no formalism is given, and binds to explicit formalism.
    store = CIStore(tmp_path / "ci-store-mixed")
    store.root.mkdir(parents=True, exist_ok=True)
    (mixed / "harness").mkdir(parents=True, exist_ok=True)
    (mixed / "harness/run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    with pytest.raises(CIError, match="ambiguous"):
        store.publish(
            tmp_path / "run-mixed",
            mixed,
            {"previous": None, "target": "demo", "artifact": str(repo), "source": "s", "source_commit": "abc"},
        )

    # #6775: stateright.sh uses cargo metadata JSON instead of importing tomli/tomllib.
    backend_sh = (REPO_ROOT / "scripts/tlc/backends/stateright.sh").read_text(encoding="utf-8")
    assert "import tomli" not in backend_sh
    assert "import tomllib" not in backend_sh

    # #6776: Every "${MCP_SERVERS[@]}" expansion in setup.sh is guarded for macOS Bash 3.2 + set -u.
    setup_lines = (REPO_ROOT / "scripts/infra/setup.sh").read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(setup_lines):
        if '"${MCP_SERVERS[@]}"' in line:
            window = "\n".join(setup_lines[max(0, idx - 5) : idx])
            assert "${#MCP_SERVERS[@]}" in window, f"unguarded MCP_SERVERS expansion at setup.sh:{idx + 1}"


@pytest.mark.skipif(shutil.which("cargo") is None or shutil.which("rustc") is None, reason="Rust toolchain required")
def test_stateright_default_run_with_disabled_required_features_fails_closed(tmp_path: Path) -> None:
    """#6773: When Cargo skips default-run due to disabled required-features, never execute another helper bin."""
    work = tmp_path / "gated_bin"
    spec_dir = write_toy_stateright_spec(work)
    (spec_dir / "Cargo.toml").write_text(
        f"""\
[package]
name = "gated_bin_spec"
version = "0.1.0"
edition = "2021"
default-run = "verify"

[features]
enable_verify = []

[[bin]]
name = "helper"
path = "src/helper.rs"

[[bin]]
name = "verify"
path = "src/main.rs"
required-features = ["enable_verify"]

[dependencies]
serde = {{ version = "1", features = ["derive"] }}
serde_json = "1"
specular_stateright = {{ path = "{RUNTIME_CRATE}" }}
stateright = "0.31"
""",
        encoding="utf-8",
    )
    (spec_dir / "src/helper.rs").write_text("fn main() {}\n", encoding="utf-8")

    shared_target = str(RUNTIME_CRATE / "target")
    cargo_dir = str(Path(shutil.which("cargo") or "").parent)
    rustc_dir = str(Path(shutil.which("rustc") or "").parent)
    py_dir = str(Path(sys.executable).parent)
    env = os.environ.copy()
    env.update(
        {
            "PATH": os.pathsep.join([cargo_dir, rustc_dir, py_dir, "/usr/bin", "/bin"]),
            "SPECULAR_ROOT": str(REPO_ROOT),
            "SPECULAR_PYTHON": sys.executable,
            "SPECULAR_TLC_BACKEND": "stateright",
            "SPECULAR_TLC_MEMORY_LIMIT": "4G",
            "SPECULAR_TLC_RESOURCE_DIR": str(tmp_path / "resources"),
            "SPECULAR_TLC_SCOPE": str(tmp_path / "scope"),
            "CARGO_TARGET_DIR": shared_target,
        }
    )

    mc = subprocess.run(
        ["bash", str(RUN_MODEL_CHECK), "-s", "Cargo.toml", "-c", "MC", "-w", "1", "-t", "5", "-o", "mc.log"],
        cwd=spec_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert mc.returncode != 0, "must fail closed instead of executing ungated helper binary"

    trace = work / "traces/t.ndjson"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text('{"event":"Step","state":{"count":1}}\n', encoding="utf-8")
    val = subprocess.run(
        ["bash", str(VALIDATE_SCRIPT), "-p", "1", "-s", str(spec_dir / "Cargo.toml"), "-c", "Trace", str(trace)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert val.returncode != 0, "validate.sh must fail closed instead of executing ungated helper binary"


@pytest.mark.skipif(shutil.which("cargo") is None or shutil.which("rustc") is None, reason="Rust toolchain required")
def test_ci_inheritance_preserves_saved_stateright_snapshot_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#6777: CIStore.publish / ci_inheritance.inherit must never mutate saved Stateright snapshots."""
    from unittest.mock import patch

    from specular import ci_inheritance
    from specular.ci_store import CIError, CIStore, git

    # Create a tiny git repository with two commits sharing the exact same tree (empty commit).
    src = tmp_path / "repo"
    src.mkdir()
    git(src, "init", "-q")
    git(src, "config", "user.email", "test@example.com")
    git(src, "config", "user.name", "Test")
    (src / "README.md").write_text("hello\n", encoding="utf-8")
    git(src, "add", "README.md")
    git(src, "commit", "-q", "-m", "init")
    commit1 = git(src, "rev-parse", "HEAD")
    git(src, "commit", "-q", "--allow-empty", "-m", "empty2")
    commit2 = git(src, "rev-parse", "HEAD")
    git(src, "commit", "-q", "--allow-empty", "-m", "empty3")
    commit3 = git(src, "rev-parse", "HEAD")

    store = CIStore(tmp_path / "ci")
    store.acquire()
    try:
        run1 = store.root / "runs/run1"
        run1.mkdir(parents=True)
        saved_src = run1 / "ci-source"
        git(tmp_path, "clone", "--quiet", str(src), str(saved_src))
        git(saved_src, "checkout", "--quiet", "--detach", commit1)

        work1 = tmp_path / "work1"
        write_full_stateright_handoff(work1)

        # Ensure CARGO_TARGET_DIR is unset so Cargo would default to <manifest>/target if not isolated!
        monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
        monkeypatch.delenv("SPECULAR_TLC_BACKEND", raising=False)

        store.publish(
            run1,
            work1,
            {
                "previous": None,
                "formalism": "stateright",
                "target": "demo",
                "artifact": str(src),
                "source": saved_src.relative_to(store.root).as_posix(),
                "source_commit": commit1,
                "snapshot_commit": commit1,
                "dirty": False,
                "guidance": "",
                "verdict": "PASS",
                "check_key": "ck-1",
            },
        )
        orig = store.current()
        orig_token = orig["token"]
        orig_model = Path(orig["model_path"])
        assert orig["formalism"] == "stateright"
        assert not (orig_model / "spec/target").exists()
        assert not (orig_model / "spec/Cargo.lock").exists()

        # 1. Failed inheritance (simulated cargo failure/interruption) leaves original snapshot intact & readable.
        with (
            patch.object(
                model_backend, "cargo_tools", side_effect=model_backend.CargoUnavailable("simulated cargo timeout")
            ),
            pytest.raises(CIError, match="simulated cargo timeout"),
        ):
            ci_inheritance.inherit(store, src, commit2, "ck-1")
        assert store.current()["token"] == orig_token
        assert store.snapshot(orig_token)["token"] == orig_token
        assert not (orig_model / "spec/target").exists()
        assert not (orig_model / "spec/Cargo.lock").exists()

        # 2. Successful inheritance with CARGO_TARGET_DIR unset leaves BOTH original and new snapshots intact!
        inherited = ci_inheritance.inherit(store, src, commit2, "ck-1")
        assert inherited is not None
        assert inherited["source_commit"] == commit2
        assert inherited["formalism"] == "stateright"
        assert not (orig_model / "spec/target").exists(), "inheritance must not create target/ inside saved snapshot"
        assert not (orig_model / "spec/Cargo.lock").exists(), (
            "inheritance must not create Cargo.lock inside saved snapshot"
        )
        assert store.snapshot(orig_token)["token"] == orig_token
        assert store.current()["token"] == inherited["token"]

        # 3. A follow-up inheritance from commit2 -> commit3 also succeeds cleanly.
        inherited2 = ci_inheritance.inherit(store, src, commit3, "ck-1")
        assert inherited2 is not None
        assert inherited2["source_commit"] == commit3
        assert store.snapshot(orig_token)["token"] == orig_token
    finally:
        store.close()
