#!/usr/bin/env python3
"""specular — unified command-line entrypoint for the Specular pipeline.

Python port of the repo-root `specular` bash dispatcher (now a thin shim to
this file); also installed as the `specular` console script by `pip install
-e .`. It is a thin passthrough: every argument after <command> is forwarded
verbatim to the underlying launch script via exec, so per-phase flags
(--agent, --artifact, --max-parallel, --dry-run, ...) behave exactly as
before and `specular <command> --help` shows that script's own help.

The wheel preserves the checkout layout inside the private CLI package.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

if __package__ in (None, ""):  # run by path (the repo-root launcher)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from specular import rename_check
from specular.adapters.utils.switches import exit_on_invalid as exit_on_invalid_switches

PROG = "specular"
VERSION = "1.7.1"

SPECULAR_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = SPECULAR_ROOT / "scripts"

# command | script (relative to scripts/) | one-line help.
# The order here is the order shown in `specular --help`.
COMMANDS: list[tuple[str, str, str]] = [
    ("run", "launch/launch_pipeline.sh", "Run the full pipeline (all phases: analysis -> classification)"),
    ("ci", "launch/launch_github_ci.sh", "Handle a GitHub event using a persistent CI model"),
    ("ci-result", "launch/launch_ci_result.sh", "Generate incremental CI deliverables from one final result"),
    ("findings", "launch/launch_persistent_findings.sh", "Look up and reuse persistent findings"),
    ("batch", "exp/scheduler.sh", "Batch-run the pipeline over a task queue (workers, quota gate, retries)"),
    ("analyze", "launch/launch_code_analysis.sh", "Phase 1 - static code analysis -> modeling brief"),
    ("specgen", "launch/launch_spec_generation.sh", "Phase 2 - generate TLA+ specs from the modeling brief"),
    ("harness", "launch/launch_harness_generation.sh", "Phase 2.5 - instrument the system + collect traces"),
    ("validate", "launch/launch_spec_validation.sh", "Phase 3 - trace validation + model checking (bug hunting)"),
    ("confirm", "launch/launch_bug_confirmation.sh", "Phase 4a - confirm & reproduce model-checking bugs"),
    ("classify", "launch/launch_bug_classification.sh", "Phase 4b - rate severity and likelihood of confirmed bugs"),
    ("review", "launch/launch_review.sh", "Run an inter-phase review agent"),
    ("setup", "infra/setup.sh", "Install Specular agent skills + MCP tools"),
]

AGENT_COMMANDS = frozenset(
    {"run", "ci", "batch", "analyze", "specgen", "harness", "validate", "confirm", "classify", "review"}
)


def help_text() -> str:
    width = max(len(cmd) for cmd, _, _ in COMMANDS)
    lines = [
        f'usage: {PROG} <command> [options] "name|github|lang|reference" [...]',
        "",
        "A framework for finding deep bugs in system code using TLA+.",
        "",
        "commands:",
    ]
    lines += [f"  {cmd:<{width}}  {desc}" for cmd, _, desc in COMMANDS]
    lines += [
        "",
        "Every argument after <command> is forwarded verbatim to the underlying",
        f"launch script. Run '{PROG} <command> --help' for a command's full flag set.",
    ]
    return "\n".join(lines) + "\n"


def _exec(argv: list[str]) -> int:
    """Replace this process with the launch script, like the bash `exec`.
    Split out so tests can capture the dispatch without leaving the process."""
    os.execvp(argv[0], argv)  # noqa: S606  # never returns


def warn_without_timeout(command: str, args: list[str]) -> None:
    if sys.platform != "darwin" or command not in AGENT_COMMANDS or "-h" in args or "--help" in args:
        return
    if shutil.which("timeout") is None:
        sys.stderr.write(
            "WARNING: GNU timeout is not on PATH; agents need it to bound long commands. "
            "Install it with: brew install coreutils\n"
        )


def main(argv: list[str] | None = None) -> int:
    rename_check.exit_on_legacy_settings()
    exit_on_invalid_switches()
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        sys.stdout.write(f"{PROG} {VERSION}\n")
        return 0
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(help_text())
        return 0
    sub, rest = args[0], args[1:]
    for cmd, script, _ in COMMANDS:
        if sub == cmd:
            warn_without_timeout(sub, rest)
            return _exec(["bash", str(SCRIPTS_DIR / script), *rest])
    sys.stderr.write(f"{PROG}: unknown command '{sub}'\n\n")
    sys.stderr.write(help_text())
    return 2


if __name__ == "__main__":
    sys.exit(main())
