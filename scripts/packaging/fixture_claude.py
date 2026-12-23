"""Deterministic Claude CLI stand-in for installed-package tests. No provider calls."""

import json
import os
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("2.1.0 (Claude Code)")
    raise SystemExit(0)

prompt = sys.stdin.read()
work = Path(os.environ["SPECULAR_WORK_DIR"])
spec = work / "spec"
phase = os.environ["SPECULAR_PHASE"]
run = Path(os.environ["SPECULAR_RUN_DIR"])
result = "done"
assert Path(os.environ["SPECULAR_ROOT"]) == Path(os.environ["EXPECTED_RUNTIME"])
assert Path(os.environ["SPECULAR_TLC_TOOL_CONFIG"]).is_file()
if phase == "code_analysis":
    if os.environ.get("SPECULAR_SOURCE_SNAPSHOT"):
        assert "/skills/code_analysis/SKILL.md" in prompt
        assert not Path(".agents/skills/code-analysis").is_symlink()
        assert Path("logic.txt").is_file()
    (work / "modeling-brief.md").write_text("Fixture brief\n")
elif phase == "spec_generation":
    spec.mkdir(exist_ok=True)
    for name in ("base.tla", "MC.tla", "Trace.tla", "instrumentation-spec.md"):
        (spec / name).write_text("fixture model\n")
elif phase == "harness_generation":
    for directory in ("traces", "harness"):
        (work / directory).mkdir(exist_ok=True)
    (work / "harness/run.sh").write_text("#!/bin/sh\n")
    (work / "traces/fixture.ndjson").write_text('{"event":"fixture"}\n')
elif phase == "spec_validation":
    (spec / "bug-report.md").write_text("# Fixture report\n")
    (spec / "changelog.md").write_text("No real model checking performed.\n")
    (spec / "findings.json").write_text(
        '{"schema_version":"2","system":"sample","generated_by":"validation-workflow","workflow_complete":true,"findings":[]}'
    )
elif phase == "bug_confirmation_turn":
    (spec / "candidates.json").write_text('{"generated_by":"consolidate","findings":[]}')
elif phase == "bug_classification":
    (work / ".bug-severity.md").write_text(
        """# Severity Classification — target

## Summary

- Total entries: 0
- Reproduced bugs: 0
- Severity-bearing findings: 0
- Critical: 0
- High: 0
- Medium: 0
- Low: 0
- No-severity dispositions: 0

## Per-entry classification

| Entry | Finding | Status | Severity | Reasoning | Likelihood | Conditions |
|-------|---------|--------|----------|-----------|------------|------------|
"""
    )
    (work / ".summary-findings.md").write_text(
        "No findings.\n\n## Findings\n\n- Other dispositions: 0.\n\n## Validation limits\n\nFixture only.\n"
    )
elif phase == "incremental":
    (spec / "base.tla").write_text("updated fixture model\n")
    (spec / "final-result.json").write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": run.name,
                "summary": "Fixture update",
                "validation_limits": ["Fixture only."],
                "findings": [],
            }
        )
    )
    result = f"SPECULAR_INCREMENTAL_COMPLETE {run.name}"
else:
    raise AssertionError(phase)
print(
    json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "session_id": "fixture",
            "result": result,
            "usage": {"input_tokens": 3, "output_tokens": 1},
            "total_cost_usd": 0,
        }
    )
)
