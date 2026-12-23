"""Reader-facing reports built from the full internal records.

The view combines:

- the disposition table and entry headings in ``.confirmed-bugs.md``;
- the per-entry severity and likelihood table in ``.bug-severity.md``;
- the persistent record ``confirmation/<ID>/issue.json`` that confirmation
  writes for each impact-bearing finding (trigger, consequence, code sites and
  evidence paths); and
- the short titles, caveats, conclusion and run-wide limits in the validated
  ``.summary-findings.md`` fragment, when it exists.

Every input is optional except the disposition table. Missing pieces leave a
field empty instead of blocking the summary. Agent-written text is rendered
as inline text only: it cannot add headings, links or table cells. Links are
built here, from report paths and the report's own prior-report URLs.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specular.finding_reports import (
    CLASSIFICATION,
    CONFIRMATION,
    IMPACT_STATUSES,
    LIKELIHOOD_COLUMNS,
    LIKELIHOODS,
    SEVERITIES,
    SEVERITY_COLUMNS,
    confirmation_entries,
    entry_anchor,
    entry_links,
    heading_anchor,
    record_path,
    unfenced,
    without_severity_fields,
)

NONE = "—"  # a value that does not apply
REPORT = "confirmed-bugs.md"
# Captured output beside a reproduction test; the test itself is any other file.
OUTPUT_SUFFIXES = (".log", ".stdout", ".stderr", ".out", ".err", ".output")

_METHODS = ("Public API", "Controlled timing", "State injection", "Source timing hook")
_OTHER_STATUS = {
    "FALSE POSITIVE": "ruled out",
    "DROPPED": "already reported upstream, so not re-tested",
    "NEEDS MORE INFO": "unresolved (needs more information)",
    "PENDING REPAIR": "unresolved (waiting for a model repair)",
    "DEFERRED": "unresolved (the repair loop ran out of rounds)",
    "INCOMPLETE": "unresolved (confirmation incomplete, retry on rerun)",
    "FIXED": "fixed",
}
_ENTRY_RE = re.compile(r"(?m)^##[ \t]+(?:Bug|Entry)[ \t]+(\d+)[ \t]*:[ \t]*(.*)$")
_FRAGMENT_ITEM_RE = re.compile(
    r"^[-*+]\s+\*\*`?(?P<id>[A-Za-z0-9._-]+?)`?(?:(?:\s*[—–:]\s*|\s+-+\s+|\s+)(?P<title>.*?))?\*\*"
    r"\s*(?:[—–:-]+)?\s*Status:\s*`?(?P<status>[A-Z_ ]+?)`?(?=[.\s]|$)\.?\s*(?P<rest>.*)$"
)
_NO_LIMITS_RE = re.compile(
    r"(?i)(?:none(?: recorded)?|no (?:finding-specific|run-wide) validation limits were recorded)\.?"
)
_URL_RE = re.compile(r"https?://[^\s;,()<>\[\]]+")
_TEST_PATH_RE = re.compile(r"^repro/test_bug[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class Prior:
    """What confirmation found about an earlier report of the same defect."""

    novelty: str  # NEW, PARTIALLY KNOWN, KNOWN or UNKNOWN
    url: str | None = None
    fixed: bool | None = None
    known_part: str | None = None  # for PARTIALLY KNOWN, in the agent's words
    new_part: str | None = None


@dataclass(frozen=True)
class Rating:
    """One row of the classification table."""

    severity: str | None = None
    reasoning: str | None = None
    likelihood: str | None = None
    conditions: str | None = None


@dataclass(frozen=True)
class Finding:
    entry: int
    id: str
    status: str
    title: str
    heading: str = ""  # the entry heading's title in the report, for its anchor
    short_title: str | None = None
    caveat: str | None = None
    severity: str | None = None
    prior: Prior | None = None
    label: str = ""
    legacy: bool = False
    ci_detail: bool = False
    reasoning: str | None = None
    likelihood: str | None = None  # reproduced bugs only
    conditions: str | None = None  # what the bug needs, for its likelihood
    tests: tuple[str, ...] = ()
    reproduction: str | None = None

    @property
    def impact_bearing(self) -> bool:
        return self.status in IMPACT_STATUSES


@dataclass(frozen=True)
class FindingsView:
    findings: tuple[Finding, ...]
    takeaway: str | None
    limits: tuple[str, ...]

    @property
    def bugs(self) -> tuple[Finding, ...]:
        """Only these entries have a bug number, in confirmation order."""
        return tuple(f for f in self.findings if f.status == "REPRODUCED")

    @property
    def impact(self) -> tuple[Finding, ...]:
        ranked = [finding for finding in self.findings if finding.impact_bearing]
        return tuple(sorted(ranked, key=_rank))

    @property
    def others(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if not finding.impact_bearing)

    def count(self, *statuses: str) -> int:
        return sum(finding.status in statuses for finding in self.findings)


Reader = Callable[[Path], str]


def load(work_dir: Path, read: Reader, fragment: str | None) -> FindingsView | None:
    """Return the view, or ``None`` when the disposition table cannot be read."""
    path = record_path(work_dir, CONFIRMATION)
    try:
        report = read(path)
    except (OSError, UnicodeError):
        return None
    ratings = _optional(read, record_path(work_dir, CLASSIFICATION))
    return from_records(
        work_dir,
        read,
        report,
        ratings,
        fragment,
        legacy=path.name == REPORT,
        ci_report=_optional(read, work_dir / "ci-report.md"),
    )


def from_records(
    work_dir: Path,
    read: Reader | None,
    report: str,
    ratings: str | None = None,
    fragment: str | None = None,
    *,
    legacy: bool = False,
    ci_report: str | None = None,
) -> FindingsView | None:
    """Assign public numbers before sorting. The index passes no reader to skip evidence lookups."""
    rows = confirmation_entries(report)
    if rows is None:
        return None
    entries = _entries(report)
    files = reproduction_files(work_dir, set(rows)) if read else {}
    rated = _ratings(ratings, entry_links(report)) if ratings else {}
    items, takeaway, limits = _fragment(fragment)

    ci_labels = set(re.findall(r"(?m)^## (Finding \d+)$", ci_report or ""))
    labels: dict[str, str] = {}
    bugs = others = 0
    for fid, row in rows.items():
        if row.status == "REPRODUCED":
            bugs += 1
            labels[fid] = f"Bug {bugs}"
        elif row.status != "FIXED":
            others += 1
            labels[fid] = f"Finding {others}"

    findings: list[Finding] = []
    for finding_id, label in labels.items():
        row = rows[finding_id]
        number, status = int(row.number), row.status
        block_title, block = entries.get(number, ("", ""))
        current = current_result(block)
        block = unfenced(current)
        record = _issue_record(read, work_dir, finding_id) if read and status in IMPACT_STATUSES else {}
        short, caveat = items.get(finding_id, (None, None))
        rating = rated.get(finding_id, Rating())
        findings.append(
            Finding(
                entry=number,
                id=finding_id,
                status=status,
                title=_references(_clean_title(block_title or _text(record.get("title")) or label, finding_id), labels),
                heading=block_title,
                short_title=_references(_clean_title(short, finding_id), labels) if short else None,
                caveat=_references(caveat, labels) if caveat else None,
                severity=rating.severity,
                reasoning=_references(rating.reasoning, labels) if rating.reasoning else None,
                likelihood=rating.likelihood if status == "REPRODUCED" else None,
                conditions=_references(rating.conditions, labels) if rating.conditions else None,
                label=label,
                legacy=legacy,
                ci_detail=label in ci_labels,
                prior=prior_report(block) if status in IMPACT_STATUSES else None,
                reproduction=(
                    "Previously reproduced" if "historical conclusion reused" in block else _reproduction(block)
                )
                if status == "REPRODUCED"
                else None,
                tests=_tests(work_dir, files[finding_id], record, current) if read and status == "REPRODUCED" else (),
            )
        )
    return FindingsView(
        tuple(findings),
        _references(takeaway, labels) if takeaway else None,
        tuple(_references(limit, labels) for limit in limits),
    )


# ── rendering ────────────────────────────────────────────────────────────────


def display_title(finding: Finding) -> str:
    """Keep conditions affecting applicability, including those at the end."""
    return finding.short_title or finding.title


def _clean_title(value: str, fid: str) -> str:
    title = " ".join(value.split())
    if title.startswith(fid) and (len(title) == len(fid) or title[len(fid)] in " :—–"):
        title = title[len(fid) :].lstrip(" :—–")
    return title or "See reproduction details"


def is_output(path: str) -> bool:
    """Captured output of a reproduction, as opposed to the test that produced it."""
    return path.lower().endswith(OUTPUT_SUFFIXES)


_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN_RE = re.compile(r"(`+).+?(?<!`)\1(?!`)")
_LINK_TARGET_RE = re.compile(r"\]\((<[^>\n]*>|[^)\s]+)\)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def map_prose(text: str, change: Callable[[str], str]) -> str:
    """Apply ``change`` to Markdown text outside fenced code and inline code.

    Commands in code are copied and run as written, so they keep their paths.
    """
    lines: list[str] = []
    fence: str | None = None
    for line in text.split("\n"):
        marker = _FENCE_RE.match(line)
        if marker is not None:
            char = marker.group(1)[0]
            if fence is None:
                fence = char
            elif fence == char:
                fence = None
            lines.append(line)
            continue
        if fence is not None:
            lines.append(line)
            continue
        pieces: list[str] = []
        start = 0
        for span in _CODE_SPAN_RE.finditer(line):
            pieces += [change(line[start : span.start()]), span.group(0)]
            start = span.end()
        pieces.append(change(line[start:]))
        lines.append("".join(pieces))
    return "\n".join(lines)


def absolute_links(text: str, root: Path) -> str:
    """Point relative link targets at ``root``, for a copy of a report kept outside it.

    Absolute targets, anchors and URLs are unchanged, so applying it twice is stable.
    """

    def anchor(match: re.Match[str]) -> str:
        target = match.group(1)
        inner = target[1:-1] if target.startswith("<") else target
        if not inner or inner.startswith(("/", "#")) or _SCHEME_RE.match(inner):
            return match.group(0)
        return f"](<{root.absolute().as_posix()}/{inner}>)"

    return map_prose(text, lambda prose: _LINK_TARGET_RE.sub(anchor, prose))


def _bug_heading(finding: Finding) -> str:
    # The classifier can shorten a title later. The heading and anchor always
    # use the title from confirmation so that links work even without ratings.
    return f"{finding.label}: {_inline(finding.title)}"


def entry_link(finding: Finding, *, local: bool = False) -> str:
    """Use one display number across all reports. Existing archives keep their entry anchors."""
    label = finding.label or f"Finding {finding.entry}"
    if finding.ci_detail:
        return f"[{label}](ci-report.md#{heading_anchor(label)})"
    if finding.legacy:
        anchor = entry_anchor(finding.entry, finding.heading)
    elif finding.status == "REPRODUCED":
        anchor = heading_anchor(html.unescape(_bug_heading(finding)))
    else:
        return f"[{label}](index.md#evidence-by-finding)"
    return f"[{label}]({'' if local else REPORT}#{anchor})"


def headline(view: FindingsView) -> str:
    confirmed = view.count("REPRODUCED")
    if confirmed == 0:
        return "no confirmed bugs"
    return f"{confirmed} confirmed {'bug' if confirmed == 1 else 'bugs'}"


# Presentation order is independent of the order in the confirmation report.
_GROUPS = (
    ("NEW", "Newly identified bugs", "newly identified"),
    ("PARTIALLY KNOWN", "Partially known bugs", "partially known"),
    ("KNOWN-unfixed", "Previously reported, unfixed bugs", "reported upstream but unfixed"),
    ("UNKNOWN", "Bugs with unknown prior-report status", "with unknown prior-report status"),
    ("KNOWN-fixed", "Already fixed upstream", "already fixed upstream"),
)


def novelty(prior: Prior | None) -> str:
    if prior is None:
        return "UNKNOWN"
    if prior.novelty != "KNOWN":
        return prior.novelty
    if prior.fixed is None:
        return "UNKNOWN"
    return "KNOWN-fixed" if prior.fixed else "KNOWN-unfixed"


def render(view: FindingsView) -> list[str]:
    """Group only reproduced bugs by novelty. Others keep their own status."""
    lines: list[str] = []
    confirmed: dict[str, list[Finding]] = {}
    hidden: list[Finding] = []
    for finding in view.impact:
        if finding.status == "REPRODUCED":
            confirmed.setdefault(novelty(finding.prior), []).append(finding)
        else:
            hidden.append(finding)

    if confirmed:
        counts = " · ".join(f"{len(confirmed[key])} {label}" for key, _, label in _GROUPS if key in confirmed)
        lines += [f"**{counts}**", ""]
        bugs = [f for group in confirmed.values() for f in group]
        if all(f.severity in SEVERITIES for f in bugs):
            lines += [" · ".join(_tier_count(bugs, t) for t in SEVERITIES if any(f.severity == t for f in bugs)), ""]
    if view.takeaway:
        lines += [_inline(view.takeaway), ""]
    for key, heading, _ in _GROUPS:
        if key in confirmed:
            lines += [f"## {heading}", "", *_bug_table(confirmed[key], likelihood=any(f.likelihood for f in view.bugs))]

    if hidden:
        lines += ["## Other findings", "", "| ID | Status | Severity | Finding | Limitation |", "|---|---|---|---|---|"]
        for finding in hidden:
            masked = finding.status == "MASKED"
            status = "Masked" if masked else "Environment limited"
            limit = finding.caveat or ("Impact currently masked" if masked else "Could not reproduce here")
            lines.append(
                f"| {entry_link(finding)} | {status} | {finding.severity or NONE} | "
                f"{_cell(display_title(finding))} | {_cell(limit)} |"
            )
        lines.append("")
    if view.others:
        lines += ["## Other results", ""]
        groups: dict[str, list[Finding]] = {}
        for finding in view.others:
            groups.setdefault(_OTHER_STATUS.get(finding.status, finding.status.lower()), []).append(finding)
        for label, members in groups.items():
            lines.append(f"- {label.capitalize()} — " + ", ".join(entry_link(finding) for finding in members))
        lines.append("")

    if view.limits:
        lines += ["## Validation limits", ""]
        lines += [f"- {_inline(limit)}" for limit in view.limits]
        lines.append("")
    return lines


def _tier_count(bugs: list[Finding], tier: str) -> str:
    """For example ``7 Critical (2 high likelihood)``."""
    members = [f for f in bugs if f.severity == tier]
    likely = sum(f.likelihood == "High" for f in members)
    return f"{len(members)} {tier}" + (f" ({likely} high likelihood)" if likely else "")


def _bug_table(findings: list[Finding], *, likelihood: bool) -> list[str]:
    columns = ["ID", "Severity", *(["Likelihood"] if likelihood else []), "Finding", "Reproduction"]
    references = any(f.prior and f.prior.novelty in {"KNOWN", "PARTIALLY KNOWN"} for f in findings)
    if references:
        columns.append("Prior report")
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for finding in findings:
        cells = [
            entry_link(finding),
            finding.severity or NONE,
            *([finding.likelihood or NONE] if likelihood else []),
            _cell(display_title(finding)),
            _reproduction_cell(finding),
        ]
        if references:
            cells.append(_prior_label(finding.prior))
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _reproduction_cell(finding: Finding) -> str:
    method = finding.reproduction or "Reproduced"
    return _test_link(finding, method) if finding.tests else method


def _bug_details(body: str, labels: dict[str, str]) -> str:
    """Show the current explanation and exact commands. Keep worker notes in the record."""
    body = current_result(body)
    lines: list[str] = []
    fence = ""
    skip_level = 0
    for line in body.splitlines():
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            if not skip_level:
                lines.append(line)
            continue
        if marker := _FENCE_RE.match(line):
            fence = marker[1]
            if not skip_level:
                lines.append(line)
            continue
        if heading := re.match(r"^(#{2,6})\s+(.+)", line):
            level = len(heading[1])
            if heading[2].strip() == "Challenger agreement":
                break
            if level <= skip_level:
                skip_level = 0
            if not skip_level and heading[2].strip().lower() in {
                "supporting evidence",
                "developer intent",
                "developer intent investigation",
                "checklist",
                "model checking",
                "debate addendum",
                "validation limits",
            }:
                skip_level = level
        if skip_level or re.match(
            r"(?i)^\s*[-*]?\s*(?:\*\*)?(?:Finding ID|Status|Title|Source|Novelty|Files|Persistence|Debate|Transcript|Repair request)(?:\*\*)?:",
            line,
        ):
            continue
        if line.startswith("- **Location**:"):
            line = line.removeprefix("- ")
        if re.match(r"^#{2,6}\s+(MC|CR)-", line):
            continue
        lines.append(line)

    text = "\n".join(lines).strip()
    if text == "---" or text.endswith("\n---"):
        text = text.removesuffix("---").rstrip()
    return _references(text, labels)


def _references(text: str, labels: dict[str, str]) -> str:
    """Replace references in prose, leaving literal commands and evidence paths intact."""

    def public_name(match: re.Match[str]) -> str:
        return labels.get(match[0], match[0])

    return map_prose(text, lambda prose: re.sub(r"(?<![\w/.-])(?:MC|CR)-[\w-]+(?![\w/-])", public_name, prose))


def ci_finding_details(report: str, view: FindingsView) -> list[str]:
    """Explain CI failures and warnings whose evidence is outside the reproduced bug list."""
    entries = _entries(report)
    labels = {f.id: f.label for f in view.findings}
    lines: list[str] = []
    for finding in view.impact:
        if finding.status not in {"ENV_LIMITED", "MASKED"}:
            continue
        status = "Environment limited" if finding.status == "ENV_LIMITED" else "Masked"
        body = _bug_details(entries[finding.entry][1], labels)
        lines += [
            f"## {finding.label}",
            "",
            f"**{status}** · {_inline(display_title(finding))}",
            "",
            body,
            "",
        ]
    return lines


def render_confirmation(name: str, report: str, view: FindingsView) -> str:
    """The public bug list and its details contain only demonstrated consequences."""
    bugs = view.bugs
    lines = [f"# Confirmed bugs — {_inline(name)}", ""]
    incomplete = view.count("INCOMPLETE", "PENDING REPAIR") > 0
    if not bugs:
        message = (
            "Confirmation is incomplete and no bugs have been confirmed yet."
            if incomplete
            else "No bugs were confirmed in this revision."
        )
        return "\n".join([*lines, message, ""])
    fixed = sum(novelty(f.prior) == "KNOWN-fixed" for f in bugs)
    suffix = f", including {fixed} already fixed upstream" if fixed else ""
    scope = "so far" if incomplete else "in this revision"
    ratings = [f.severity for f in bugs]
    totals = ", ".join(f"{ratings.count(t)} {t}" for t in SEVERITIES if t in ratings)
    breakdown = f" ({totals})" if totals and all(ratings) else ""
    lines += [
        f"Specular confirmed {len(bugs)} {'bug' if len(bugs) == 1 else 'bugs'}{breakdown} {scope}{suffix}.",
        "",
    ]
    # Confirmation can run on its own. Add the final columns only when
    # classification supplied ratings or impact explanations.
    classified = any(f.severity or f.reasoning for f in bugs)
    columns = ["Bug", "What happens", "Reproduction"]
    likelihood = any(f.likelihood for f in bugs)
    if classified:
        columns += ["Severity", *(["Likelihood"] if likelihood else []), "Why it matters"]
    lines += ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for f in bugs:
        cells = [entry_link(f, local=True), _cell(display_title(f)), _reproduction_cell(f)]
        if classified:
            cells += [f.severity or "Unassessed", *([f.likelihood or NONE] if likelihood else [])]
            cells.append(_cell(f.reasoning or NONE))
        lines.append("| " + " | ".join(cells) + " |")
    labels = {f.id: f.label for f in view.findings}
    # Legacy confirmation inputs can still contain preliminary ratings.
    entries = _entries(without_severity_fields(report))
    for f in bugs:
        lines += ["", f"## {_bug_heading(f)}", ""]
        if f.prior and f.prior.novelty in {"KNOWN", "PARTIALLY KNOWN"}:
            lines += [f"**Prior report** · {_prior_label(f.prior)}", ""]
            for label, part in (("Already known", f.prior.known_part), ("New here", f.prior.new_part)):
                if part:
                    lines += [f"**{label}** · {_inline_prose(_references(part, labels))}", ""]
        if f.likelihood:
            needs = f" · {_inline_prose(f.conditions)}" if f.conditions else ""
            lines += [f"**Likelihood** · {f.likelihood}{needs}", ""]
        if f.caveat:
            # The likelihood line already says what the bug needs.
            label = "Limits" if f.likelihood else "Conditions"
            lines += [f"**{label}** · {_inline(f.caveat)}", ""]
        details = _bug_details(entries.get(f.entry, ("", ""))[1], labels)
        if details:
            lines.append(details)
        if f.tests:
            lines += ["", f"**Reproduction test** · {_test_link(f)}"]
    return "\n".join(lines).rstrip() + "\n"


def _test_link(finding: Finding, label: str | None = None) -> str:
    """Link the test a developer would run first, a runner script when there is one, by its name.

    The output index lists the remaining files.
    """
    if not finding.tests:
        return NONE
    first = next((path for path in finding.tests if path.endswith(".sh")), finding.tests[0])
    name = first.rsplit("/", 1)[-1].removeprefix(f"test_bug{finding.id}_")
    return f"[{_cell(label or name)}](<{first}>)"


def _prior_label(prior: Prior | None) -> str:
    if prior is None or prior.novelty == "UNKNOWN":
        return NONE
    if prior.novelty == "NEW":
        return "None found"
    partial = prior.novelty == "PARTIALLY KNOWN"
    label = "Partly reported" if partial else "Reported"
    if prior.url:
        match = re.search(r"github\.com/[^/\s]+/[^/\s]+/(?:issues|pull)/(\d+)", prior.url)
        label = f"[#{match.group(1)}](<{prior.url}>)" if match else f"[{label}](<{prior.url}>)"
        if partial and match:
            label += " · Partly reported"
    if prior.fixed is True:
        return f"{label} · Fixed"
    if prior.fixed is False:
        return f"{label} · Unfixed"
    return label


def current_result(block: str) -> str:
    """Earlier repair evidence cannot supply a missing result in the latest round."""
    markers = re.finditer(
        r"(?m)^(?:## Phase 4 confirmation after repair round \d+|Result after repair round \d+:"
        r"|#{2,6} Final confirmation after debate)[ \t]*$",
        unfenced(block, keep_offsets=True),
    )
    start = max((marker.end() for marker in markers), default=0)
    return block[start:]


def _reproduction_section(block: str) -> str:
    """Keep literal commands, ignoring headings printed inside a code block."""
    prose = unfenced(block, keep_offsets=True)
    prose = re.split(r"(?im)^#{2,6} Challenger agreement[ \t]*$", prose, maxsplit=1)[0]
    headings = re.finditer(r"(?im)^#{2,6} Reproduction(?: result)?[ \t]*$", prose)
    start = max((heading.end() for heading in headings), default=0)
    if not start:
        return ""
    end = re.search(r"(?m)^(?:#{1,6} |-[ \t]*\*\*Files\*\*:)", prose[start:])
    return block[start : start + end.start() if end else len(prose)]


def _reproduction(block: str) -> str | None:
    """Read only the latest confirmation's explicit, successful trial rows.

    Control runs and earlier attempts cannot establish the method used to
    reproduce the defect. Older reports still have their narrative caveats.
    """
    results = _reproduction_section(block)
    tables = re.findall(
        r"(?m)^\| *Method *\| *Reproduced *\|[ \t]*\n"
        r"\| *:?-{3,}:? *\| *:?-{3,}:? *\|[ \t]*\n((?:^\|.*\|[ \t]*(?:\n|$))+)",
        results,
    )
    if len(tables) != 1:
        return None
    successful: set[str] = set()
    for line in tables[0].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2 or cells[0] not in _METHODS:
            continue
        method, result = cells
        if result == "Yes":
            successful.add(method)
        elif match := re.fullmatch(r"(0|[1-9]\d{0,8})/([1-9]\d{0,8})", result):
            hits, trials = int(match[1]), int(match[2])
            if 0 < hits <= trials:
                successful.add(method)
    # The detail section preserves the full trial table and any controls.
    return next((method for method in _METHODS if method in successful), None)


def _entries(report: str) -> dict[int, tuple[str, str]]:
    matches = list(_ENTRY_RE.finditer(unfenced(report, keep_offsets=True)))
    entries: dict[int, tuple[str, str]] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(report)
        entries.setdefault(int(match.group(1)), (match.group(2).strip(), report[match.end() : end]))
    return entries


def _ratings(text: str, links: dict[str, str]) -> dict[str, Rating]:
    ratings: dict[str, Rating] = {}
    # Read the same section that severity_report_issue validated. Older
    # table-only records may omit this heading.
    text = re.split(r"(?m)^[ \t]*## Per-entry classification[ \t]*$", text)[-1]
    width = 0  # columns in the current table, or 0 outside it
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            width = 0
            continue
        row = line.strip().removeprefix("|").removesuffix("|")  # keep an empty last cell
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", row, maxsplit=max(width - 1, 0))]
        if cells[:4] == SEVERITY_COLUMNS[:4]:
            # Earlier versions had no likelihood, and could leave a pipe unescaped in Reasoning.
            width = len(SEVERITY_COLUMNS) + (len(LIKELIHOOD_COLUMNS) if cells[5:] == LIKELIHOOD_COLUMNS else 0)
            continue
        if width and len(cells) == width and cells[0].isdigit():
            severity, reasoning = cells[3], cells[4].replace(r"\|", "|")
            likelihood, conditions = cells[5:] or (NONE, NONE)
            rating = Rating(
                severity if severity in SEVERITIES else None,
                reasoning,
                likelihood if likelihood in LIKELIHOODS else None,
                conditions.replace(r"\|", "|") if conditions != NONE else None,
            )
            ratings.setdefault(links.get(cells[1], cells[1]), rating)
    return ratings


def _fragment(fragment: str | None) -> tuple[dict[str, tuple[str | None, str | None]], str | None, tuple[str, ...]]:
    """Short title and caveat per finding ID, the opening sentences, and the run-wide limits."""
    if not fragment:
        return {}, None, ()
    findings = re.search(r"(?m)^## Findings\s*$", fragment)
    limits = re.search(r"(?m)^## Validation limits\s*$", fragment)
    if findings is None or limits is None:
        return {}, None, ()
    takeaway = " ".join(fragment[: findings.start()].split()) or None
    items: dict[str, tuple[str | None, str | None]] = {}
    for line in _bullets(fragment[findings.end() : limits.start()]):
        match = _FRAGMENT_ITEM_RE.match(line)
        if match is None:
            continue
        title = " ".join((match.group("title") or "").split()) or None
        caveat = re.search(r"Caveat:\s*(.*?)\s*$", match.group("rest"))
        # Earlier classifiers used Evidence for the same finding-specific qualifications.
        if not caveat:
            caveat = re.search(r"Evidence:\s*(.*?)\s*$", match.group("rest"))
        items[match.group("id")] = (title, caveat.group(1).rstrip(".").strip() or None if caveat else None)
    limits_text = fragment[limits.end() :]
    limit_lines = [re.sub(r"^[-*+]\s+", "", line) for line in _bullets(limits_text)]
    if not limit_lines:
        limit_lines = [" ".join(limits_text.split())]
    return items, takeaway, tuple(line for line in limit_lines if line and not _NO_LIMITS_RE.fullmatch(line))


def _bullets(text: str) -> list[str]:
    """Top-level list items, each joined into one line with its wrapped continuation lines."""
    items: list[str] = []
    for line in text.splitlines():
        if re.match(r"^[ ]{0,3}[-*+]\s+\S", line):
            items.append(line.strip())
        elif items and line.strip() and line[:1].isspace():
            items[-1] += " " + line.strip()
        elif not line.strip() and items:
            continue
    return items


def reproduction_files(work_dir: Path, ids: set[str]) -> dict[str, list[Path]]:
    """Match shared and worker-local tests to their longest known finding ID."""
    results: dict[str, list[Path]] = {fid: [] for fid in ids}
    if not ids or work_dir.is_symlink():
        return results

    def collect(directory: Path, owner: str | None) -> None:
        try:
            if directory.is_symlink() or not directory.is_dir():
                return
            for path in sorted(directory.iterdir()):
                if not path.name.startswith("test_bug") or path.is_symlink() or not path.is_file():
                    continue
                stem = path.name.removeprefix("test_bug")
                if owner is not None:
                    if stem.startswith(owner + "_"):
                        results[owner].append(path)
                    continue
                # IDs may contain underscores. MC-1_followup must not supply
                # the evidence for MC-1 when both appear in the report.
                while "_" in stem:
                    stem = stem.rsplit("_", 1)[0]
                    if stem in ids:
                        results[stem].append(path)
                        break
        except OSError:
            return

    collect(work_dir / "repro", None)
    root = work_dir / "confirmation"
    if not root.is_symlink():
        for fid in ids:
            if not (root / fid).is_symlink():
                collect(root / fid / "repro", fid)
    return results


def _tests(work_dir: Path, files: list[Path], record: dict[str, object], block: str) -> tuple[str, ...]:
    """The current report's reproduction command takes precedence over older artifacts."""
    available = [
        p.relative_to(work_dir).as_posix()
        for p in files
        if not is_output(p.name) and _TEST_PATH_RE.fullmatch(f"repro/{p.name}")
    ]
    section = _reproduction_section(block)
    names = {name.rstrip(".") for name in re.findall(r"test_bug[A-Za-z0-9._-]+", section)}
    if names:
        mentioned = [path for path in available if Path(path).name in names]
        explicit = [
            path
            for path in mentioned
            if path in section and not any(other.endswith("/" + path) and other in section for other in mentioned)
        ]
        return tuple(explicit or mentioned)
    cited = [path for path in _evidence_paths(record.get("evidence")) if path in available]
    return tuple(cited or available)


