"""Deterministic, human-readable navigation for Specular run outputs.

The indexes are derived views only: pipeline, repair, resume, and confirmation
never consume them. The renderer is limited to fixed files and shallow
directory scans; it never walks runtime trees recursively.
"""

from __future__ import annotations

import contextlib
import html
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_from_bytes

from specular import confirm_first, output_contract, summary_view
from specular.ci_init import BASELINE_FILENAME
from specular.finding_reports import CONFIRMATION, record_path
from specular.notes import INDEX_FILENAME as NOTES_INDEX_FILENAME
from specular.notes import enabled as notes_enabled
from specular.notes import index_path

INDEX_FILENAME = "index.md"
BYOM_REPORT_FILENAME = "byom-modification-report.md"
PIPELINE_LOG_ENV = "SPECULAR_PIPELINE_LOG"
_NOT_AVAILABLE = "Not available"
_NONE = summary_view.NONE


@dataclass(frozen=True)
class TargetOutput:
    """One target row in a run index."""

    name: str
    work_dir: Path
    output_root: Path


def is_safe_target_name(name: str) -> bool:
    """Whether name can be used as one output-layout path component."""
    try:
        os.fsencode(name)
    except UnicodeError:
        return False
    candidate = Path(name)
    return (
        bool(name.strip())
        and name not in (".", "..")
        and not candidate.is_absolute()
        and candidate.parts == (name,)
        and not any(ord(character) < 32 for character in name)
    )


def duplicate_target_name(names: list[str]) -> str | None:
    """The first name that repeats an earlier one, ignoring case."""
    seen: set[str] = set()
    for name in names:
        if name.casefold() in seen:
            return name
        seen.add(name.casefold())
    return None


