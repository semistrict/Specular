"""Shared structure of the final confirmation and severity reports."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

SEVERITIES = ("Critical", "High", "Medium", "Low")
LIKELIHOODS = ("High", "Medium", "Low")
SEVERITY_COLUMNS = ["Entry", "Finding", "Status", "Severity", "Reasoning"]
LIKELIHOOD_COLUMNS = ["Likelihood", "Conditions"]
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
IMPACT_STATUSES = frozenset({"REPRODUCED", "MASKED", "ENV_LIMITED"})
_REPORT_STATUSES = (
    "PENDING REPAIR",
    "FALSE POSITIVE",
    "NEEDS MORE INFO",
    "ENV_LIMITED",
    "REPRODUCED",
    "INCOMPLETE",
    "DEFERRED",
    "DROPPED",
    "FIXED",
    "MASKED",
)


# Classification and repair need every entry, including ones omitted from the
# public reports. Older runs stored the same records in the visible Markdown.
CONFIRMATION = ".confirmed-bugs.md"
CLASSIFICATION = ".bug-severity.md"


def record_path(work: Path, filename: str) -> Path:
    """Choose the canonical input. Leave unsafe paths for the caller to reject."""
    record = work / filename
    return record if record.is_symlink() or record.exists() else work / filename.removeprefix(".")


class ConfirmationEntry(NamedTuple):
    number: str
    rendered_status: str
    status: str


def confirmation_entries(content: str) -> dict[str, ConfirmationEntry] | None:
    # Only the disposition table counts; a table quoted inside Entry evidence does not.
    first_detail = re.search(r"(?m)^##\s+(?:Bug|Entry)\s+\d+\s*:", content)
    lines = content[: first_detail.start() if first_detail else len(content)].splitlines()
    # The legacy single-agent writer also emitted a three-column table.
    # Both formats carry the same entry number, stable ID and full status.
    formats = (["Entry", "Finding", "Status", "Counts as final bug?"], ["Bug", "Finding", "Status"])
    headers = []
    for index, line in enumerate(lines):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.lstrip().startswith("|") and cells in formats:
            headers.append((index, len(cells)))
    if len(headers) != 1:
        return None
    start, width = headers[0]
    if start + 1 >= len(lines):
        return None
    separator = [cell.strip() for cell in lines[start + 1].strip().strip("|").split("|")]
    if len(separator) != width or any(re.fullmatch(r":?-{3,}:?", cell) is None for cell in separator):
        return None
    entries: dict[str, ConfirmationEntry] = {}
    numbers: set[str] = set()
    for line in lines[start + 2 :]:
        if not line.strip():
            break
        if not line.lstrip().startswith("|"):
            return None
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != width or not re.fullmatch(r"[1-9][0-9]*", cells[0]) or cells[0] in numbers:
            return None
        finding_id = cells[1]
        if _FINDING_ID_RE.fullmatch(finding_id) is None or finding_id in {".", ".."} or finding_id in entries:
            return None
        numbers.add(cells[0])
        status = next(
            (
                candidate
                for candidate in _REPORT_STATUSES
                if cells[2] == candidate or cells[2].startswith(f"{candidate} (")
            ),
            None,
        )
        if status is None:
            return None
        entries[finding_id] = ConfirmationEntry(cells[0], cells[2], status)
    return entries


def entry_anchor(number: int, title: str) -> str:
    """The anchor GitHub and common previews give the report heading ``## Entry N: title``.

    Lowercase the rendered text, drop punctuation other than ``-`` and ``_``, and
    turn each space into ``-`` (repeated hyphens are kept).
    """
    return heading_anchor(f"Entry {number}: {title}")


def heading_anchor(heading: str) -> str:
    text = re.sub(r"\\(.)", r"\1", " ".join(heading.split())).lower()
    return "".join(ch for ch in text if ch.isalnum() or ch in " -_").replace(" ", "-")


def unfenced(text: str, *, keep_offsets: bool = False) -> str:
    """Hide verbatim output from metadata searches, optionally preserving slice offsets."""
    fence = re.compile(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[`~]*[ \t]*$|\Z)")
    if keep_offsets:
        return fence.sub(lambda match: " " * len(match[0]), text)
    return fence.sub("", text)


def entry_links(confirmed: str) -> dict[str, str]:
    """Map each exact generated Markdown link to the corresponding stable ID."""
    entries = confirmation_entries(confirmed) or {}
    headings = dict(re.findall(r"(?m)^## Entry (\d+):[ \t]*(.*)$", unfenced(confirmed)))
    return {
        f"[{fid}](confirmed-bugs.md#{entry_anchor(int(row.number), headings[row.number])})": fid
        for fid, row in entries.items()
        if row.number in headings
    }


_PLACEHOLDERS = frozenset({"na", "none", "nil", "null", "tbd", "todo", "unknown", "unspecified", "notapplicable"})


def _is_placeholder(text: str) -> bool:
    """Whether a cell has no words, or only a common stand-in such as ``N/A``."""
    words = "".join(ch for ch in text if ch.isalnum()).lower()
    return not words or words in _PLACEHOLDERS


def severity_report_issue(report: str, confirmed: str, *, require_likelihood: bool = False) -> str | None:
    """Check the Phase 4b table and counts against Phase 4a, without re-rating any finding.

    Tables from earlier versions have no likelihood columns. They stay valid
    unless ``require_likelihood`` is set, as it is for a new classification.
    """
    expected = confirmation_entries(confirmed)
    if expected is None:
        return "cannot parse the disposition table in confirmed-bugs.md"
    lines = [line.strip() for line in report.splitlines()]
    summary, table = "## Summary", "## Per-entry classification"
    if lines.count(summary) != 1 or lines.count(table) != 1 or lines.index(summary) >= lines.index(table):
        return "has an invalid structure"
    start = lines.index(table)
    rows = [line for line in lines[start + 1 :] if line]
    if len(rows) < 2 or any(not row.startswith("|") or not row.endswith("|") for row in rows):
        return "requires a per-entry table"
    cells = [[part.strip() for part in re.split(r"(?<!\\)\|", row[1:-1])] for row in rows]
    full = SEVERITY_COLUMNS + LIKELIHOOD_COLUMNS
    allowed = [full] if require_likelihood else [full, SEVERITY_COLUMNS]
    if cells[0] not in allowed or any(len(row) != len(cells[0]) for row in cells):
        return f"requires these columns: {', '.join(full)}"
    if not all(re.fullmatch(r":?-{3,}:?", part) for part in cells[1]):
        return "has an invalid table separator"

    counts: Counter[str] = Counter()
    seen: set[str] = set()
    links = entry_links(confirmed)
    for number, cell, rendered, rating, reason, *extra in cells[2:]:
        fid = links.get(cell, cell)
        entry = expected.get(fid)
        if entry is None or fid in seen:
            return f"unknown or duplicate finding {fid!r}"
        seen.add(fid)
        if (number, rendered) != (entry.number, entry.rendered_status):
            return f"{fid}: Entry or Status differs from confirmed-bugs.md"
        if not reason:
            return f"{fid}: missing Reasoning"
        if entry.status in IMPACT_STATUSES:
            if rating not in SEVERITIES:
                return f"{fid}: expected Critical, High, Medium or Low"
            counts[rating] += 1
            counts["Reproduced bugs" if entry.status == "REPRODUCED" else "Severity-bearing findings"] += 1
        elif rating != "—":
            return f"{fid}: expected — for {entry.status}"
        else:
            counts["No-severity dispositions"] += 1
        if extra:
            likelihood, conditions = extra
            if entry.status != "REPRODUCED":
                if likelihood != "—":
                    return f"{fid}: expected Likelihood — for {entry.status}"
            elif likelihood not in LIKELIHOODS:
                return f"{fid}: expected Likelihood High, Medium or Low"
            elif _is_placeholder(conditions):
                return f"{fid}: missing Conditions"
    if missing := expected.keys() - seen:
        return f"missing classification for {', '.join(sorted(missing))}"

    counts["Total entries"] = len(expected)
    fields = ("Total entries", "Reproduced bugs", "Severity-bearing findings", *SEVERITIES, "No-severity dispositions")
    summary_lines = [line for line in lines[lines.index(summary) + 1 : start] if line]
    for key in fields:
        values = [line.partition(":")[2].strip() for line in summary_lines if line.startswith(f"- {key}:")]
        if values != [str(counts[key])]:
            return f"expected one summary line '- {key}: {counts[key]}'"
    if len(summary_lines) != len(fields):
        return "unexpected lines in the severity summary"
    return None


_SEVERITY_FIELD = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*)?severity(?:\*\*)?\s*:", re.I)
_LIKELIHOOD_FIELD = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*)?likelihood(?:\*\*)?\s*:", re.I)
_SEVERITY_RATING = re.compile(r"\bseverity(?:\*\*)?\s*:\s*[*` ]*(?:critical|high|medium|low)\b", re.I)
# A level followed by a noun, as in "high write contention" or "low-memory mode",
# describes what the bug needs. A rating ends there or goes on to give its reason.
_LIKELIHOOD_RATING = re.compile(
    r"""\blikelihood(?:\*\*)?\s*:\s*[*`\ ]*(?:high|medium|low)\b[*`]*[ \t]*
    (?:
        $ | [.,;:!?|()—–]
        | -+[ \t]
        | (?:[-/] | (?:to|or|and)[ ]) [ ]*(?:high|medium|low)\b
        | (?:because|since|as|due|given|when|if|unless|under|with|without|for|in)\b
    )""",
    re.I | re.M | re.X,
)


def contains_rating(text: str) -> bool:
    """Identify explicit severity or likelihood labels without treating ordinary words like 'high' as ratings."""
    return _SEVERITY_RATING.search(text) is not None or _LIKELIHOOD_RATING.search(text) is not None


def without_severity_fields(text: str) -> str:
    """Drop early ratings from all rounds, preserving fenced reproduction logs.

    A likelihood line without a rating stays, since it can describe the trigger.
    """
    lines: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        if fence:
            stripped = line.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif match := re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = match[1]
        elif (_SEVERITY_FIELD.match(line) and (contains_rating(line) or "**" in line or "—" in line)) or (
            _LIKELIHOOD_FIELD.match(line) and contains_rating(line)
        ):
            continue
        lines.append(line)
    return "".join(lines)


def clear_classification(work: Path) -> None:
    """Invalidate both results derived from a previous confirmation."""
    if work.is_symlink():
        raise OSError(f"refusing to clear classification through a symlink: {work}")
    for filename in (CLASSIFICATION, "bug-severity.md", ".summary-findings.md"):
        (work / filename).unlink(missing_ok=True)