def _issue_record(read: Reader, work_dir: Path, finding_id: str) -> dict[str, object]:
    text = _optional(read, work_dir / "confirmation" / finding_id / "issue.json")
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("id") not in (None, finding_id):
        return {}
    return data


_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
_CLAIM_FIELD_RE = re.compile(r"(?i)(?<![^\s(;,])[*_]*(cite|known|new|fix[- ]status)[*_]*:[*_]*")
# A blank line, or the start of a bullet, heading, table, quote or verdict.
_NEW_BLOCK_RE = re.compile(r"(?i)[ \t]*(?:$|[\r\n]|[-*+#>|]|VERDICT[ \t]*:)")


def _unclosed(text: str) -> bool:
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
    return depth > 0


def _claim_parts(details: str) -> tuple[str | None, str | None]:
    """The known and new parts of ``(cite: …; known: …; new: …)``.

    Both are free text. When it is unclear where a part starts or ends, return
    neither: a missing part is better than one under the wrong label.
    """
    details = details.strip()
    # Labels and parentheses inside code belong to the text. Positions stay the same.
    prose = _INLINE_CODE_RE.sub(lambda code: "x" * len(code[0]), details)
    start, end = 0, len(details)
    if prose.startswith("("):
        # The last unmatched parenthesis closes the claim; a note may follow it.
        start, end, depth = 1, 0, 0
        for index, char in enumerate(prose[1:], 1):
            if char == "(":
                depth += 1
            elif char == ")" and depth:
                depth -= 1
            elif char == ")":
                end = index
        if not end:
            return None, None
    fields = list(_CLAIM_FIELD_RE.finditer(prose, start, end))
    names = [field[1].lower() for field in fields]
    if not fields or names.count("known") > 1 or names.count("new") > 1:
        return None, None
    # A label right after a word, as in "the flag new: true", may belong to the text.
    if any(re.search(r"\w[ \t]*$", prose[start : field.start()]) for field in fields):
        return None, None
    ends = [field.start() for field in fields[1:]] + [end]
    # An unclosed parenthesis means a label inside it cut the part short.
    if any(_unclosed(prose[field.end() : stop]) for field, stop in zip(fields, ends, strict=True)):
        return None, None
    parts = {
        name: details[field.end() : stop].strip(" \t;,") for name, field, stop in zip(names, fields, ends, strict=True)
    }
    return parts.get("known") or None, parts.get("new") or None