def _is_file(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file()
    except (OSError, UnicodeError):
        return False


def _is_file_under(root: Path, path: Path) -> bool:
    """Accept a file only when every component below root is non-symlink."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    try:
        if current.is_symlink():
            return False
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                return False
        return current.is_file()
    except (OSError, UnicodeError):
        return False


def _is_dir_under(root: Path, path: Path) -> bool:
    """Accept a directory only when every component below root is non-symlink."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    try:
        if current.is_symlink():
            return False
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                return False
        return current.is_dir()
    except (OSError, UnicodeError):
        return False


def _path_below_root_is_symlink_free(root: Path, path: Path) -> bool:
    """Lexically confine path to root and reject symlinks below that root."""
    normalized_root = Path(os.path.abspath(root))
    normalized_path = Path(os.path.abspath(path))
    try:
        relative = normalized_path.relative_to(normalized_root)
    except ValueError:
        return False
    current = normalized_root
    try:
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                return False
    except (OSError, UnicodeError):
        return False
    return True


def _markdown_text(value: str) -> str:
    """One safe Markdown table/heading fragment."""
    one_line = " ".join(value.splitlines()).strip()
    one_line = one_line.encode("utf-8", errors="replace").decode("utf-8")
    escaped = html.escape(one_line, quote=False)
    return escaped.replace("\\", "\\\\").replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def _relative_url(base: Path, target: Path) -> str:
    relative = os.path.relpath(target, start=base).replace(os.sep, "/")
    return quote_from_bytes(os.fsencode(relative), safe="/._~-")


def _link(label: str, target: Path, base: Path) -> str:
    return f"[{_markdown_text(label)}]({_relative_url(base, target)})"


def _document(label: str, target: Path, base: Path) -> str:
    if _is_file_under(base, target):
        return _link(label, target, base)
    return f"{_markdown_text(label)}: {_NOT_AVAILABLE}"


def _trace_coverage_description(work_dir: Path) -> str:
    description = "Which model actions real executions cover"
    if not _is_file_under(work_dir, work_dir / output_contract.TRACE_COVERAGE_FILE):
        return description
    headline = output_contract.trace_coverage_headline(work_dir)
    return f"{description}. {_markdown_text(headline)}" if headline else description


def _debate_ran(work_dir: Path, debate: Path) -> bool:
    """The debate index lists one section per turn; a lone first turn means no debate."""
    if not _is_file_under(work_dir, debate):
        return False
    try:
        text = debate.read_text(errors="replace")
    except OSError:
        return False
    return len(re.findall(r"(?m)^## ", text)) > 1


def _natural_key(name: str) -> list[tuple[int, int | str]]:
    """MC-2 before MC-10."""
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", name)]


def _confirmation_rows(work_dir: Path) -> list[str]:
    """A file directory, independent of classification and the summary fragment."""
    links: dict[str, str] = {}
    report = record_path(work_dir, CONFIRMATION)
    if _is_file_under(work_dir, report):
        with contextlib.suppress(OSError):
            ci = work_dir / "ci-report.md"
            view = summary_view.from_records(
                work_dir,
                None,
                report.read_text(errors="replace"),
                legacy=report.name != CONFIRMATION,
                ci_report=ci.read_text(errors="replace") if _is_file_under(work_dir, ci) else None,
            )
            if view:
                links = {
                    f.id: summary_view.entry_link(f) if f.status == "REPRODUCED" or f.ci_detail else f.label
                    for f in view.findings
                }
    root = work_dir / "confirmation"
    ids = set(links)
    if _is_dir_under(work_dir, root):
        with contextlib.suppress(OSError):
            ids.update(
                path.name for path in root.iterdir() if not path.name.startswith(".") and _is_dir_under(work_dir, path)
            )
    rows: list[str] = []
    files = summary_view.reproduction_files(work_dir, ids)
    for fid in [*links, *sorted(ids - links.keys(), key=_natural_key)]:
        investigation = root / fid / "investigation.md"
        debate = root / fid / "debate.md"
        tests: list[str] = []
        logs: list[str] = []
        for path in files[fid]:
            name = path.name.removeprefix(f"test_bug{fid}_")
            target = logs if summary_view.is_output(path.name) else tests
            target.append(_link(name, path, work_dir))
        cells = [
            _link("View", investigation, work_dir) if _is_file_under(work_dir, investigation) else _NONE,
            " · ".join(tests) or _NONE,
            " · ".join(logs) or _NONE,
            _link("View", debate, work_dir) if _debate_ran(work_dir, debate) else _NONE,
        ]
        if fid in links or any(cell != _NONE for cell in cells):
            rows.append("| " + " | ".join([links.get(fid, f"Evidence {len(rows) + 1}"), *cells]) + " |")
    return rows


def render_target_index(name: str, work_dir: Path, *, pipeline_log: Path | None = None) -> str:
    """Render the approved human-facing target navigation."""
    spec_dir = work_dir / "spec"
    lines = [
        f"# {_markdown_text(name)} — Output Index",
        "",
        "## Reports",
        "",
        (
            f"- {_document('Summary', work_dir / 'summary.md', work_dir)} "
            "— Start here for findings, reproduction methods and validation limits"
        ),
        (
            f"- {_document('Confirmation report', work_dir / 'confirmed-bugs.md', work_dir)} "
            "— Confirmed bugs, reproduction instructions and impact ratings"
        ),
    ]

    byom_report = work_dir / BYOM_REPORT_FILENAME
    if _is_file_under(work_dir, byom_report):
        lines.append(f"- {_document('BYOM modification report', byom_report, work_dir)} — Changes to supplied assets")
    scenario_report = work_dir / confirm_first.REPORT
    if _is_file_under(work_dir, scenario_report):
        lines.append(
            f"- {_document('Scenario confirmation report', scenario_report, work_dir)} "
            "— Phase 1 Scenarios confirmed before modeling"
        )
    ci_report = work_dir / "ci-report.md"
    if _is_file_under(work_dir, ci_report):
        lines.append(
            f"- {_document('Incremental CI report', ci_report, work_dir)} — Model update and verification results"
        )

    lines += [
        "",
        "> Availability means that a document exists. It does not imply review approval",
        "> or confirmation of every finding.",
    ]
    lines += ["", "## Analysis and modeling", "", "| Step | Document | What it contains |", "|---:|---|---|"]
    # A single-session main session (unless SPECULAR_STRICT_OUTPUTS=on) writes the
    # advisory documents only when useful: omit absent ones, not "Not available".
    optional = not output_contract.strict() and _is_file_under(work_dir, work_dir / output_contract.MAIN_STATE_FILE)
    steps = (
        (
            (("Modeling brief", work_dir / "modeling-brief.md", False),),
            "System model, Scenarios, and proposed invariants",
        ),
        ((("Analysis report", work_dir / "analysis-report.md", True),), "Detailed source-code investigation"),
        (
            (
                ("Spec coverage", spec_dir / "brief-coverage.md", True),
                ("Instrumentation map", spec_dir / "instrumentation-spec.md", True),
            ),
            "How the analysis was translated into the model",
        ),
        ((("Model-checking report", spec_dir / "bug-report.md", False),), "Candidate findings from model checking"),
    )
    step = 0
    for documents, description in steps:
        shown = [
            _document(label, path, work_dir)
            for label, path, advisory in documents
            if not (optional and advisory and not _is_file_under(work_dir, path))
        ]
        if shown:
            step += 1
            lines.append(f"| {step} | {' · '.join(shown)} | {description} |")

    tla_models = [
        _link(path.name, path, work_dir)
        for path in (spec_dir / "base.tla", spec_dir / "MC.tla", spec_dir / "Trace.tla")
        if _is_file_under(work_dir, path)
    ]
    stateright_models = [
        _link(path.relative_to(spec_dir).as_posix(), path, work_dir)
        for path in (
            spec_dir / "Cargo.toml",
            spec_dir / "src/base.rs",
            spec_dir / "src/mc.rs",
            spec_dir / "src/trace.rs",
            spec_dir / "src/main.rs",
        )
        if _is_file_under(work_dir, path)
    ]
    if tla_models:
        lines.append("")
        lines.append(f"- TLA+ models: {' · '.join(tla_models)}")
    elif stateright_models:
        lines.append("")
        lines.append(f"- Stateright models: {' · '.join(stateright_models)}")
    validation: list[str] = []
    for label, relative, description in (
        ("Harness guide", "harness/INSTRUMENTATION.md", "Trace collection and execution"),
        ("Trace coverage", output_contract.TRACE_COVERAGE_FILE, _trace_coverage_description(work_dir)),
        ("Validation changelog", "spec/changelog.md", "Model corrections and validation history"),
        ("Repair history", "spec/repair-ledger.md", "Model repair requests and outcomes"),
    ):
        path = work_dir / relative
        if _is_file_under(work_dir, path) or (not optional and label in {"Trace coverage", "Validation changelog"}):
            validation.append(f"- {_document(label, path, work_dir)} — {description}")
    if validation:
        lines += ["", "## Validation", "", *validation]

    evidence = _confirmation_rows(work_dir)
    if evidence:
        lines += [
            "",
            "## Evidence by finding",
            "",
            "| Finding | Investigation | Reproduction | Logs | Discussion |",
            "|---|---|---|---|---|",
            *evidence,
        ]

    diagnostics: list[str] = []
    if pipeline_log is not None and _is_file(pipeline_log):
        diagnostics.append(f"- Full pipeline log: {_link('pipeline.log', pipeline_log, work_dir)}")
    for label, filename in (
        ("Main session", "main.log"),
        ("Analysis", "agent.log"),
        ("Model generation", "spec-gen.log"),
        ("Harness", "harness-gen.log"),
        ("Validation", "spec-validation.log"),
        ("Confirmation", "bug-confirmation.log"),
        ("Classification", "bug-classification.log"),
    ):
        if _is_file_under(work_dir, work_dir / filename):
            diagnostics.append(f"- {_link(label, work_dir / filename, work_dir)}")
    notes_index = index_path(work_dir)
    if notes_enabled() and _is_file_under(work_dir, notes_index):
        diagnostics.append(f"- Working notes: {_link(NOTES_INDEX_FILENAME, notes_index, work_dir)}")
    if diagnostics:
        lines += ["", "## Diagnostics", "", *diagnostics]

    return "\n".join(lines) + "\n"


def render_run_index(
    run_root: Path,
    targets: list[TargetOutput],
    *,
    summary: Path,
    pipeline_log: Path,
) -> str:
    """Render the intentionally minimal run-level target chooser."""
    lines = [
        "# Specular Run",
        "",
        "Select a target to browse its results or open its final reports directly.",
        "",
        "## Targets",
        "",
        "| Target | Results | Confirmed bugs |",
        "|---|---|---|",
    ]
    for target in targets:
        target_index = target.work_dir / INDEX_FILENAME
        result = (
            _link("Open results", target_index, run_root)
            if _path_below_root_is_symlink_free(target.output_root, target_index) and _is_file(target_index)
            else _NOT_AVAILABLE
        )
        confirmation_report = target.work_dir / "confirmed-bugs.md"
        confirmation = (
            _link("Open report", confirmation_report, run_root)
            if _path_below_root_is_symlink_free(target.output_root, confirmation_report)
            and _is_file(confirmation_report)
            else _NOT_AVAILABLE
        )
        lines.append(f"| {_markdown_text(target.name)} | {result} | {confirmation} |")

    summary_cell = (
        _link("pipeline-summary.md", summary, run_root) if _is_file_under(run_root, summary) else _NOT_AVAILABLE
    )
    log_cell = (
        _link("pipeline.log", pipeline_log, run_root) if _is_file_under(run_root, pipeline_log) else _NOT_AVAILABLE
    )
    lines += [
        "",
        "## Run Status",
        "",
        f"- Final summary: {summary_cell}",
        f"- Full pipeline log: {log_cell}",
    ]
    baseline = run_root / BASELINE_FILENAME
    if _is_file_under(run_root, baseline):
        lines.append(
            f"- CI baseline: {_link('Registration and verification evidence', baseline, run_root)} (unverified)"
        )
    return "\n".join(lines) + "\n"


def _atomic_write_if_changed(path: Path, content: str) -> bool:
    """Publish a complete index, preserving the previous file on failure."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() or not parent.is_dir():
        raise OSError(f"index parent is not a safe directory: {parent}")

    if _is_file(path):
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except (OSError, UnicodeError):
            pass

    temporary = parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def write_target_index(
    name: str,
    work_dir: Path,
    *,
    output_root: Path,
    pipeline_log: Path | None = None,
) -> bool:
    """Create or refresh one target index. Returns whether bytes changed."""
    if not _path_below_root_is_symlink_free(output_root, work_dir):
        raise OSError(f"target output escapes its layout root or crosses a symlink: {work_dir}")
    if work_dir.exists() and (work_dir.is_symlink() or not work_dir.is_dir()):
        raise OSError(f"target output is not a safe directory: {work_dir}")
    content = render_target_index(name, work_dir, pipeline_log=pipeline_log)
    return _atomic_write_if_changed(work_dir / INDEX_FILENAME, content)


def write_run_index(
    run_root: Path,
    targets: list[TargetOutput],
    *,
    summary: Path,
    pipeline_log: Path,
) -> bool:
    """Create or refresh the run-level target chooser."""
    if run_root.exists() and (run_root.is_symlink() or not run_root.is_dir()):
        raise OSError(f"run output is not a safe directory: {run_root}")
    content = render_run_index(run_root, targets, summary=summary, pipeline_log=pipeline_log)
    return _atomic_write_if_changed(run_root / INDEX_FILENAME, content)
