"""Formalism / model-backend helpers (TLA+ vs Rust/Stateright).

Specular dispatches model checking through ``SPECULAR_TLC_BACKEND`` (selected
via ``--checker=NAME``). Most checkers (TLC, IronTLA, WarpSpec, Manyan,
Statehound, Apalache) consume TLA+ specifications; ``stateright`` uses a
Rust/Stateright specification crate under ``spec/`` backed by the shared
``tools/specular_stateright`` runtime crate.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from specular import layout

Formalism = Literal["tla", "stateright"]

STATERIGHT_CHECKER = "stateright"
CARGO_CHECK_TIMEOUT_S = 300
_ROOT = Path(__file__).resolve().parents[2]

TLA_SPEC_FILES: tuple[str, ...] = (
    "spec/base.tla",
    "spec/MC.tla",
    "spec/MC.cfg",
    "spec/Trace.tla",
    "spec/Trace.cfg",
)
STATERIGHT_SPEC_FILES: tuple[str, ...] = (
    "spec/Cargo.toml",
    "spec/src/base.rs",
    "spec/src/mc.rs",
    "spec/src/trace.rs",
    "spec/src/main.rs",
)
TLA_ADVISORY_SPEC_FILES: tuple[str, ...] = (
    "spec/base.cfg",
    "spec/brief-coverage.md",
    "spec/instrumentation-spec.md",
    "spec/changelog.md",
)
STATERIGHT_ADVISORY_SPEC_FILES: tuple[str, ...] = (
    "spec/brief-coverage.md",
    "spec/instrumentation-spec.md",
    "spec/changelog.md",
)

STATERIGHT_HINTS: dict[str, str] = {
    "spec/Cargo.toml": "the Stateright specification crate manifest depending on `specular_stateright`",
    "spec/src/base.rs": "the base Rust/Stateright state machine, invariants, and fairness definitions",
    "spec/src/mc.rs": "the model-checking wrapper with bounded fault injection and named configs",
    "spec/src/trace.rs": "the NDJSON trace validation adapter (Category A or B) with `validate_post_state`",
    "spec/src/main.rs": "the `SpecApp` CLI entrypoint registering MC, liveness, and trace configs",
}

MODEL_DIFF_SUFFIXES: frozenset[str] = frozenset({".tla", ".cfg", ".rs", ".toml"})


class CargoUnavailable(RuntimeError):
    """Rust/Cargo cannot run here, so Stateright spec crates cannot be checked."""


@dataclass(frozen=True)
class FormalismSkills:
    spec_generation: str
    validation_workflow: str
    trace_workflow: str | None
    checking_workflow: str | None


TLA_SKILLS = FormalismSkills(
    spec_generation="spec-generation",
    validation_workflow="validation-workflow",
    trace_workflow="tla-trace-workflow",
    checking_workflow="tla-checking-workflow",
)

STATERIGHT_SKILLS = FormalismSkills(
    spec_generation="stateright-spec-generation",
    validation_workflow="stateright-validation-workflow",
    trace_workflow=None,
    checking_workflow=None,
)


def active_checker(checker: str | None = None) -> str:
    """Return the explicit checker or the active ``SPECULAR_TLC_BACKEND`` (default ``tlc``)."""
    if checker is not None:
        return checker
    return os.environ.get("SPECULAR_TLC_BACKEND", "tlc")


def is_stateright(checker: str | None = None, *, work: Path | None = None) -> bool:
    """Whether the active formalism is Rust/Stateright.

    Precedence:
    1. Explicit ``checker`` argument (authoritative).
    2. Explicit ``SPECULAR_TLC_BACKEND`` environment variable (authoritative for
       launched phases and subprocesses so rogue workspace files cannot flip a
       phase gate).
    3. Unambiguous workspace files (``spec/Cargo.toml`` without ``spec/base.tla``)
       when neither ``checker`` nor ``SPECULAR_TLC_BACKEND`` is set.
    """
    if checker is not None:
        return checker == STATERIGHT_CHECKER
    env_backend = os.environ.get("SPECULAR_TLC_BACKEND")
    if env_backend is not None:
        return env_backend == STATERIGHT_CHECKER
    if work is not None:
        has_cargo = (work / "spec/Cargo.toml").is_file()
        has_tla = (work / "spec/base.tla").is_file()
        if has_cargo and not has_tla:
            return True
        if has_tla and not has_cargo:
            return False
    return False


def detect_workspace_formalism(work: Path, *, recorded: object = None) -> Formalism:
    """Resolve a persisted baseline/workspace's formalism without consulting ambient env.

    Honors an explicit recorded ``formalism`` field (``"stateright"`` or ``"tla"``)
    when present. For legacy snapshots without a recorded formalism, inspects
    ``spec/Cargo.toml`` vs ``spec/base.tla`` and raises ``ValueError`` if the
    snapshot is ambiguous or contains neither.
    """
    if recorded is not None:
        if recorded == "stateright":
            return "stateright"
        if recorded == "tla":
            return "tla"
        raise ValueError(f"invalid recorded formalism {recorded!r} (expected 'tla' or 'stateright')")
    has_cargo = (work / "spec/Cargo.toml").is_file()
    has_tla = (work / "spec/base.tla").is_file()
    if has_cargo and not has_tla:
        return "stateright"
    if has_tla and not has_cargo:
        return "tla"
    if has_cargo and has_tla:
        raise ValueError(
            f"ambiguous baseline {work}: contains both spec/Cargo.toml and spec/base.tla without a recorded formalism"
        )
    raise ValueError(f"cannot determine baseline formalism for {work}: missing both spec/Cargo.toml and spec/base.tla")


def formalism(checker: str | None = None, *, work: Path | None = None) -> Formalism:
    return "stateright" if is_stateright(checker, work=work) else "tla"


def skills_for(checker: str | None = None) -> FormalismSkills:
    return STATERIGHT_SKILLS if is_stateright(checker) else TLA_SKILLS


def base_spec_relative(checker: str | None = None, *, work: Path | None = None) -> str:
    return "spec/src/base.rs" if is_stateright(checker, work=work) else "spec/base.tla"


def required_spec_files(checker: str | None = None, *, work: Path | None = None) -> tuple[str, ...]:
    return STATERIGHT_SPEC_FILES if is_stateright(checker, work=work) else TLA_SPEC_FILES


def harness_handoff_inputs(checker: str | None = None) -> tuple[str, ...]:
    if is_stateright(checker):
        return (*STATERIGHT_SPEC_FILES, "spec/instrumentation-spec.md")
    return ("spec/base.tla", "spec/Trace.tla", "spec/instrumentation-spec.md")


def validation_handoff_inputs(checker: str | None = None) -> tuple[str, ...]:
    if is_stateright(checker):
        return (
            "spec/Cargo.toml",
            "spec/src/base.rs",
            "spec/src/mc.rs",
            "spec/src/trace.rs",
            "spec/src/main.rs",
            "spec/instrumentation-spec.md",
        )
    return ("spec/base.tla", "spec/MC.tla", "spec/Trace.tla", "spec/instrumentation-spec.md")


def runtime_crate_path(root: Path | None = None) -> Path:
    base = layout.runtime_root(root or _ROOT)
    return base / "tools/specular_stateright"


def cargo_tools() -> str:
    """Resolve ``cargo`` (and confirm ``rustc`` is present) for Stateright compile checks."""
    override = os.environ.get("SPECULAR_CARGO_BIN")
    if override:
        cargo = shutil.which(override)
        if cargo is None:
            raise CargoUnavailable(f"SPECULAR_CARGO_BIN is not executable: {override}")
    else:
        cargo = shutil.which("cargo")
        if cargo is None:
            raise CargoUnavailable("cargo was not found on PATH. Install the Rust toolchain (rustup)")
    rustc = os.environ.get("RUSTC") or shutil.which("rustc")
    if rustc is None or not shutil.which(rustc):
        raise CargoUnavailable("rustc was not found on PATH. Install the Rust toolchain (rustup)")
    return cargo


def cargo_check_command(cargo: str, spec_dir: Path) -> list[str]:
    return [cargo, "check", "--manifest-path", str(spec_dir / "Cargo.toml")]


def cargo_check_problem(spec_dir: Path, cargo: str, *, isolated: bool = False) -> str | None:
    """Run ``cargo check`` on ``spec_dir/Cargo.toml``; return an actionable error or None.

    When ``isolated=True``, copies ``spec_dir`` (excluding ``target/``) into a
    disposable temporary directory and sets ``CARGO_TARGET_DIR`` inside that
    temporary directory if unset, so immutable snapshots (e.g. during CI
    inheritance) are never mutated with ``target/`` or ``Cargo.lock``.
    """
    manifest = spec_dir / "Cargo.toml"
    display_command = cargo_check_command(cargo, spec_dir)

    def _run(run_dir: Path, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        cmd = cargo_check_command(cargo, run_dir)
        try:
            return subprocess.run(
                cmd,
                cwd=run_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=CARGO_CHECK_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise CargoUnavailable(f"cargo check did not finish {manifest} within {CARGO_CHECK_TIMEOUT_S}s") from exc
        except OSError as exc:
            raise CargoUnavailable(f"cannot run cargo check: {exc}") from exc

    if isolated:
        with tempfile.TemporaryDirectory(prefix="specular-cargo-check-") as tmp:
            tmp_root = Path(tmp)
            tmp_spec = tmp_root / "spec"
            shutil.copytree(spec_dir, tmp_spec, ignore=shutil.ignore_patterns("target"))
            env = os.environ.copy()
            env.setdefault("CARGO_TARGET_DIR", str(tmp_root / "target"))
            result = _run(tmp_spec, env)
    else:
        result = _run(spec_dir, None)

    if result.returncode == 0:
        return None
    output = (result.stdout + "\n" + result.stderr).strip()
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    detail = "\n".join(f"    {line}" for line in lines[-30:]) or "    (no output)"
    rerun = f"cd {shlex.quote(str(spec_dir))} && {shlex.join(display_command)}"
    return (
        f"`spec/Cargo.toml` fails `cargo check` (exit {result.returncode}). "
        f"Fix the Rust compiler errors; rerun the check with `{rerun}`:\n{detail}"
    )