def prior_report(block: str) -> Prior | None:
    """The entry's last Novelty claim: NEW, PARTIALLY KNOWN with its citation, or KNOWN with its citation and fix status."""
    claims = list(re.finditer(r"(?im)^\s*-?\s*\*\*Novelty\*\*:\s*([^\r\n]+)", block))
    if not claims:
        return None
    claim = claims[-1][1]
    match = re.match(r"\s*(NEW|KNOWN|UNKNOWN|PARTIALLY[ -]KNOWN)(?:-(fixed|unfixed))?\b", claim, re.IGNORECASE)
    if match is None:
        return None
    novelty = match.group(1).upper().replace("-", " ")
    if novelty in {"NEW", "UNKNOWN"}:
        return Prior(novelty)
    # A URL in backticks, bold or at a sentence end must not keep that punctuation.
    urls = [url.rstrip("`*_.'\"!?") for url in _URL_RE.findall(claim)]
    url = next((u for u in urls if re.search(r"/(?:issues|pull)/\d+$", u)), urls[0] if urls else None)
    if novelty == "PARTIALLY KNOWN":
        # Confirmation counts a partial claim without a citation as UNKNOWN; so does the summary.
        if not re.search(r"(?i)cite:\s*\S", claim):
            return Prior("UNKNOWN")
        if not _NEW_BLOCK_RE.match(re.sub(r"^\r?\n", "", block[claims[-1].end() :])):
            return Prior(novelty, url)  # the claim continues on the next line, so its parts are cut off
        known, new = _claim_parts(claim[match.end() :])
        return Prior(novelty, url, known_part=known, new_part=new)
    if not url and re.search(r"(?i)cite:\s*run/", claim):
        # A previous Specular run provides no evidence of an upstream report.
        return Prior("UNKNOWN")
    state = (match.group(2) or "").lower()
    if not state:
        stated = re.search(r"(?i)fix[- ]status:\s*([a-z-]+)", claim)
        state = stated.group(1).lower() if stated else ""
    fixed = True if state == "fixed" else False if state in {"unfixed", "open", "not-fixed"} else None
    if fixed:
        url = next((u for u in urls if re.search(r"/pull/\d+$", u)), url)
    return Prior("KNOWN", url, fixed)


def _evidence_paths(value: object) -> list[str]:
    paths: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and isinstance(item.get("path"), str):
            paths.append(item["path"])
    return paths


def _optional(read: Reader, path: Path) -> str | None:
    try:
        return read(path)
    except (OSError, UnicodeError):
        return None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _rank(finding: Finding) -> tuple[int, int, int, int]:
    severity = SEVERITIES.index(finding.severity) if finding.severity in SEVERITIES else len(SEVERITIES)
    likelihood = LIKELIHOODS.index(finding.likelihood) if finding.likelihood in LIKELIHOODS else len(LIKELIHOODS)
    return severity, likelihood, ("REPRODUCED", "ENV_LIMITED", "MASKED").index(finding.status), finding.entry


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("<", "&lt;").replace("[", "\\[").replace("]", "\\]")


def _inline(text: str) -> str:
    """One line of reader text: no raw HTML, links, headings or table breaks."""
    return _escape(" ".join(text.split()))


def _inline_prose(text: str) -> str:
    """Like ``_inline``, but code such as ``List<T>`` stays exactly as written, since escapes show literally there."""
    line = re.sub(r"[\r\n]+", " ", text.strip())
    pieces: list[str] = []
    start = 0
    for code in _INLINE_CODE_RE.finditer(line):
        pieces += [_escape(re.sub(r"\s+", " ", line[start : code.start()])), code[0]]
        start = code.end()
    return "".join([*pieces, _escape(re.sub(r"\s+", " ", line[start:]))])


def _cell(text: str) -> str:
    return _inline(text).replace("|", "\\|")
