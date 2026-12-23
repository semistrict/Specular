#!/usr/bin/env python3
"""Specular phase launchers — Python framework (port of scripts/launch/launch_*.sh).

Each historical `launch_<phase>.sh` spawns one agent per target: parse args,
check prerequisites, build a per-phase prompt that defers to a skill, run the
agent adapter (throttled, in the background), then summarize. This module folds
that shared skeleton into one `Phase` base + a small subclass per phase, so the
`launch_<phase>.sh` scripts become thin shims (`exec python3 phaselib.py <phase>`).

Behavior is a faithful port of the original bash launchers; the phase logic is
covered by tests/unit and the end-to-end CLI chain by tests/e2e.

Usage:  python3 phaselib.py <phase> [options] "<target>" [...]
"""

from __future__ import annotations

import contextlib
import json
import locale
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, MutableMapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypedDict

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    # The launch shims execute this file by path. Later, bug confirmation
    # imports ``specular.phaselib`` from worker modules; keep both names bound to
    # this module so process-local launcher state is shared rather than copied.
    sys.modules["specular.phaselib"] = sys.modules[__name__]
import specular.progress as progress
from specular import brief as modeling_brief
from specular import (
    layout,
    model_backend,
    output_contract,
    policy_recovery,
    quota,
    rename_check,
    resumelib,
    runtime,
    stop_gate,
    tlc_tasks,
)
from specular.adapters.utils.event_stream import last_output_path
from specular.adapters.utils.final_answer import last_message_path, read_answer
from specular.adapters.utils.policy import POLICY_BLOCKED_RC
from specular.adapters.utils.sandbox import warn_unsupported as warn_unsandboxed_agents
from specular.adapters.utils.switches import exit_on_invalid as exit_on_invalid_switches
from specular.adapters.utils.switches import on as switch_on
from specular.adapters.utils.transient import AUTH_REFRESH_FAILURE_RC, STALL_TIMEOUT_RC, TRANSIENT_FAILURE_RC
from specular.agent_config import codex_profile_name_error
from specular.context_control import CONFIRMATION_YIELD_RC, CONTEXT_CONTROL_PHASES, TOOL_NAME
from specular.finding_reports import (
    CLASSIFICATION,
    CONFIRMATION,
    clear_classification,
    record_path,
    severity_report_issue,
    without_severity_fields,
)
from specular.notes import notes_section
from specular.output_index import (
    BYOM_REPORT_FILENAME,
    PIPELINE_LOG_ENV,
    duplicate_target_name,
    is_safe_target_name,
    write_target_index,
)
from specular.policy_recovery import Ladder, Step
from specular.prompts import render
from specular.resource_summary import (
    RESOURCE_INVOCATION_ENV,
    RESOURCE_PHASE_ENV,
    RESOURCE_ROOT_ENV,
    ResourceInvocationRecorder,
    _atomic_write,
    _read_safe_file,
    findings_fragment_issue,
    invalidate_summary,
    publish_classified_report,
    publish_confirmation,
    publish_findings_summary,
    write_unrated_report,
)
from specular.rules import rules_block, with_rules
from specular.skill_refs import materialize_skill_refs, prompt_skill_ids
from specular.snapshotlib import (
    SNAPSHOT_MODE_ENV,
    SOURCE_MAP,
    SnapshotError,
    load_sources,
    sanitize_snapshot_git_environment,
)
from specular.tlc_resources import (
    MEMORY_LIMIT_ENV,
    RUN_POLICY_FILENAME,
    SCOPE_ENV,
    WORKER_LIMIT_ENV,
    ResourceError,
    load_run_policy,
    parse_memory_limit,
    parse_worker_limit,
)

SCRIPT_DIR = Path(__file__).resolve().parent  # src/specular
SPECULAR_ROOT = SCRIPT_DIR.parent.parent
# the launch_*.sh shims and the agent adapters stay under scripts/launch/
LAUNCH_DIR = SPECULAR_ROOT / "scripts" / "launch"
AGENT_TERMINATION_GRACE_SECONDS = 2.0
MAX_DEBATE_ROUNDS = 5
DEFAULT_POLICY_RETRIES = 40
DEFAULT_TRANSIENT_RESUMES = 20
# A credential-refresh race clears on the next attempt; a dead login does not,
# so it must fail in bounded time instead of using the full transient budget.
AUTH_REFRESH_RESUMES = 2
# A hung CLI invocation is restarted in the same native session so stuck
# background tasks are dropped while preserving workspace files. Keep the cap
# small so a genuinely broken job fails fast instead of looping 20 times.
STALL_TIMEOUT_RESUMES = 3
# Minutes an agent turn may print nothing before it is stopped and resumed like
# a stall. Longer than the longest single wait the skills prescribe (1 hour).
DEFAULT_SILENCE_TIMEOUT = 70
# Length of one minute of --silence-timeout; tests shorten it.
SILENCE_MINUTE_SECONDS = 60.0
TRANSIENT_RESUME_BACKOFF_MAX_SECONDS = 60.0
BYOM_PATH_ENV = "SPECULAR_BYOM_PATH"

_RESOURCE_RECORDER: ResourceInvocationRecorder | None = None


def _byom_path() -> Path | None:
    raw = os.environ.get(BYOM_PATH_ENV)
    return Path(raw) if raw else None


def _resource_start_target(name: str, work_dir: Path) -> None:
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.start_target(name, work_dir)
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {name}: {exc}", file=sys.stderr)


def _resource_note_agent(
    work_dir: Path,
    log_file: Path,
    *,
    attempt: int = 1,
    archived_usage_path: Path | None = None,
) -> None:
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.note_agent(
                work_dir,
                log_file.with_suffix(".usage.json"),
                attempt=attempt,
                archived_usage_path=archived_usage_path,
            )
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {work_dir}: {exc}", file=sys.stderr)


def _resource_forget_agent(work_dir: Path, log_file: Path) -> None:
    """Drop a noted invocation whose agent never started; it has no usage to account for."""
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.forget_agent(work_dir, log_file.with_suffix(".usage.json"))
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {work_dir}: {exc}", file=sys.stderr)


def _resource_note_policy(work_dir: Path, event: str) -> None:
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.note_policy(work_dir, event)
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {work_dir}: {exc}", file=sys.stderr)


def _resource_pause_target(name: str) -> None:
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.pause_target(name)
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {name}: {exc}", file=sys.stderr)


def _resource_finish_target(name: str) -> None:
    if _RESOURCE_RECORDER is not None:
        try:
            _RESOURCE_RECORDER.finish_target(name)
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"WARNING: resource summary for {name}: {exc}", file=sys.stderr)


@dataclass
class PolicyRetryState:
    """Retry cursor and exact native session for one logical agent turn."""

    policy_attempt: int = 0
    transient_attempt: int = 0
    invocation_attempt: int = 0
    resume_state: Path | None = None
    retry_reason: str = "fresh"
    # Recovery-ladder position, and the step the next invocation takes.
    ladder: Ladder = field(default_factory=Ladder)
    policy_step: Step | None = None
    _lock: Any = field(default_factory=threading.Lock, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class _LaunchRequest:
    """One scheduler request with a single logical-turn retry ledger."""

    target: str
    rate_limit_attempt: int = 1
    policy_attempt: int = 0
    transient_attempt: int = 0
    invocation_attempt: int = 1
    retry_reason: str = "fresh"
    ready_at: float = 0.0
    policy_step: Step | None = None


@dataclass(frozen=True)
class _ReviewRetry:
    """How a policy-stopped review invocation continues."""

    retry: bool
    step: Step | None
    policy_attempt: int  # budget units spent once the retry starts
    compaction_failed: bool = False


@dataclass
class _PolicyTlcWait:
    """A policy-stopped turn whose running TLC tasks the scheduler lets finish."""

    agent: progress.RunningAgent
    deadline: float
    next_check: float
    retry_dropped: bool = False


_POLICY_RECOVERY_NOTE = """

## Continue After Provider Policy Interruption

The previous invocation was interrupted because the provider blocked a response under its content policy. Continue the same legitimate formal-verification task from the existing workspace. Inspect and preserve completed work, rephrase the blocked portion in neutral formal-verification terms, and complete every required deliverable for this phase. Do not repeat work that is already complete.
"""

_SESSION_RESUME_PROMPT = """Continue the current Specular task from this exact session. The previous invocation was interrupted by a temporary provider, capacity, or transport failure. Preserve completed work, inspect the current workspace, and finish every remaining deliverable. Do not restart completed analysis."""

_STALL_SESSION_RESUME_PROMPT = """Continue the current Specular task from this exact session. The previous invocation stalled with no progress and was restarted, which stopped any hung background tasks. Preserve valid files already written in the workspace, check any command output already captured, and finish every remaining deliverable without restarting completed work. If a build or test command hung waiting on terminal stdin or a background daemon (such as Gradle), rerun it non-interactively with `< /dev/null`, `--no-daemon`/`--console=plain` where applicable, and `timeout -k 10s <duration> ...`. Stop or cancel any lingering background tasks before emitting your final response."""

_MANUAL_SESSION_RESUME_PROMPT = """Continue the current Specular task from this exact session. The previous run ended before this work was accepted. Inspect the latest failure for this task in the pipeline log (`$SPECULAR_PIPELINE_LOG` when set) and any relevant `error.txt`. If artifact validation failed, fix the reported issues and recheck the required deliverables before submitting again; do not merely repeat the previous response. Preserve completed work, inspect the current workspace, and finish every remaining deliverable. Do not restart completed analysis."""

_POLICY_SESSION_RESUME_PROMPT = """Continue the same legitimate formal-verification task from this exact session. The previous response was interrupted by the provider's content policy. Preserve completed work, rephrase the interrupted portion in neutral formal-verification terms, and finish every remaining deliverable without restarting the phase."""

_POLICY_COMPACTED_RESUME_PROMPT = """Continue the same legitimate formal-verification task from this exact session. Its context was compacted after the provider's content policy interrupted a response. Preserve completed work, re-read the workspace files you need, rephrase the interrupted portion in neutral formal-verification terms, and finish every remaining deliverable without restarting the phase."""


def _policy_recovery_prompt(prompt: str) -> str:
    """Change a blocked request while retaining its phase contract."""
    return prompt.rstrip() + _POLICY_RECOVERY_NOTE


def _policy_runtime_files(log_file: Path, *extra: Path) -> list[Path]:
    """Launcher-owned files of one agent turn that never show agent progress."""
    return [
        log_file,
        last_message_path(log_file),
        log_file.with_suffix(".activity.jsonl"),
        log_file.with_suffix(".raw.json"),
        log_file.with_suffix(".usage.json"),
        _resume_state_path(log_file),
        policy_recovery.compaction_receipt(log_file),
        policy_recovery.compaction_log(log_file),
        *extra,
    ]


def _policy_compaction_archives(log_file: Path) -> tuple[Path, Path]:
    """Pseudo paths whose ``.attempt-N`` archives hold this turn's compaction receipts."""
    return policy_recovery.compaction_receipt(log_file), policy_recovery.compaction_log(log_file)


def _policy_plan(
    ladder: Ladder,
    *,
    spent: int,
    budget: int,
    resume_state: Path | None,
    adapter_name: str,
    codex_profile: str | None,
    snapshot: Callable[[], policy_recovery.Snapshot],
) -> Step | None:
    """The ladder's next step after a policy block; None ends recovery."""
    return ladder.plan(
        spent=spent,
        budget=budget,
        session=resume_state is not None and resume_state.is_file(),
        # `codex app-server` cannot select a Codex profile (native_compaction).
        can_compact=policy_recovery.can_compact(adapter_name) and not (adapter_name == "codex" and codex_profile),
        snapshot=snapshot,
    )


def _policy_retry_note(step: Step | None, ladder: Ladder) -> str:
    return f": {policy_recovery.step_label(step, ladder)}" if step is not None else ""


def _policy_stop_note(ladder: Ladder) -> str:
    if not ladder.stalled_out():
        return ""
    return (
        f"; stopping recovery: {policy_recovery.STALLED_CONVERSATION_LIMIT} fresh conversations "
        "in a row changed no workspace file"
    )


# A content-policy stop ends an agent turn, not the TLC tasks that turn started.
# Before the retry or teardown, wait for them as long as one wait_tlc call could
# have: long enough for typical checks to leave their results on disk, without
# holding the run indefinitely on a task with a long or disabled time budget.
POLICY_TLC_WAIT_SECONDS: float = tlc_tasks.MAX_WAIT_SECONDS
# Worker threads never see the main thread's Ctrl-C; this ends their waits instead.
_POLICY_TLC_WAIT_CANCEL = threading.Event()


class PolicyTlcWaitCancelled(BaseException):
    """The run was interrupted while a worker thread waited for its TLC tasks."""


@contextlib.contextmanager
def cancel_policy_tlc_waits_on_interrupt() -> Iterator[None]:
    """End worker threads' policy TLC waits when the code joining them is interrupted.

    Enter it inside a thread pool's ``with`` so it runs before the pool joins.
    """
    _POLICY_TLC_WAIT_CANCEL.clear()
    try:
        yield
    except (KeyboardInterrupt, SystemExit):
        _POLICY_TLC_WAIT_CANCEL.set()
        raise


def _wait_policy_tlc(name: str, work_dir: Path, log: Path) -> None:
    """Wait (bounded) for the running TLC tasks owned by a policy-stopped turn."""
    if _POLICY_TLC_WAIT_CANCEL.is_set():
        raise PolicyTlcWaitCancelled
    live = tlc_tasks.live_owned_tasks(work_dir, log)
    if not live:
        return
    print(f"[{_ts()}] {name}: waiting for {len(live)} running TLC task(s) to finish before continuing", flush=True)
    left = tlc_tasks.wait_owned_tasks(work_dir, log, POLICY_TLC_WAIT_SECONDS, _POLICY_TLC_WAIT_CANCEL)
    if _POLICY_TLC_WAIT_CANCEL.is_set():
        # Do not start another attempt; the caller's cleanup stops what is left.
        print(f"[{_ts()}] {name}: TLC wait cancelled by the interrupt", flush=True)
        raise PolicyTlcWaitCancelled
    print(f"[{_ts()}] {name}: TLC wait over ({len(left)} task(s) still running)", flush=True)


def _parse_policy_retries(raw: str) -> int:
    """Parse a continuation count shared by pipeline, phases, and reviews."""
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("expected a non-negative integer")
    return int(raw)


def _parse_transient_resumes(raw: str) -> int:
    """Parse a transient native-session continuation count."""
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("expected a non-negative integer")
    return int(raw)


def _parse_silence_timeout(raw: str) -> int:
    """Parse the silence timeout in whole minutes; 0 turns it off."""
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("expected a non-negative integer")
    return int(raw)


def _start_silence_clock(log_file: Path, silence_timeout: int) -> float:
    """Arm the last-output file of the invocation about to start; return the clock's start."""
    if silence_timeout > 0:
        with contextlib.suppress(OSError):
            last_output_path(log_file).touch()
    return time.time()


def _silence_expired(log_file: Path, work_dir: Path, since: float, silence_timeout: int) -> tuple[bool, float]:
    """Whether the agent printed nothing for ``silence_timeout`` minutes, and the clock's new start.

    The clock runs from the later of ``since`` and the CLI's last output. An
    agent is never stopped while the turn owns a live TLC task, since a
    model-checking run can keep it quiet for a long time without anything being
    stuck; the clock then starts again from the moment the check found the task.
    """
    if silence_timeout <= 0:
        return False, since
    with contextlib.suppress(OSError):
        since = max(since, last_output_path(log_file).stat().st_mtime)
    now = time.time()
    if now - since < silence_timeout * SILENCE_MINUTE_SECONDS:
        return False, since
    if tlc_tasks.live_owned_tasks(work_dir, log_file):
        return False, now
    return True, since


def _silence_note(silence_timeout: int) -> str:
    return f"no agent output for {silence_timeout} min; stopping the agent"


def _wait_blocking_turn(
    proc: subprocess.Popen[bytes], name: str, log_file: Path, work_dir: Path, since: float, silence_timeout: int
) -> int:
    """Wait for a blocking turn's exit status; 81 when the silence timeout stopped it."""
    try:
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                return proc.wait(timeout=1.0)
            silenced, since = _silence_expired(log_file, work_dir, since, silence_timeout)
            if silenced:
                # Exit 81 resumes the session like an adapter watchdog's stall.
                print(f"[{_ts()}] {name}: {_silence_note(silence_timeout)}", flush=True)
                _terminate_process_tree(proc)
                return STALL_TIMEOUT_RC
    except BaseException:
        proc.kill()  # as subprocess.run did: an interrupted wait never leaves the adapter behind
        raise


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Stop a child of this process together with all its descendants.

    A blocking turn shares the phase's process group, so signals sent to the
    phase also reach it; it cannot be stopped alone with killpg the way a
    background agent is (see Phase._terminate_processes).
    """
    parents = stop_gate._ps_ppid_map()
    pids = [proc.pid]
    for pid in pids:
        pids.extend(child for child, parent in parents.items() if parent == pid and child not in pids)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + AGENT_TERMINATION_GRACE_SECONDS
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    proc.wait()


def _resume_state_path(log_file: Path) -> Path:
    return log_file.with_suffix(".resume.json")


def _attempt_path(path: Path, attempt: int) -> Path:
    return path.with_name(f"{path.stem}.attempt-{attempt}{path.suffix}")


def _archive_attempt(paths: tuple[Path, ...], attempt: int) -> dict[Path, Path]:
    """Keep failed invocation evidence before an adapter truncates its logs."""
    archived: dict[Path, Path] = {}
    for path in paths:
        if path.is_file():
            destination = _attempt_path(path, attempt)
            try:
                os.replace(path, destination)
            except OSError:
                continue
            archived[path] = destination
    return archived


def _clear_attempt_archives(paths: tuple[Path, ...]) -> None:
    """Drop stale retry evidence when a new logical turn reuses its log path."""
    for path in paths:
        for archived in path.parent.glob(f"{path.stem}.attempt-*{path.suffix}"):
            with contextlib.suppress(OSError):
                archived.unlink()


def _clear_resume_state(path: Path) -> None:
    """Remove an earlier logical turn's exact-session binding or fail closed."""
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"cannot clear stale resume state {path}: {exc}") from exc
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"cannot verify cleared resume state {path}: {exc}") from exc
    raise RuntimeError(f"stale resume state still exists after removal: {path}")


def _seed_resume_state(source: Path, destination: Path) -> None:
    """Bind a new logical turn to an earlier turn's exact native session."""
    try:
        info = source.lstat()
    except OSError as exc:
        raise RuntimeError(f"cannot continue native session from {source}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"unsafe native session state: {source}")
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        temporary.write_bytes(source.read_bytes())
        os.replace(temporary, destination)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _transient_resume_delay(attempt: int) -> float:
    """Short bounded backoff; attempt is the 1-based resume number."""
    return min(TRANSIENT_RESUME_BACKOFF_MAX_SECONDS, float(2 ** min(attempt + 1, 6)))


def _transient_resume_limit(rc: int, transient_resumes: int) -> int | None:
    """Session-resume budget for a retryable adapter status, else None.

    Retryable statuses resume the exact session and share one transient cursor.
    Credential-refresh failures and stalled invocations are capped tightly so a
    dead login or persistently wedged job fails in bounded time instead of
    consuming the full transient budget.
    """
    if rc == TRANSIENT_FAILURE_RC:
        return transient_resumes
    if rc == AUTH_REFRESH_FAILURE_RC:
        return min(transient_resumes, AUTH_REFRESH_RESUMES)
    if rc == STALL_TIMEOUT_RC:
        return min(transient_resumes, STALL_TIMEOUT_RESUMES)
    return None


def _transient_failure_label(rc: int) -> str:
    if rc == AUTH_REFRESH_FAILURE_RC:
        return "credential refresh failure"
    if rc == STALL_TIMEOUT_RC:
        return "stalled agent invocation"
    return "temporary provider failure"


def _transient_retry_reason(rc: int) -> str:
    return "stall" if rc == STALL_TIMEOUT_RC else "transient"


def _retry_prompt(original: str, reason: str, *, resumable: bool, manual_extra: str = "") -> str:
    """The exact prompt an invocation sends: fresh, replayed, or a continuation.

    Every launcher (phase agents, reviews, blocking confirmation turns) writes
    its prompt file through here, so the pinned rules block (specular.rules) is
    prepended exactly once to every fresh, replayed, and continuation prompt.
    """
    return with_rules(_select_retry_prompt(original, reason, resumable=resumable, manual_extra=manual_extra))


def _policy_turn_prompt(
    original: str,
    reason: str,
    *,
    resumable: bool,
    manual_extra: str = "",
    step: Step | None = None,
    ladder: Ladder | None = None,
) -> str:
    """``_retry_prompt`` with the recovery ladder's step-specific wording.

    A compaction step continues its compacted session. A prompt that restarts
    a conversation inside recovery (a fresh conversation, or a replay before
    any session was recorded) carries the recovery note and, from the second
    fresh conversation on, a research-context note. A manual resume of a fresh
    conversation that never recorded its session replays that same prompt.
    """
    if step is Step.COMPACT and resumable:
        return with_rules(_POLICY_COMPACTED_RESUME_PROMPT)
    if ladder is None or ladder.conversation == 0 or resumable or reason not in {"policy", "manual"}:
        return _retry_prompt(original, reason, resumable=resumable, manual_extra=manual_extra)
    return with_rules(_policy_recovery_prompt(original) + ladder.research_context())


def _select_retry_prompt(original: str, reason: str, *, resumable: bool, manual_extra: str = "") -> str:
    if not resumable:
        return _policy_recovery_prompt(original) if reason == "policy" else original
    if reason == "policy":
        return _POLICY_SESSION_RESUME_PROMPT
    if reason == "manual":
        return _MANUAL_SESSION_RESUME_PROMPT + manual_extra
    if reason == "stall":
        return _STALL_SESSION_RESUME_PROMPT
    if reason in {"rate_limit", "transient"}:
        return _SESSION_RESUME_PROMPT
    return original


def _system_prompt_path(prompt_file: Path) -> Path:
    """Sidecar holding the pinned rules for the adapter's system prompt."""
    return prompt_file.with_name(f"{prompt_file.stem}.system{prompt_file.suffix}")


def _system_prompt_argv(prompt_file: Path) -> list[str]:
    """Write the rules beside ``prompt_file`` and return the adapter flag.

    The flag is repeated on every invocation of a logical turn, including
    native-session resumes, so adapters whose CLI rebuilds its system prompt
    after compaction keep the rules. ``SPECULAR_RULES=off`` writes nothing and
    returns no flag, leaving the adapter argv exactly as before rule pinning.
    """
    block = rules_block()
    if not block:
        return []
    path = _system_prompt_path(prompt_file)
    path.write_text(block)
    return [f"--system-prompt-file={path}"]


# bash pathname expansion (`for d in .../*/`) orders by the locale collating
# sequence; adopt the ambient locale so find_repo_dir picks the same repo the
# bash launcher did (codepoint sort can order e.g. 'Backup-old' before 'braft'
# where strcoll does the reverse). Falls back to bytewise (C) if unset/invalid.
with contextlib.suppress(locale.Error):
    locale.setlocale(locale.LC_COLLATE, "")


def _ts() -> str:
    """[HH:MM:SS] — mirrors bash `date '+%H:%M:%S'`."""
    return time.strftime("%H:%M:%S")


@contextlib.contextmanager
def _cleanup_on_signal() -> Iterator[None]:
    """Make SIGTERM/SIGHUP take the same exit path Ctrl-C already takes.

    Agents run with start_new_session=True, so they are no longer in the
    launcher's process group: a `kill <launcher>` (scheduler, timeout, a closing
    terminal) that skips the cleanup handler leaves them orphaned and burning
    quota. SystemExit unwinds through `run`'s `except BaseException` -> the agents
    are terminated -> the interpreter exits 128+N without a traceback.

    `signal.signal` is main-thread only; off-thread callers just get no handler.
    """

    def _raise(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    installed: list[tuple[int, Any]] = []
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:  # pragma: no cover - non-POSIX
            continue
        with contextlib.suppress(ValueError, OSError):
            installed.append((sig, signal.signal(sig, _raise)))
    try:
        yield
    finally:
        for sig, previous in installed:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, previous)


def _trim(s: str) -> str:
    """Mirror bash `echo "$x" | xargs` word-trim (leading/trailing whitespace)."""
    return s.strip()


def _wc_l(path: Path) -> int:
    """Line count matching bash `wc -l < file` (counts newlines, NOT splitlines —
    they differ by 1 when the file has no trailing newline). Byte-oriented like
    wc: agent-written files aren't guaranteed valid UTF-8, and a summary must
    never crash after the agents already ran."""
    return path.read_bytes().count(b"\n")


def _logical_cwd() -> Path:
    """bash `$PWD`: the logical path (symlink components preserved) when the
    inherited PWD still names the current directory; physical getcwd otherwise
    (bash performs the same same-directory validation at startup)."""
    pwd = os.environ.get("PWD", "")
    if pwd.startswith("/"):
        with contextlib.suppress(OSError):
            if os.path.samefile(pwd, os.curdir):
                return Path(pwd)
    return Path.cwd()


def _normalize_artifact_dir(raw: str) -> str | None:
    """Expand and stabilize an explicit ``--artifact`` directory.

    ``~`` after ``--artifact=`` is passed through literally by the shell, so
    expand it here before validation.  ``Path.expanduser()`` raises
    ``RuntimeError`` when a home directory cannot be resolved; path inspection
    can also fail with ``OSError``.  Both mean the CLI should report its usual
    invalid-directory error instead of exposing a traceback.
    """
    if not raw:
        return None
    try:
        path = Path(raw).expanduser()
        if not path.is_dir():
            return None
        return str(path.resolve())
    except (OSError, RuntimeError):
        return None


def _grep_num(text: str, prefix: str) -> str:
    """First integer on the first line starting with `prefix`, else '?' — mirrors
    bash `grep -E "^prefix" | grep -oE '[0-9]+' | head -1`."""
    for ln in text.splitlines():
        if ln.startswith(prefix):
            m = re.search(r"\d+", ln)
            return m.group(0) if m else "?"
    return "?"


class AgentFiles(TypedDict):
    """Shape of `Phase.agent_files`: per-agent paths + dirs to create."""

    log: Path
    pid: Path
    prompt: Path
    mkdirs: list[Path]


@dataclass(frozen=True)
class _PreparedLaunch:
    request: _LaunchRequest
    files: AgentFiles
    repo_dir: str
    cwd: Path
    claim: resumelib.ResumeClaim
    ladder: Ladder
    prompt: str


class Workspace:
    """Path resolution for a run.

    Legacy (no `SPECULAR_RUN_DIR`): faithful to the bash `get_work_dir` /
    `find_repo_dir` — single-target writes to `$PWD/.specular-output`; batch to
    `$PWD/<name>/.specular-output`.

    Isolated (`SPECULAR_RUN_DIR` set, step 4 workspace control): every output
    lands under `<run>/<name>/.specular-output` — uniform batch-style layout,
    single/batch no longer fork — and canonical *inputs* (artifact checkout,
    .prompt-extra.md) fall back to `case-studies/<name>` since no cd into the
    case directory happens anymore.
    """

    def __init__(
        self,
        targets: list[str],
        artifact: str = "",
        cwd: Path | None = None,
        opts: dict[str, str | bool] | None = None,
        run_dir: Path | None = None,
    ) -> None:
        self.targets = targets
        self.artifact = artifact
        self.cwd = Path(cwd) if cwd else _logical_cwd()  # bash $PWD, not the physical getcwd
        self.single = len(targets) == 1
        # phase-specific run options (e.g. validation/confirmation --repair)
        self.opts = opts or {}
        env_run_dir = os.environ.get("SPECULAR_RUN_DIR", "")
        configured_run_dir = Path(run_dir) if run_dir is not None else (Path(env_run_dir) if env_run_dir else None)
        if configured_run_dir is not None and not configured_run_dir.is_absolute():
            configured_run_dir = self.cwd / configured_run_dir
        self.run_dir = Path(os.path.abspath(configured_run_dir)) if configured_run_dir is not None else None

    def work_dir(self, name: str) -> Path:
        if self.run_dir:
            return self.run_dir / name / ".specular-output"
        if self.single:
            return self.cwd / ".specular-output"
        return self.cwd / name / ".specular-output"

    def case_dir(self, name: str) -> Path:
        """Canonical `case-studies/<name>` — the fallback root for canonical
        inputs when the run is isolated (the legacy flow reached these via the
        single-target cd)."""
        return layout.data_root(SPECULAR_ROOT) / "case-studies" / name

    @staticmethod
    def _repo_under(artifact_dir: Path) -> str:
        """First `<artifact_dir>/<repo-with-.git>/` (bash keeps the trailing slash)."""
        if artifact_dir.is_dir():
            for d in sorted(artifact_dir.iterdir(), key=lambda p: locale.strxfrm(p.name)):
                # bash `for d in "$artifact_dir"/*/` — the glob never matches
                # dotdirs, so a hidden .git-bearing dir (stale backup, tool
                # cache) must not shadow the real repo.
                if d.name.startswith("."):
                    continue
                if d.is_dir() and (d / ".git").exists():
                    return str(d) + "/"
        return ""

    def find_original_repo_dir(self, name: str) -> str:
        # Explicit --artifact wins.
        if self.artifact:
            return self.artifact
        if self.run_dir:
            # Isolated: the run root holds no sources, so neither the batch
            # cwd search nor the single-target "source is $PWD" rule applies —
            # only the canonical checkout can supply the repo.
            return self._repo_under(self.case_dir(name) / "artifact")
        found = self._repo_under(self.cwd / name / "artifact")
        if found:
            return found
        # Single target: source is $PWD.
        if self.single:
            return str(self.cwd)
        return ""

    def find_repo_dir(self, name: str) -> str:
        if self.uses_private_source():
            assert self.run_dir is not None
            snapshot = self.run_dir / name / "source"
            return str(snapshot) if snapshot.is_dir() and not snapshot.is_symlink() else ""
        return self.find_original_repo_dir(name)

    def uses_private_source(self) -> bool:
        if self.run_dir is None:
            return False
        source_map = self.run_dir / SOURCE_MAP
        if source_map.exists() or source_map.is_symlink() or os.environ.get(SNAPSHOT_MODE_ENV):
            return True
        try:
            metadata = json.loads((self.run_dir / "run.json").read_text())
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        return isinstance(metadata, dict) and metadata.get("source_mode") == "snapshot"

    def validate_private_sources(self, names: list[str]) -> list[Path]:
        """Fail closed when a run declares private sources but cannot restore them."""
        if not self.uses_private_source():
            return []
        assert self.run_dir is not None
        snapshots = load_sources(self.run_dir)
        missing = [name for name in names if name not in snapshots]
        if missing:
            raise SnapshotError(f"private source map is missing target(s): {', '.join(missing)}")
        return [snapshots[name].source for name in names]

    def private_git_ceiling(self, names: list[str]) -> str | None:
        if not self.uses_private_source():
            return None
        roots = [str(Path(repo).resolve().parent) for name in names if (repo := self.find_repo_dir(name))]
        if any(os.pathsep in root for root in roots):
            raise RuntimeError("private source path cannot be represented in GIT_CEILING_DIRECTORIES")
        return os.pathsep.join(dict.fromkeys(roots)) or None


def _refresh_target_indexes(ws: Workspace, names: list[str]) -> None:
    """Best-effort navigation refresh; indexes never affect phase results."""
    configured_log = os.environ.get(PIPELINE_LOG_ENV)
    pipeline_log = Path(configured_log) if configured_log else None
    if pipeline_log is None:
        pipeline_log = (
            ws.run_dir / "pipeline.log" if ws.run_dir is not None else ws.cwd / ".specular-output/pipeline.log"
        )
    output_root = ws.run_dir if ws.run_dir is not None else ws.cwd
    for name in dict.fromkeys(names):
        if not is_safe_target_name(name):
            print(f"WARNING: cannot update output index for unsafe target name {name!r}", file=sys.stderr)
            continue
        try:
            write_target_index(
                name,
                ws.work_dir(name),
                output_root=output_root,
                pipeline_log=pipeline_log,
            )
        except Exception as exc:
            print(f"WARNING: cannot update output index for {name}: {exc}", file=sys.stderr)


def _pin_sandbox_config(env: MutableMapping[str, str], launch_cwd: Path) -> None:
    """Resolve sandbox configuration before an agent changes directory."""
    if not switch_on("SPECULAR_SANDBOX", env):
        return
    launch_cwd = launch_cwd.expanduser().resolve()
    configured = env.get("SPECULAR_SANDBOX_CONFIG")
    if configured:
        config = Path(configured).expanduser()
        if not config.is_absolute():
            config = launch_cwd / config
        config = config.resolve()
    else:
        candidates = [
            launch_cwd / ".specular" / "sandbox.json",
            Path.home() / ".specular" / "sandbox.json",
        ]
        default_config = (LAUNCH_DIR / "sandbox" / "sandbox.default.json").resolve()
        config = next((path.resolve() for path in candidates if path.is_file()), default_config)
    env["SPECULAR_SANDBOX_CONFIG"] = str(config)


def _activate_private_sources(ws: Workspace, names: list[str]) -> None:
    """Validate and expose one snapshot run consistently to every phase path."""
    sources = ws.validate_private_sources(names)
    if not sources:
        return
    existing = [path for path in os.environ.get("SPECULAR_SANDBOX_EXTRA_WRITE", "").split(os.pathsep) if path]
    os.environ["SPECULAR_SANDBOX_EXTRA_WRITE"] = os.pathsep.join(
        dict.fromkeys([*existing, *(str(source) for source in sources)])
    )
    _pin_sandbox_config(os.environ, ws.cwd)
    os.environ[SNAPSHOT_MODE_ENV] = "1"
    sanitize_snapshot_git_environment(os.environ, ceiling=ws.private_git_ceiling(names))


class Phase:
    """Base launcher. Subclasses set the per-phase specifics; `run` is shared."""

    _runtime_stack: contextlib.ExitStack | None = None
    key = ""  # cli name (e.g. "code_analysis")
    title = ""  # banner title
    usage = ""  # --help text: the bash launcher's header comment, extracted verbatim
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites."
    check_ok_msg = "All prerequisites OK."  # code_analysis says "All repos OK."
    accepts_artifact = True  # bug_classification takes no --artifact (rejects it)
    artifact_rejection_message: str | None = None
    dry_prompt_flag = "--prompt"  # bug_classification's dry-run line shows --prompt-file
    next_phase_key: str | None = None  # consumer whose existing check() validates this handoff
    handoff_inputs: tuple[str, ...] = ()
    yield_message = "Incremental conversation yielded to bug confirmation."  # context-control phases only
    # Whether a relaunch of an unfinished conversation (a CI confirmation
    # handoff or a manual attach) keeps the retry budgets it already spent.
    # The single-session main session budgets each controller step instead.
    carry_retry_budgets = True
    progress_config = progress.ProgressConfig()
    # Tri-state tuning values set in run(): None = unspecified, "" = explicit
    # reset to the adapter/CLI default, non-empty = explicit override.
    _model: str | None = None
    _effort: str | None = None
    _codex_profile: str | None = None  # Codex --profile name; codex adapter only
    _agy_project: str | None = None  # Antigravity --project name/ID; agy adapter only
    _policy_retries = DEFAULT_POLICY_RETRIES
    _transient_resumes = DEFAULT_TRANSIENT_RESUMES
    _silence_timeout = DEFAULT_SILENCE_TIMEOUT
    _agent = "claude-code"

    # ── per-phase hooks ──
    def parse_flag(self, arg: str, extra: dict[str, str | bool]) -> bool:
        """Consume a phase-specific flag into `extra`; return True if handled.
        Override for extra flags (e.g. validation --repair, confirmation
        --legacy-confirm/--debate). `extra` is exposed to hooks as `ws.opts`."""
        return False

    def default_max_parallel(self, extra: dict[str, str | bool]) -> int:
        """Concurrent-agent default when ``--max-parallel`` is omitted."""
        return 1

    def validate_options(self, extra: dict[str, str | bool]) -> str | None:
        """Return a user-facing error for an invalid option combination."""
        return None

    def target_name(self, target: str) -> str:
        """Extract the display/work name from a target string. Downstream phases
        get name-only targets, so the whole (trimmed) string is the name;
        code_analysis overrides this to split the 'name|github|lang|ref' form."""
        return _trim(target)

    def check(self, ws: Workspace, names: list[str]) -> bool:
        """Print a per-target prerequisite line; return True iff all satisfied."""
        raise NotImplementedError

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        """Return {log, pid, prompt, mkdir} paths for this phase's agent run."""
        raise NotImplementedError

    def build_prompt(self, ws: Workspace, target: str) -> str:
        raise NotImplementedError

    def _compaction_section(self, template: str, **subs: str) -> str:
        if not policy_recovery.can_compact(self._agent) or self._codex_profile:
            return ""
        # Only the Kiro adapter knows whether this CLI version can supply the command.
        method = "the compaction command" if self._agent == "kiro-cli" else f"the `{TOOL_NAME}` tool"
        return render(template, method=method, **subs).rstrip()

    def prepare_fresh_outputs(self, ws: Workspace, name: str) -> None:
        """Remove phase-owned outputs that a fresh agent must replace."""

    def invalidate_target_output(self, ws: Workspace, name: str) -> None:
        """Remove user-facing output that is stale while a target is unfinished."""

    def discard_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        """Remove unpublished results after failure or interruption."""
        self.invalidate_target_output(ws, name)

    def publish_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        """Publish user-facing output after target results pass validation."""

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        raise NotImplementedError

    def monitor_line(self, ws: Workspace) -> str | None:
        """The '  Monitor: tail -f ...' hint printed once after all agents launch
        (per-phase; code_analysis prints none). Legacy is faithful to each bash
        launcher's hand-written glob — quirks and all: some omit the
        .specular-output/ segment, and spec_validation uses an absolute ${PWD}
        path. Isolated runs re-root the glob under the run dir (see _monitor)."""
        return None

    def _monitor(self, ws: Workspace, logname: str, legacy: str) -> str:
        """Monitor hint. Isolated (SPECULAR_RUN_DIR set): an accurate run-rooted
        glob — the legacy relative `*/` points at the launch cwd, which an
        isolated run no longer writes to. Legacy: the bash launcher's original
        string, verbatim."""
        if ws.run_dir:
            return f"  Monitor: tail -f {ws.run_dir}/*/.specular-output/{logname}"
        return legacy

    def _reap_agents(
        self, running: list[progress.RunningAgent], show_progress: bool
    ) -> tuple[list[progress.RunningAgent], list[tuple[progress.RunningAgent, int]]]:
        """Final-drain completed children before dropping them."""
        live: list[progress.RunningAgent] = []
        completed: list[tuple[progress.RunningAgent, int]] = []
        for agent in running:
            rc = agent.proc.poll()
            if rc is None:
                silenced, agent.silence_since = _silence_expired(
                    agent.log, agent.work_dir, agent.silence_since, self._silence_timeout
                )
                if silenced:
                    # Exit 81 resumes the session like an adapter watchdog's stall.
                    if show_progress:
                        progress.report([agent], self.progress_config)
                    print(f"[{_ts()}] {agent.name}: {_silence_note(self._silence_timeout)}", flush=True)
                    self._terminate_agents([agent], announce=False)
                    completed.append((agent, STALL_TIMEOUT_RC))
                    continue
                live.append(agent)
            else:
                if show_progress:
                    # The process may finish between the regular report and this
                    # poll. Drain its last event and workspace changes now, before
                    # removing the only object that carries the read offsets.
                    progress.report([agent], self.progress_config)
                    print(f"[{_ts()}] {agent.name}: completed (exit {rc})")
                completed.append((agent, rc))
                # A completed adapter can still leave background descendants in
                # its session. They are phase-scoped and must not outlive it.
                if rc == POLICY_BLOCKED_RC:
                    # TLC tasks run in their own sessions. The caller lets them
                    # finish, then retries or stops them (_end_policy_tlc_wait).
                    self._terminate_processes([agent.proc], announce=False)
                else:
                    self._terminate_agents([agent], announce=False)
        return live, completed

    def _end_policy_tlc_wait(self, agent: progress.RunningAgent) -> None:
        """A policy retry continues this conversation with its TLC tasks; a final stop ends them."""
        if not agent.policy_retry:
            tlc_tasks.stop_owned_tasks(agent.work_dir, agent.log)

    def _policy_tlc_wait_over(self, agent: progress.RunningAgent, *, retry_dropped: bool = False) -> None:
        """Release a policy-stopped target to its retry or its end; its wait counted as runtime."""
        if retry_dropped:
            tlc_tasks.stop_owned_tasks(agent.work_dir, agent.log)
        else:
            self._end_policy_tlc_wait(agent)
        if agent.policy_retry:
            _resource_pause_target(agent.name)
        else:
            _resource_finish_target(agent.name)

    def _ladder_map(self) -> dict[str, Ladder]:
        """Recovery-ladder position per target. Phase objects are long-lived, so
        the map lives on the instance and every run() starts a new one."""
        ladders: dict[str, Ladder] = self.__dict__.setdefault("_policy_ladders", {})
        return ladders

    def _policy_ladder(self, name: str) -> Ladder:
        return self._ladder_map().setdefault(name, Ladder())

    def _policy_ladder_enabled(self) -> bool:
        """Context-control phases keep one conversation: same-session continuation only."""
        return self.key not in CONTEXT_CONTROL_PHASES

    def _plan_policy_retry(self, agent: progress.RunningAgent, *, refund: bool = False) -> tuple[bool, Step | None]:
        """Whether a policy-stopped agent retries, and the ladder step it takes.

        ``refund`` replans a compaction that failed before the agent started:
        the failed step's budget unit is reused by the next step.
        """
        spent = agent.policy_attempt - (1 if refund else 0)
        if not self._policy_ladder_enabled():
            return spent < self._policy_retries, None
        runtime = [agent.work_dir / path for path in agent.ignored] + list(_policy_compaction_archives(agent.log))
        step = _policy_plan(
            self._policy_ladder(agent.name),
            spent=spent,
            budget=self._policy_retries,
            resume_state=agent.resume_state,
            adapter_name=agent.adapter_name,
            codex_profile=self._codex_profile,
            snapshot=lambda: policy_recovery.workspace_snapshot([agent.work_dir], runtime),
        )
        return step is not None, step

    def _retry_failed_compaction(
        self,
        agent: progress.RunningAgent,
        pending: list[_LaunchRequest],
        kept_tlc_tasks: dict[str, progress.RunningAgent],
        failures: list[tuple[str, int]],
    ) -> None:
        """Move a turn whose compaction failed before its agent started to its next step."""
        _resource_forget_agent(agent.work_dir, agent.log)
        ladder = self._policy_ladder(agent.name)
        ladder.compaction_failed()
        retry, step = self._plan_policy_retry(agent, refund=True)
        if not retry:
            print(f"[{_ts()}] {agent.name}: session compaction failed; policy recovery ends{_policy_stop_note(ladder)}")
            tlc_tasks.stop_owned_tasks(agent.work_dir, agent.log)
            failures.append((agent.name, POLICY_BLOCKED_RC))
            _resource_finish_target(agent.name)
            return
        print(
            f"[{_ts()}] {agent.name}: session compaction failed; "
            f"retrying with a revised request ({agent.policy_attempt}/{self._policy_retries})"
            f"{_policy_retry_note(step, ladder)}"
        )
        _resource_pause_target(agent.name)
        kept_tlc_tasks[agent.name] = agent
        pending.insert(
            0,
            _LaunchRequest(
                agent.target,
                rate_limit_attempt=agent.attempt,
                policy_attempt=agent.policy_attempt,
                transient_attempt=agent.transient_attempt,
                invocation_attempt=agent.invocation_attempt + 1,
                retry_reason="policy",
                policy_step=step,
            ),
        )

    def _begin_policy_tlc_wait(self, agent: progress.RunningAgent, waits: dict[str, _PolicyTlcWait]) -> None:
        """Track a policy-stopped turn's running TLC tasks without blocking the scheduler."""
        live = tlc_tasks.live_owned_tasks(agent.work_dir, agent.log)
        if not live:
            self._policy_tlc_wait_over(agent)
            return
        print(
            f"[{_ts()}] {agent.name}: waiting for {len(live)} running TLC task(s) to finish before continuing",
            flush=True,
        )
        now = time.monotonic()
        waits[agent.name] = _PolicyTlcWait(
            agent,
            deadline=now + POLICY_TLC_WAIT_SECONDS,
            next_check=now + min(tlc_tasks.OWNED_WAIT_POLL_SECONDS, POLICY_TLC_WAIT_SECONDS),
        )

    def _settle_policy_tlc_waits(self, waits: dict[str, _PolicyTlcWait]) -> None:
        """End each wait whose tasks finished or whose deadline passed."""
        now = time.monotonic()
        for name, wait in list(waits.items()):
            if now < wait.next_check:
                continue
            left = tlc_tasks.live_owned_tasks(wait.agent.work_dir, wait.agent.log)
            if left and now < wait.deadline:
                wait.next_check = min(now + tlc_tasks.OWNED_WAIT_POLL_SECONDS, wait.deadline)
                continue
            del waits[name]
            print(f"[{_ts()}] {name}: TLC wait over ({len(left)} task(s) still running)", flush=True)
            self._policy_tlc_wait_over(wait.agent, retry_dropped=wait.retry_dropped)

    @staticmethod
    def _group_exists(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @classmethod
    def _group_alive(cls, proc: subprocess.Popen[bytes]) -> bool:
        # Reap an exited leader first: until then macOS reports its group with
        # EPERM, which _group_exists counts as alive.
        proc.poll()
        return cls._group_exists(proc.pid)

    @classmethod
    def _terminate_processes(cls, processes: list[subprocess.Popen[bytes]], *, announce: bool = True) -> None:
        groups = [proc for proc in processes if cls._group_exists(proc.pid)]
        if groups:
            # Signal first. A closed stdout/tee must never prevent cleanup.
            # PermissionError: on macOS, a group left with only unreaped zombies.
            for proc in groups:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGTERM)
            if announce:
                with contextlib.suppress(OSError, ValueError):
                    print(f"\n[{_ts()}] Interrupt received; stopping {len(groups)} agent(s)...")
            deadline = time.monotonic() + AGENT_TERMINATION_GRACE_SECONDS
            while time.monotonic() < deadline and any(cls._group_alive(proc) for proc in groups):
                time.sleep(0.05)
            for proc in groups:
                if cls._group_alive(proc):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)

        # poll() normally reaps completed leaders, but an exception can enter
        # cleanup before the next poll. Reap every tracked Popen even when its
        # process group has already disappeared.
        for proc in processes:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.5)

    @classmethod
    def _terminate_agents(cls, running: list[progress.RunningAgent], *, announce: bool = True) -> None:
        for agent in running:
            tlc_tasks.stop_owned_tasks(agent.work_dir, agent.log)
        cls._terminate_processes([agent.proc for agent in running], announce=announce)

    @staticmethod
    def _failure_code(failures: list[tuple[str, int]]) -> int:
        if not failures:
            return 0
        # A quota retry must never hide a permanent failure from another target.
        rc = next((code for _, code in failures if code != quota.RATE_LIMIT_RC), failures[0][1])
        return 128 - rc if rc < 0 else rc

    @staticmethod
    def _rate_limit_retries() -> int:
        raw = os.environ.get("SPECULAR_RATE_LIMIT_RETRIES", str(quota.RATE_LIMIT_RETRIES))
        try:
            return max(0, int(raw))
        except ValueError:
            return quota.RATE_LIMIT_RETRIES

    @staticmethod
    def _reactive_rate_limit_enabled() -> bool:
        return os.environ.get("SPECULAR_RATE_LIMIT_REACTIVE", "").lower() in {"1", "true", "yes", "on"}

    def _wait_for_rate_limit(self) -> None:
        agent = self._agent
        if quota.check_for_agent(agent) is None:
            seconds = quota.RATE_LIMIT_FALLBACK_SECONDS
            print(
                f"[{_ts()}] No quota reset endpoint for {agent} ({quota.no_check_reason(agent)}); "
                f"sleeping {seconds:g}s after rate limit"
            )
            time.sleep(seconds)
            return
        quota.wait_for_quota(
            usage_script=SPECULAR_ROOT / "scripts" / "exp" / "usage.sh",
            q5=os.environ.get("SPECULAR_QUOTA_5H") or "85",
            q7=os.environ.get("SPECULAR_QUOTA_7D") or "95",
            max_waits=os.environ.get("SPECULAR_QUOTA_MAX_WAITS") or "6",
            claude_alias=os.environ.get("SPECULAR_CLAUDE_ALIAS") or "claude",
            log_fn=lambda message: print(f"[{_ts()}] {message}"),
            reactive=True,
            agent=agent,
            model=self._model,
        )

    # ── shared prompt-extra injection (identical across phases) ──
    def _latest_prompt_extra(self, ws: Workspace, name: str) -> str:
        """Read the current target guidance without consulting its frozen copy."""
        extra = ws.work_dir(name) / ".prompt-extra.md"
        if not extra.is_file():
            fallback = ws.case_dir(name) if ws.run_dir else ws.cwd
            extra = fallback / ".prompt-extra.md"
        if extra.is_file():
            # errors="replace": bash `cat` concatenated raw bytes; a stray
            # non-UTF-8 byte in a user's .prompt-extra.md must not crash the run.
            return "\n## Target-Specific Instructions\n\n" + extra.read_text(errors="replace")
        return ""

    def _read_prompt_extra(self, ws: Workspace, name: str) -> str:
        """Return run-frozen guidance so manual supplements do not invalidate caches."""
        if ws.run_dir is None:
            return self._latest_prompt_extra(ws, name)
        frozen = ws.work_dir(name) / ".prompt-extra.initial.md"
        if frozen.is_file() and not frozen.is_symlink():
            content = frozen.read_text(errors="replace")
            return "\n## Target-Specific Instructions\n\n" + content if content else ""
        current = self._latest_prompt_extra(ws, name)
        marker = "\n## Target-Specific Instructions\n\n"
        raw = current[len(marker) :] if current.startswith(marker) else ""
        frozen.parent.mkdir(parents=True, exist_ok=True)
        try:
            with frozen.open("x", encoding="utf-8") as stream:
                stream.write(raw)
        except FileExistsError as exc:
            if frozen.is_symlink() or not frozen.is_file():
                raise RuntimeError(f"unsafe frozen prompt-extra path: {frozen}") from exc
            raw = frozen.read_text(errors="replace")
        return marker + raw if raw else ""

    def _manual_prompt_extra(self, ws: Workspace, name: str) -> str:
        return self._latest_prompt_extra(ws, name) if resumelib.manual_mode() else ""

    def _with_extra(self, ws: Workspace, name: str, prompt: str) -> str:
        return prompt + self._read_prompt_extra(ws, name)

    # ── shared driver ──
    def run(self, argv: list[str]) -> int:
        max_parallel: int | None = None
        max_turns = "0"
        policy_retries = DEFAULT_POLICY_RETRIES
        transient_resumes = DEFAULT_TRANSIENT_RESUMES
        silence_timeout = DEFAULT_SILENCE_TIMEOUT
        dry_run = False
        check_only = False
        agent = "claude-code"
        # `or`: bash ${CLAUDE_ALIAS:-claude} treats an exported-but-empty var as unset
        claude_alias = os.environ.get("CLAUDE_ALIAS") or "claude"
        model: str | None = None
        effort: str | None = None
        codex_profile: str | None = None
        agy_project: str | None = None
        artifact = ""
        artifact_provided = False
        targets: list[str] = []
        extra: dict[str, str | bool] = {}

        for arg in argv:
            if arg == "--dry-run":
                dry_run = True
            elif arg == "--check":
                check_only = True
            elif arg.startswith("--max-parallel="):
                val = arg[len("--max-parallel=") :]
                try:
                    max_parallel = int(val)
                except ValueError:
                    # bash never validated this; a garbage value hung its throttle
                    # loop forever (empty crashed the arithmetic mid-run). Fail fast
                    # instead — pinned by bad_max_parallel_code_analysis.
                    print(f"Invalid --max-parallel: '{val}' (expected an integer)")
                    return 1
                if max_parallel < 1:
                    print(f"Invalid --max-parallel: '{val}' (expected an integer >= 1)")
                    return 1
            elif arg.startswith("--max-turns="):
                # Adapter-specific passthrough. Keep it a string: an adapter may
                # deliberately accept values beyond the launcher's vocabulary.
                max_turns = arg[len("--max-turns=") :]
            elif arg.startswith("--policy-retries="):
                raw = arg[len("--policy-retries=") :]
                try:
                    policy_retries = _parse_policy_retries(raw)
                except ValueError:
                    print(f"Invalid --policy-retries: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg.startswith("--transient-resumes="):
                raw = arg[len("--transient-resumes=") :]
                try:
                    transient_resumes = _parse_transient_resumes(raw)
                except ValueError:
                    print(f"Invalid --transient-resumes: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg.startswith("--silence-timeout="):
                raw = arg[len("--silence-timeout=") :]
                try:
                    silence_timeout = _parse_silence_timeout(raw)
                except ValueError:
                    print(f"Invalid --silence-timeout: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg.startswith("--agent="):
                agent = arg[len("--agent=") :]
            elif arg.startswith("--claude-alias="):
                claude_alias = arg[len("--claude-alias=") :]
            elif arg.startswith("--model="):
                model = arg[len("--model=") :]
            elif arg.startswith("--effort="):
                effort = arg[len("--effort=") :]
            elif arg.startswith("--codex-profile="):
                codex_profile = arg[len("--codex-profile=") :]
            elif arg.startswith("--agy-project="):
                agy_project = arg[len("--agy-project=") :]
            elif arg.startswith("--artifact="):
                if not self.accepts_artifact:
                    print(self.artifact_rejection_message or f"Unknown option: {arg}")
                    return 1
                artifact_provided = True
                artifact = arg[len("--artifact=") :]
            elif arg in ("--help", "-h"):
                sys.stdout.write(self.usage)
                return 0
            elif self.parse_flag(arg, extra):
                pass
            elif arg.startswith("-"):
                print(f"Unknown option: {arg}")
                return 1
            else:
                targets.append(arg)

        if artifact_provided:
            normalized_artifact = _normalize_artifact_dir(artifact)
            if normalized_artifact is None:
                print(f"ERROR: --artifact must be an existing directory: {artifact}")
                return 1
            artifact = normalized_artifact

        option_error = self.validate_options(extra) or _codex_profile_option_error(agent, codex_profile)
        if option_error is not None:
            print(option_error)
            return 1

        if max_parallel is None:
            max_parallel = self.default_max_parallel(extra)

        if not targets:
            targets = [_logical_cwd().name]  # bash `basename "$PWD"` (logical under symlinks)

        # An explicit flag wins even when its value is empty.  Only an absent
        # flag consults the run-wide environment; an empty environment value is
        # treated as unset.  Keeping None distinct from "" is also what lets an
        # unspecified Claude run retain its deliberate max-effort default while
        # `--effort=` can still reset the underlying CLI to its own default.
        self._model = model if model is not None else (os.environ.get("SPECULAR_MODEL") or None)
        self._effort = effort if effort is not None else (os.environ.get("SPECULAR_EFFORT") or None)
        self._codex_profile = codex_profile
        self._agy_project = agy_project
        self._policy_retries = policy_retries
        self._transient_resumes = transient_resumes
        self._silence_timeout = silence_timeout
        self._policy_ladders: dict[str, Ladder] = {}

        # A direct multi-target phase command has no Pipeline.run_dir, but its
        # agents must still share one TLC budget. Preserve the scope supplied by
        # a legacy Pipeline invocation; otherwise mint one command-scoped,
        # absolute identity before target-specific work directories diverge.
        if not os.environ.get(SCOPE_ENV):
            run_dir = os.environ.get("SPECULAR_RUN_DIR")
            if run_dir:
                os.environ[SCOPE_ENV] = str(Path(run_dir).expanduser().resolve())
            else:
                scope_name = f".specular-tlc-phase-{os.getpid()}-{secrets.token_hex(8)}"
                os.environ[SCOPE_ENV] = str((_logical_cwd() / scope_name).resolve())

        run_dir = os.environ.get("SPECULAR_RUN_DIR")
        if run_dir and (Path(run_dir).expanduser() / RUN_POLICY_FILENAME).is_file():
            try:
                stored_memory, stored_workers = load_run_policy(Path(run_dir).expanduser())
                current_memory = os.environ.get(MEMORY_LIMIT_ENV) or None
                current_workers = os.environ.get(WORKER_LIMIT_ENV) or None
                if current_memory is None:
                    os.environ[MEMORY_LIMIT_ENV] = stored_memory
                elif parse_memory_limit(current_memory) != parse_memory_limit(stored_memory):
                    raise ResourceError(
                        f"this Specular run uses TLC memory limit {stored_memory}; "
                        "the limit cannot change in a direct phase"
                    )
                if current_workers is None and stored_workers is not None:
                    os.environ[WORKER_LIMIT_ENV] = stored_workers
                elif current_workers is not None and (
                    stored_workers is None or parse_worker_limit(current_workers) != parse_worker_limit(stored_workers)
                ):
                    label = "unbounded" if stored_workers is None else stored_workers
                    raise ResourceError(
                        f"this Specular run uses TLC worker limit {label}; the limit cannot change in a direct phase"
                    )
            except (ResourceError, ValueError) as exc:
                print(f"ERROR: {exc}")
                return 1

        adapter = LAUNCH_DIR / "adapters" / f"{agent}.sh"
        if not adapter.is_file():
            print(f"ERROR: Unknown agent '{agent}' — adapter not found at {adapter}")
            return 1
        warn_unsandboxed_agents([agent])
        if self._runtime_stack is not None and not dry_run and not check_only:
            runtime.preflight(self._runtime_stack, {self.key}, {agent}, interactive=self.key != "incremental")
        self._agent = agent

        ws = Workspace(targets, artifact=artifact, opts=extra)
        names = [self.target_name(t) for t in targets]
        for name in names:
            if not is_safe_target_name(name):
                print(f"ERROR: unsafe target name: {name!r}")
                return 1
        try:
            _activate_private_sources(ws, names)
        except SnapshotError as exc:
            print(f"ERROR: cannot restore private source: {exc}")
            return 1
        duplicate = duplicate_target_name(names)
        if duplicate is not None:
            print(f"ERROR: duplicate target name: {duplicate!r}")
            return 1

        phase_prefix = ("phase", self.key)
        try:
            if resumelib.manual_mode():
                completed_calls = resumelib.completed_logicals(phase_prefix)
                for logical in completed_calls:
                    # Reconcile the safe write-before-unlink crash window in
                    # mark_completed(). The accepted call must not run again.
                    resumelib.reconcile_completed(logical)
            else:
                resumelib.clear_completed(phase_prefix)
                completed_calls = set()
        except resumelib.ResumeError as exc:
            print(f"ERROR: {exc}")
            return 1
        accepted_names = {
            logical[2] for logical in completed_calls if len(logical) == 3 and logical[:2] == phase_prefix
        }

        try:
            resumelib.ensure_phase(self.key)
            recovering = resumelib.previous_entries(phase=self.key)
        except resumelib.ResumeError as exc:
            print(f"ERROR: {exc}")
            return 1
        if recovering:
            order = {str(entry.get("target")): index for index, entry in enumerate(recovering)}
            original_order = {id(target): index for index, target in enumerate(targets)}
            targets.sort(
                key=lambda target: (order.get(self.target_name(target), len(order)), original_order[id(target)])
            )
            names = [self.target_name(target) for target in targets]
            # Ordinary target agents recover one at a time. Phase 4 owns a
            # finer per-finding recovery frontier and restores its normal
            # parallelism after those interrupted turns are settled.
            if self.key != "bug_confirmation" or ws.opts.get("legacy"):
                max_parallel = 1

        print("========================================")
        print(f" {self.title}")
        print("========================================")
        print(f"Targets:      {len(targets)}")
        print(f"Max parallel: {max_parallel}")
        print(f"Max turns:    {max_turns}")
        print(f"Policy retries: {policy_retries}")
        print(f"Transient resumes: {transient_resumes}")
        print(f"Silence timeout: {silence_timeout} min")
        print()

        if not dry_run and not check_only:
            _refresh_target_indexes(ws, names)

        print(self.check_header)
        if not self.check(ws, names):
            print()
            print(self.check_fail_msg)
            return 1
        print()

        if check_only:
            print(self.check_ok_msg)
            return 0

        # A phase may take over its own per-target execution (e.g. parallel
        # per-finding bug confirmation) instead of the default single-agent
        # `_launch` loop below. None = fall through to the single-agent loop.
        alt = self.run_alternate(
            ws,
            names,
            adapter=adapter,
            claude_alias=claude_alias,
            max_parallel=max_parallel,
            max_turns=max_turns,
            dry_run=dry_run,
        )
        if alt is not None:
            if not dry_run:
                _refresh_target_indexes(ws, names)
            return alt

        integrity_snapshot = self.capture_output_integrity(
            ws,
            names,
            adapter=adapter,
            dry_run=dry_run,
        )
        show_progress = progress.enabled()
        running: list[progress.RunningAgent] = []
        failures: list[tuple[str, int]] = []
        successful_names: set[str] = set(accepted_names)
        completed_names: set[str] = set(accepted_names)
        started_names: set[str] = set()
        published_names: set[str] = set()
        pending = [_LaunchRequest(target) for target in targets if self.target_name(target) not in accepted_names]
        rate_limited: list[_LaunchRequest] = []
        pause_for_rate_limit = False
        stop_launching = False
        waiting_announced = False
        retry_limit = self._rate_limit_retries()
        kept_tlc_tasks: dict[str, progress.RunningAgent] = {}
        # Policy-stopped targets whose TLC tasks may still finish. A wait before a
        # retry keeps the target's slot; other targets keep running meanwhile.
        tlc_waits: dict[str, _PolicyTlcWait] = {}
        with _cleanup_on_signal():
            try:
                while pending or running or tlc_waits:
                    self._settle_policy_tlc_waits(tlc_waits)
                    while (
                        pending
                        and len(running) + sum(wait.agent.policy_retry for wait in tlc_waits.values()) < max_parallel
                        and not pause_for_rate_limit
                        and not stop_launching
                    ):
                        now = time.monotonic()
                        ready_index = next(
                            (
                                index
                                for index, candidate in enumerate(pending)
                                if candidate.ready_at <= now and self.target_name(candidate.target) not in tlc_waits
                            ),
                            None,
                        )
                        if ready_index is None:
                            break
                        request = pending.pop(ready_index)
                        name = self.target_name(request.target)
                        try:
                            prepared = self._prepare_launch(ws, name, request, adapter, dry_run)
                        except BaseException:
                            kept = kept_tlc_tasks.pop(name, None)
                            if kept is not None:
                                tlc_tasks.stop_owned_tasks(kept.work_dir, kept.log)
                            raise
                        kept = kept_tlc_tasks.pop(name, None)
                        if not dry_run:
                            try:
                                self.invalidate_target_output(ws, name)
                            except (OSError, UnicodeError, ValueError) as exc:
                                print(f"ERROR: cannot invalidate output for {name}: {exc}")
                                failures.append((name, 1))
                                if kept is not None:
                                    tlc_tasks.stop_owned_tasks(kept.work_dir, kept.log)
                                continue
                            started_names.add(name)
                        _resource_start_target(name, ws.work_dir(name))
                        self._launch(
                            ws,
                            name,
                            prepared,
                            dry_run,
                            max_turns,
                            claude_alias,
                            adapter,
                            owner=running,
                        )
                        print()

                    if dry_run:
                        continue

                    if not waiting_announced and not pending and not stop_launching:
                        print(f"[{_ts()}] All agents launched. Waiting...")
                        monitor = self.monitor_line(ws)
                        if monitor is not None:
                            print(monitor)
                        print()
                        waiting_announced = True

                    if show_progress and running:
                        progress.report(running, self.progress_config)
                    running, completed = self._reap_agents(running, show_progress)
                    for completed_agent, rc in completed:
                        completed_names.add(completed_agent.name)
                        _refresh_target_indexes(ws, [completed_agent.name])
                        if completed_agent.policy_step == Step.COMPACT.value:
                            receipt = completed_agent.policy_receipt
                            if receipt is not None and policy_recovery.compaction_completed(receipt):
                                _resource_note_policy(completed_agent.work_dir, "compaction")
                            elif rc == POLICY_BLOCKED_RC:
                                # The wrapper did not start the agent: no new
                                # TLC tasks to wait for, and no budget spent.
                                self._retry_failed_compaction(completed_agent, pending, kept_tlc_tasks, failures)
                                continue
                        if rc == 0:
                            successful_names.add(completed_agent.name)
                            _resource_finish_target(completed_agent.name)
                            continue
                        if rc == POLICY_BLOCKED_RC:
                            _resource_note_policy(completed_agent.work_dir, "interruption")
                            retry, step = self._plan_policy_retry(completed_agent)
                            completed_agent.policy_retry = retry
                            # Its retry or teardown, and its resource pause or
                            # finish, wait until its TLC wait is over.
                            self._begin_policy_tlc_wait(completed_agent, tlc_waits)
                            if retry:
                                kept_tlc_tasks[completed_agent.name] = completed_agent
                                next_policy_attempt = completed_agent.policy_attempt + 1
                                print(
                                    f"[{_ts()}] {completed_agent.name}: provider policy interrupted the run; "
                                    f"retrying with a revised request "
                                    f"({next_policy_attempt}/{self._policy_retries})"
                                    f"{_policy_retry_note(step, self._policy_ladder(completed_agent.name))}"
                                )
                                pending.insert(
                                    0,
                                    _LaunchRequest(
                                        completed_agent.target,
                                        rate_limit_attempt=completed_agent.attempt,
                                        policy_attempt=next_policy_attempt,
                                        transient_attempt=completed_agent.transient_attempt,
                                        invocation_attempt=completed_agent.invocation_attempt + 1,
                                        retry_reason="policy",
                                        policy_step=step,
                                    ),
                                )
                            else:
                                stop_note = _policy_stop_note(self._policy_ladder(completed_agent.name))
                                if stop_note:
                                    print(
                                        f"[{_ts()}] {completed_agent.name}: provider policy interrupted the run{stop_note}"
                                    )
                                failures.append((completed_agent.name, rc))
                            continue
                        transient_limit = _transient_resume_limit(rc, self._transient_resumes)
                        if transient_limit is not None:
                            if completed_agent.transient_attempt < transient_limit:
                                _resource_pause_target(completed_agent.name)
                                next_transient_attempt = completed_agent.transient_attempt + 1
                                delay = _transient_resume_delay(next_transient_attempt)
                                mode = (
                                    "resuming the exact session"
                                    if completed_agent.resume_state is not None
                                    and completed_agent.resume_state.is_file()
                                    else "retrying before a session was captured"
                                )
                                print(
                                    f"[{_ts()}] {completed_agent.name}: {_transient_failure_label(rc)}; {mode} "
                                    f"({next_transient_attempt}/{transient_limit}) after {delay:g}s"
                                )
                                pending.insert(
                                    0,
                                    _LaunchRequest(
                                        completed_agent.target,
                                        rate_limit_attempt=completed_agent.attempt,
                                        policy_attempt=completed_agent.policy_attempt,
                                        transient_attempt=next_transient_attempt,
                                        invocation_attempt=completed_agent.invocation_attempt + 1,
                                        retry_reason=_transient_retry_reason(rc),
                                        ready_at=time.monotonic() + delay,
                                    ),
                                )
                            else:
                                failures.append((completed_agent.name, rc))
                                _resource_finish_target(completed_agent.name)
                            continue
                        if rc == quota.RATE_LIMIT_RC:
                            if self._reactive_rate_limit_enabled() and completed_agent.attempt <= retry_limit:
                                _resource_pause_target(completed_agent.name)
                                rate_limited.append(
                                    _LaunchRequest(
                                        completed_agent.target,
                                        rate_limit_attempt=completed_agent.attempt + 1,
                                        policy_attempt=completed_agent.policy_attempt,
                                        transient_attempt=completed_agent.transient_attempt,
                                        invocation_attempt=completed_agent.invocation_attempt + 1,
                                        retry_reason="rate_limit",
                                    )
                                )
                                pause_for_rate_limit = True
                            else:
                                failures.append((completed_agent.name, rc))
                                _resource_finish_target(completed_agent.name)
                                stop_launching = True
                        else:
                            failures.append((completed_agent.name, rc))
                            _resource_finish_target(completed_agent.name)

                    if pause_for_rate_limit and any(rc != quota.RATE_LIMIT_RC for _, rc in failures):
                        # A permanent failure wins over 75, but permanent failures
                        # alone do not suppress independent batch targets.
                        for request in rate_limited:
                            name = self.target_name(request.target)
                            failures.append((name, quota.RATE_LIMIT_RC))
                            _resource_finish_target(name)
                        stop_launching = True

                    if stop_launching:
                        # A 75 that cannot be retried stops new quota-consuming
                        # work. Let agents already in the current wave finish.
                        if pending:
                            skipped = [self.target_name(request.target) for request in pending]
                            print(
                                f"[{_ts()}] Rate limit stopped new launches; "
                                f"skipping {len(skipped)} unstarted target(s): {', '.join(skipped)}"
                            )
                        for name, dropped in kept_tlc_tasks.items():
                            if name in tlc_waits:
                                # Its tasks still get the wait; they stop when it ends.
                                tlc_waits[name].retry_dropped = True
                            else:
                                tlc_tasks.stop_owned_tasks(dropped.work_dir, dropped.log)
                        kept_tlc_tasks.clear()
                        pending.clear()
                        rate_limited.clear()
                        pause_for_rate_limit = False
                    elif pause_for_rate_limit and not running and not tlc_waits:
                        names_to_retry = ", ".join(self.target_name(request.target) for request in rate_limited)
                        print(f"[{_ts()}] Rate limited: waiting before retrying {names_to_retry}")
                        self._wait_for_rate_limit()
                        # Retry only targets that returned 75. Successful targets
                        # stay complete, and untouched targets retain their place.
                        pending = rate_limited + pending
                        rate_limited = []
                        pause_for_rate_limit = False

                    if running or tlc_waits:
                        time.sleep(self.progress_config.poll_seconds)
                    elif pending and not pause_for_rate_limit and not stop_launching:
                        next_ready = min(request.ready_at for request in pending)
                        delay = max(0.0, next_ready - time.monotonic())
                        if delay:
                            time.sleep(min(self.progress_config.poll_seconds, delay))

                if not dry_run:
                    print(f"[{_ts()}] All agents completed.")
            except BaseException:
                self._terminate_agents(running)
                for wait in tlc_waits.values():
                    tlc_tasks.stop_owned_tasks(wait.agent.work_dir, wait.agent.log)
                if not dry_run:
                    for name in sorted(started_names):
                        try:
                            self.discard_target_output(ws, name, integrity_snapshot)
                        except (OSError, UnicodeError, ValueError) as exc:
                            print(f"ERROR: cannot invalidate output for {name}: {exc}")
                    _refresh_target_indexes(ws, names)
                raise

        if self.key in CONTEXT_CONTROL_PHASES and failures and all(rc == CONFIRMATION_YIELD_RC for _, rc in failures):
            print(self.yield_message)
            return CONFIRMATION_YIELD_RC

        integrity_failures = self.audit_output_integrity(
            ws,
            [name for name in names if name in completed_names],
            integrity_snapshot,
            adapter=adapter,
            dry_run=dry_run,
        )
        finalized = self.finalize_outputs(
            ws,
            [name for name in names if name in successful_names],
            adapter=adapter,
            dry_run=dry_run,
        )
        failed_names = {name for name, _ in failures}
        finalized = [(name, rc) for name, rc in finalized if name not in failed_names]
        invalid_names = {name for name, _ in integrity_failures + finalized}
        handoff_failures = self.check_handoff(
            ws,
            [name for name in names if name in successful_names and name not in invalid_names],
            dry_run=dry_run,
        )
        invalid_names.update(name for name, _ in handoff_failures)
        if not dry_run:
            for name in sorted(successful_names - invalid_names):
                publish_required = name not in accepted_names
                if not publish_required:
                    try:
                        summary_info = (ws.work_dir(name) / "summary.md").lstat()
                    except OSError:
                        publish_required = True
                    else:
                        publish_required = not stat.S_ISREG(summary_info.st_mode)
                if publish_required:
                    try:
                        self.publish_target_output(ws, name, integrity_snapshot)
                    except (OSError, UnicodeError, ValueError) as exc:
                        finalized.append((name, 1))
                        invalid_names.add(name)
                        print(f"ERROR: cannot publish output for {name}: {exc}")
                        continue
                try:
                    resumelib.mark_completed(("phase", self.key, name))
                except resumelib.ResumeError as exc:
                    finalized.append((name, 1))
                    print(f"ERROR: {exc}")
                    continue
                if name in started_names:
                    published_names.add(name)

            for name in sorted(started_names - published_names):
                try:
                    self.discard_target_output(ws, name, integrity_snapshot)
                except (OSError, UnicodeError, ValueError) as exc:
                    finalized.append((name, 1))
                    print(f"ERROR: cannot invalidate output for {name}: {exc}")

        self.summarize(ws, names)
        if not dry_run:
            _refresh_target_indexes(ws, names)
            self._acceptance(ws, names)
        if failures:
            print()
            print("Agent failures:")
            for name, rc in failures:
                print(f"  FAILED  {name}: adapter exited {rc}")
            if any(rc == 127 for _, rc in failures):
                binary = runtime.agent_command(agent)
                if binary and shutil.which(binary) is None:
                    print(f"Cannot find '{binary}' on PATH for --agent={agent}.")
                    print("Install the agent CLI and sign in, or use --agent to select an installed agent.")
        if finalized:
            print()
            print("Output validation failures:")
            for name, rc in finalized:
                print(f"  FAILED  {name}: invalid phase output (exit {rc})")
        if handoff_failures:
            print()
            print("Handoff validation failures:")
            for name, rc in handoff_failures:
                print(f"  FAILED  {name}: next-phase prerequisites not met (exit {rc})")
        if integrity_failures:
            print()
            print("Output integrity failures:")
            for name, rc in integrity_failures:
                print(f"  FAILED  {name}: protected output was restored (exit {rc})")
        result = self._failure_code(failures + integrity_failures + finalized + handoff_failures)
        if result == 0 and not dry_run:
            try:
                resumelib.clear_completed(phase_prefix)
            except resumelib.ResumeError as exc:
                print(f"ERROR: {exc}")
                return 1
        return result

    def run_alternate(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        claude_alias: str,
        max_parallel: int,
        max_turns: str,
        dry_run: bool,
    ) -> int | None:
        """Hook: let a phase run its targets its own way instead of the default
        single-agent `_launch` loop. Return an exit code to mean "handled, stop
        here"; return None (the default) to fall through to the single-agent
        loop. Overridden by BugConfirmationPhase for parallel per-finding
        confirmation."""
        return None

    def finalize_outputs(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        """Validate phase-specific output that cannot be trusted to the agent.

        The default has no extra contract. A returned target/code pair is folded
        into normal agent failures so downstream phases cannot consume an
        invalid artifact after a nominally successful adapter exit.
        """
        return []

    def resolved_handoff_inputs(self) -> tuple[str, ...]:
        return self.handoff_inputs

    def check_handoff(
        self,
        ws: Workspace,
        names: list[str],
        *,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        """Reuse the consumer's prerequisite check before publishing success.

        The consumer runs this same ``check()`` again when it starts. Checking
        both sides of a potentially long wait catches incomplete producer runs
        immediately without creating a second output-contract implementation.
        ``check()`` only looks at paths, so the consumer's ``handoff_inputs``
        must also not be empty here.
        """
        if dry_run or not names or self.next_phase_key is None:
            return []
        next_phase = PHASES[self.next_phase_key]
        print()
        print(f"Checking handoff to {self.next_phase_key}...")
        failures: list[tuple[str, int]] = []
        for name in names:
            if not next_phase.check(ws, [name]):
                failures.append((name, 1))
                continue
            wd = ws.work_dir(name)
            empty = [
                r
                for r in next_phase.resolved_handoff_inputs()
                if (wd / r).is_file() and not output_contract.has_content(wd / r)
            ]
            if empty:
                print(f"  {name:<20} EMPTY {', '.join(empty)}")
                failures.append((name, 1))
        return failures

    def capture_output_integrity(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        dry_run: bool,
    ) -> Any:
        """Capture phase-owned immutable output before any adapter runs."""
        return None

    def audit_output_integrity(
        self,
        ws: Workspace,
        names: list[str],
        snapshot: Any,
        *,
        adapter: Path,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        """Restore protected output after every adapter that actually ended."""
        return []

    # ── acceptance layer (stop gate) ──
    def _acceptance(self, ws: Workspace, names: list[str]) -> None:
        """Audit each target's phase contract after the agents exit: deliverable
        present, or an explicit BLOCKED.md declaring failure. Alarm-only by
        design — the exit code stays 0 (downstream prerequisite gates still stop
        the pipeline); this makes a slipped-through failure loud instead of a
        silent all-OK summary. Contract lives in src/specular/stop_gate.py."""
        gate = SPECULAR_ROOT / "src" / "specular" / "stop_gate.py"
        failures: list[tuple[str, str]] = []
        for name in names:
            try:
                r = subprocess.run(
                    [sys.executable, str(gate), "accept", self.key, str(ws.work_dir(name))],
                    capture_output=True,
                    text=True,
                )
            except OSError:
                continue  # fail-open for THIS target only; still audit the rest
            if r.returncode != 0:
                failures.append((name, (r.stdout or r.stderr).strip()))
        if failures:
            print()
            print("Acceptance gate:")
            for name, msg in failures:
                print(f"  FAILED  {name}: {msg}")

    def _prepare_launch(
        self, ws: Workspace, name: str, request: _LaunchRequest, adapter: Path, dry_run: bool
    ) -> _PreparedLaunch:
        """Resolve only the instructions this turn will send, before changing its checkpoint or outputs."""
        prompt = self.build_prompt(ws, request.target)
        files = self.agent_files(ws, name)
        resume_state = _resume_state_path(files["log"])
        repo_dir = ws.find_repo_dir(name)
        launch_cwd = Path.cwd().resolve()
        if ws.uses_private_source():
            if not repo_dir:
                raise RuntimeError(f"private source is missing for {name!r}")
            launch_cwd = Path(repo_dir)
        if not dry_run and resumelib.enabled():
            claim = resumelib.preview_turn(("phase", self.key, name), resume_state)
        else:
            claim = resumelib.ResumeClaim(
                attempt=request.invocation_attempt,
                manual=False,
                resumable=(dry_run or request.invocation_attempt > 1) and resume_state.is_file(),
            )
        ladder = Ladder()
        if claim.attempt > 1:
            known = self._ladder_map().get(name)
            if known is not None:
                ladder = replace(known)
            elif self.carry_retry_budgets:
                ladder = Ladder.from_cursor(claim)
            if self.carry_retry_budgets:
                # A CI confirmation handoff continues the same conversation and its spent budgets.
                request = replace(
                    request,
                    rate_limit_attempt=max(request.rate_limit_attempt, claim.rate_limit_attempt),
                    policy_attempt=max(request.policy_attempt, claim.policy_attempt),
                    transient_attempt=max(request.transient_attempt, claim.transient_attempt),
                )
        if claim.resumable:
            ladder.fresh_pending = False
        if request.policy_step is not None:
            ladder.begin(request.policy_step)
        resumable = claim.resumable and request.policy_step is not Step.FRESH
        reason = "policy" if request.policy_attempt > 0 and not resumable else request.retry_reason
        prompt = _policy_turn_prompt(
            prompt,
            "manual" if claim.manual else reason,
            resumable=resumable,
            manual_extra=self._manual_prompt_extra(ws, name) if claim.manual else "",
            step=request.policy_step,
            ladder=ladder,
        )
        try:
            prompt = materialize_skill_refs(
                prompt, adapter, cwd=launch_cwd, codex_profile=self._codex_profile, isolated=ws.uses_private_source()
            )
        except (OSError, ValueError) as exc:
            if claim.attempt == 1 and not dry_run and resumelib.enabled() and self.key not in CONTEXT_CONTROL_PHASES:
                resumelib.record_blocked_launch(self.key, name, files["prompt"], launch_cwd)
            raise SystemExit(f"ERROR: Cannot prepare the agent instructions for {name}: {exc}") from exc
        return _PreparedLaunch(request, files, repo_dir, launch_cwd, claim, ladder, prompt)

    def _launch(
        self,
        ws: Workspace,
        name: str,
        prepared: _PreparedLaunch,
        dry_run: bool,
        max_turns: str,
        claude_alias: str,
        adapter: Path,
        *,
        owner: list[progress.RunningAgent] | None = None,
    ) -> progress.RunningAgent | None:
        request, files = prepared.request, prepared.files
        claim, ladder = prepared.claim, prepared.ladder
        repo_dir, launch_cwd = prepared.repo_dir, prepared.cwd
        policy_step, invocation_attempt = request.policy_step, claim.attempt
        for d in files["mkdirs"]:
            d.mkdir(parents=True, exist_ok=True)
        resume_state = _resume_state_path(files["log"])
        activity_sidecar = files["log"].with_suffix(".activity.jsonl")
        attempt_files = (
            files["prompt"],
            files["log"],
            last_message_path(files["log"]),
            activity_sidecar,
            files["log"].with_suffix(".raw.json"),
            files["log"].with_suffix(".usage.json"),
        )
        compaction_receipt: Path | None = None
        resume_logical = ("phase", self.key, name)
        if not dry_run and resumelib.enabled():
            checkpoint_model, checkpoint_effort = _checkpoint_tuning(adapter, self._model, self._effort)
            resumelib.prepare_turn(
                resume_logical,
                preview=claim,
                phase=self.key,
                target=name,
                kind="phase",
                adapter=adapter,
                model=checkpoint_model,
                effort=checkpoint_effort,
                codex_profile=self._codex_profile,
                claude_alias=claude_alias,
                cwd=launch_cwd,
                resume_state=resume_state,
                prompt_file=files["prompt"],
                log_file=files["log"],
            )
        archived_attempts: dict[Path, Path] = {}
        if not dry_run:
            self._ladder_map()[name] = ladder
            if resumelib.enabled():
                resumelib.update_turn(
                    resume_logical,
                    rate_limit_attempt=request.rate_limit_attempt,
                    policy_attempt=request.policy_attempt,
                    transient_attempt=request.transient_attempt,
                    invocation_attempt=invocation_attempt,
                    retry_reason="manual" if claim.manual else request.retry_reason,
                    **ladder.cursor(),
                )
            if invocation_attempt == 1:
                _clear_attempt_archives((*attempt_files, *_policy_compaction_archives(files["log"])))
                _clear_resume_state(resume_state)
                if not claim.manual:
                    self.prepare_fresh_outputs(ws, name)
            else:
                archived_attempts = _archive_attempt(attempt_files, invocation_attempt - 1)
            if policy_step is Step.FRESH:
                # The fresh conversation keeps the workspace, not the session.
                _clear_resume_state(resume_state)
                _resource_note_policy(ws.work_dir(name), "fresh_conversation")
            elif policy_step is Step.COMPACT:
                compaction_receipt = _attempt_path(policy_recovery.compaction_receipt(files["log"]), invocation_attempt)
        files["prompt"].write_text(prepared.prompt)
        print(f"[{_ts()}] Launching agent: {name}")
        if dry_run:
            tuning = _model_effort_argv(adapter, self._model, self._effort, self._codex_profile, self._agy_project)
            tuning_text = (" " + " ".join(tuning)) if tuning else ""
            print(
                f"  [DRY RUN] {adapter} {self.dry_prompt_flag}=<prompt> "
                f"--max-turns={max_turns} --claude-alias={claude_alias}{tuning_text} "
                f"--log={files['log']} --resume-state={resume_state} --background"
            )
            print(f"  Prompt saved: {files['prompt']}")
            return None
        system_prompt_args = _system_prompt_argv(files["prompt"])
        # Generic stop-gate interface (src/specular/stop_gate.py): tell the
        # adapter which phase this agent runs and where its work dir is, so
        # hook-capable adapters arm the completion gate. Per-launch env copy,
        # not os.environ: targets differ under --max-parallel.
        env = os.environ.copy()
        env.pop("SPECULAR_CI_BORROW_LEASE", None)
        for key in (RESOURCE_INVOCATION_ENV, RESOURCE_ROOT_ENV, RESOURCE_PHASE_ENV):
            env.pop(key, None)
        env["SPECULAR_PHASE"] = self.key
        env["SPECULAR_WORK_DIR"] = str(ws.work_dir(name))
        if repo_dir:
            env["SPECULAR_TARGET_REPO_DIR"] = repo_dir
        if ws.uses_private_source():
            env["PWD"] = str(launch_cwd)
            sanitize_snapshot_git_environment(env, ceiling=ws.private_git_ceiling([name]))
        else:
            env["PWD"] = str(launch_cwd)
        work_dir = ws.work_dir(name)
        with contextlib.suppress(OSError):
            activity_sidecar.unlink()
        # SPECULAR_PROGRESS=off disables the retained activity sidecar and live
        # reporting. Resume-capable adapters may still consume a private
        # structured stream so they can durably capture the exact native session
        # ID; that temporary capture is not progress telemetry.
        env.pop("SPECULAR_ACTIVITY_LOG", None)
        if progress.enabled():
            env["SPECULAR_ACTIVITY_LOG"] = str(activity_sidecar)
        # Do not report launcher plumbing as agent work. The generic adapter
        # contract derives raw/usage data from the .log stem, so ignore those
        # files as well when they live in the workspace.
        runtime_files = (
            files["prompt"],
            _system_prompt_path(files["prompt"]),
            files["pid"],
            files["log"],
            last_message_path(files["log"]),
            activity_sidecar,
            files["log"].with_suffix(".raw.json"),
            files["log"].with_suffix(".usage.json"),
            resume_state,
        )
        ignored: set[Path] = set()
        for path in runtime_files:
            with contextlib.suppress(ValueError):
                ignored.add(path.relative_to(work_dir))
        snapshot = progress.workspace_snapshot(work_dir, ignored)
        if policy_step is Step.FRESH:
            ladder.baseline = policy_recovery.workspace_snapshot(
                [work_dir], [*runtime_files, *_policy_compaction_archives(files["log"])]
            )
        prelaunch_log_stamp = progress.file_stamp(files["log"])
        activity_log = activity_sidecar
        prelaunch_activity_stamp = progress.file_stamp(activity_log)
        proc: subprocess.Popen[bytes] | None = None
        launched: progress.RunningAgent | None = None
        try:
            usage_path = files["log"].with_suffix(".usage.json")
            _resource_note_agent(
                work_dir,
                files["log"],
                attempt=invocation_attempt,
                archived_usage_path=archived_attempts.get(usage_path),
            )
            command = [
                str(adapter),
                f"--prompt-file={files['prompt']}",
                f"--max-turns={max_turns}",
                f"--claude-alias={claude_alias}",
                *_model_effort_argv(adapter, self._model, self._effort, self._codex_profile, self._agy_project),
                f"--log={files['log']}",
                f"--resume-state={resume_state}",
                *system_prompt_args,
                "--background",
            ]
            if self.key in CONTEXT_CONTROL_PHASES:
                command = [sys.executable, str(SCRIPT_DIR / "context_runner.py"), *command]
            if compaction_receipt is not None:
                command = policy_recovery.compact_command(
                    command,
                    adapter_name=adapter.stem,
                    resume_state=resume_state,
                    receipt=compaction_receipt,
                    claude_alias=claude_alias,
                    usage=usage_path,
                    root=SPECULAR_ROOT,
                )
            tlc_tasks.prepare_environment(env, files["log"], SPECULAR_ROOT)
            silence_since = _start_silence_clock(files["log"], self._silence_timeout)
            proc = subprocess.Popen(
                command,
                env=env,
                cwd=launch_cwd,
                start_new_session=True,
                pass_fds=resumelib.inherited_run_lock_fds(),
            )
            launched = progress.RunningAgent(
                name=name,
                proc=proc,
                work_dir=work_dir,
                log=files["log"],
                activity_log=activity_log,
                ignored=ignored,
                reported_snapshot=snapshot,
                log_stamp=prelaunch_log_stamp,
                activity_stamp=prelaunch_activity_stamp,
                adapter_name=adapter.stem,
                target=request.target,
                attempt=request.rate_limit_attempt,
                policy_attempt=request.policy_attempt,
                transient_attempt=request.transient_attempt,
                invocation_attempt=invocation_attempt,
                resume_state=resume_state,
                policy_step=policy_step.value if policy_step is not None else "",
                policy_receipt=compaction_receipt,
                silence_since=silence_since,
            )
            if owner is not None:
                owner.append(launched)
            files["pid"].write_text(f"{proc.pid}\n")
            print(f"  PID={proc.pid}  Log: {files['log']}")
        except BaseException:
            # Own the Popen immediately: construction, registration, pid writes,
            # logging, and signal delivery all stay inside the cleanup boundary.
            if proc is not None:
                self._terminate_processes([proc], announce=False)
            if owner is not None and launched in owner:
                owner.remove(launched)
            raise
        return launched


def _model_effort_argv(
    adapter: Path,
    model: str | None,
    effort: str | None,
    codex_profile: str | None = None,
    agy_project: str | None = None,
) -> list[str]:
    """Build adapter tuning flags without collapsing "unset" and "empty".

    Claude phase launches deliberately default to ``max`` so an ambient
    ``CLAUDE_EFFORT`` injected by an IDE cannot silently downgrade a pipeline.
    Codex and Copilot receive no effort flag when unspecified and therefore use
    their own environment/config defaults.  An explicit empty value is always
    forwarded so the adapter can clear its environment fallback and return to
    the underlying CLI's configured default.  A Codex profile is forwarded only
    when one was selected; an Antigravity project is forwarded only to the
    Antigravity CLI adapter.
    """
    argv: list[str] = []
    if model is not None:
        argv.append(f"--model={model}")
    if effort is not None:
        argv.append(f"--effort={effort}")
    elif adapter.stem == "claude-code":
        argv.append("--effort=max")
    if codex_profile is not None:
        argv.append(f"--codex-profile={codex_profile}")
    if agy_project is not None and adapter.stem == "agy":
        argv.append(f"--agy-project={agy_project}")
    return argv


def _codex_profile_option_error(agent: str, codex_profile: str | None) -> str | None:
    """Reject a Codex profile that the selected adapter cannot honor."""
    if codex_profile is None:
        return None
    if agent != "codex":
        return f"--codex-profile requires --agent=codex (got --agent={agent})"
    name_error = codex_profile_name_error(codex_profile)
    if name_error is not None:
        return f"--codex-profile {name_error}"
    return None


def _checkpoint_tuning(adapter: Path, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """Return the exact tuning values forwarded to the adapter."""
    forwarded_model: str | None = None
    forwarded_effort: str | None = None
    for arg in _model_effort_argv(adapter, model, effort):
        if arg.startswith("--model="):
            forwarded_model = arg.removeprefix("--model=")
        elif arg.startswith("--effort="):
            forwarded_effort = arg.removeprefix("--effort=")
    return forwarded_model, forwarded_effort


def run_agent_blocking(
    adapter: Path,
    prompt: str,
    prompt_file: Path,
    log_file: Path,
    *,
    phase_key: str,
    work_dir: Path,
    claude_alias: str,
    gate_work_dir: Path | None = None,
    cwd: str | Path | None = None,
    max_turns: str = "0",
    stop_gate: bool = False,
    model: str | None = None,
    effort: str | None = None,
    codex_profile: str | None = None,
    agy_project: str | None = None,
    policy_retries: int = DEFAULT_POLICY_RETRIES,
    transient_resumes: int = DEFAULT_TRANSIENT_RESUMES,
    silence_timeout: int = DEFAULT_SILENCE_TIMEOUT,
    policy_state: PolicyRetryState | None = None,
    resume_logical: tuple[str, ...] | None = None,
    resume_phase: str | None = None,
    resume_target: str = "",
    resume_kind: str = "turn",
    resume_finding_id: str | None = None,
    manual_prompt_extra: str = "",
    resume_from: Path | None = None,
    before_launch: Callable[[], None] | None = None,
) -> tuple[int, str]:
    """Run an agent turn, blocking, and return (returncode, log text).

    The blocking sibling of `Phase._launch`: it shares the same adapter path, the
    same flag set (`--prompt-file` / `--max-turns` / `--claude-alias` /
    `--model` / `--effort` / `--log`), and the same stop-gate env keys — but
    drops `--background` so the caller can read the result before issuing the
    next turn. That is the shape a per-finding confirmation debate needs (turn
    N+1 reads turn N's output), which the fire-all-then-wait `_launch` loop
    cannot express.

    ``SPECULAR_WORK_DIR`` remains the target workspace used by the outer sandbox.
    ``gate_work_dir`` may narrow the execution gate's state and PID scan to one
    parallel worker without narrowing that sandbox; it defaults to ``work_dir``.
    Per-turn calls use a phase key with no deliverable contract by default: a
    phase deliverable (`confirmed-bugs.md`) exists only after all findings
    aggregate, never after one turn. ``stop_gate=True`` opts back into the
    original phase key and therefore its deliverable contract. Rate-limit (exit
    75) is the caller's concern. A provider policy block (exit 76) advances up
    to ``policy_retries`` continuation levels. A retryable provider/transport
    failure (exit 74) resumes up to ``transient_resumes`` times with bounded
    backoff; a credential-refresh failure (exit 72) takes the same path only
    while fewer than ``AUTH_REFRESH_RESUMES`` resumes have been used. Every
    retry reuses the exact native session captured in a state
    file; if the CLI failed before emitting an ID, Specular safely replays the
    original prompt. Callers that automatically replay exit 75 may pass
    ``policy_state`` so the native session and both budgets survive that wait.
    The caller must discard that state after any non-75 terminal result.
    ``resume_from`` binds a new logical turn to another turn's native session
    state, so its first invocation continues that exact conversation. Its
    retries replay the original prompt (with the policy note after a policy
    block) instead of a generic continuation. The caller must use that turn's
    cwd, adapter, and tuning.
    """
    if policy_retries < 0:
        raise ValueError("policy_retries must be a non-negative integer")
    if transient_resumes < 0:
        raise ValueError("transient_resumes must be a non-negative integer")
    caller_cwd = Path.cwd()
    adapter = adapter if adapter.is_absolute() else (caller_cwd / adapter).resolve()
    prompt_file = prompt_file if prompt_file.is_absolute() else (caller_cwd / prompt_file).resolve()
    log_file = log_file if log_file.is_absolute() else (caller_cwd / log_file).resolve()
    work_dir = work_dir if work_dir.is_absolute() else (caller_cwd / work_dir).resolve()
    gate_dir = gate_work_dir or work_dir
    gate_dir = gate_dir if gate_dir.is_absolute() else (caller_cwd / gate_dir).resolve()
    run_cwd = None if cwd is None else Path(cwd)
    if run_cwd is not None and not run_cwd.is_absolute():
        run_cwd = (caller_cwd / run_cwd).resolve()

    try:
        prompt = materialize_skill_refs(
            prompt, adapter, cwd=run_cwd, codex_profile=codex_profile, isolated=phase_key == "bug_confirmation"
        )
    except (OSError, ValueError) as exc:
        if resume_logical and resume_target and resumelib.enabled():
            resumelib.record_blocked_launch(
                resume_phase or phase_key, resume_target, prompt_file, caller_cwd, logical=resume_logical
            )
        message = f"ERROR: Cannot prepare the agent instructions: {exc}"
        print(message, file=sys.stderr)
        return 1, message
    if before_launch is not None:
        before_launch()
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    resume_state = _resume_state_path(log_file)
    activity_file = log_file.with_suffix(".activity.jsonl")
    attempt_files = (
        prompt_file,
        log_file,
        last_message_path(log_file),
        activity_file,
        log_file.with_suffix(".raw.json"),
        log_file.with_suffix(".usage.json"),
    )
    env = os.environ.copy()
    env.pop("SPECULAR_CI_BORROW_LEASE", None)
    for key in (RESOURCE_INVOCATION_ENV, RESOURCE_ROOT_ENV, RESOURCE_PHASE_ENV):
        env.pop(key, None)
    env["SPECULAR_PHASE"] = phase_key if stop_gate else f"{phase_key}_turn"
    env["SPECULAR_WORK_DIR"] = str(work_dir)
    env["SPECULAR_STOP_GATE_WORK_DIR"] = str(gate_dir)
    # subprocess cwd changes the process's real working directory but does not
    # rewrite an explicitly inherited PWD.  OpenCode prefers PWD over getcwd()
    # when selecting its project root, so keep both views on the trusted cwd.
    if run_cwd is not None:
        env["PWD"] = str(run_cwd)
    if env.get(SNAPSHOT_MODE_ENV):
        # Confirmation agents start in a trusted output cwd, then work in the
        # sibling private source.  The ceiling therefore belongs to the target
        # root, not the launch cwd.
        git_ceiling = str(work_dir.resolve().parent)
        if os.pathsep in git_ceiling:
            raise RuntimeError("private target path cannot be represented in GIT_CEILING_DIRECTORIES")
        sanitize_snapshot_git_environment(env, ceiling=git_ceiling)
    if run_cwd is not None:
        _pin_sandbox_config(env, caller_cwd)
    cmd = [
        str(adapter),
        f"--prompt-file={prompt_file}",
        f"--max-turns={max_turns}",
        f"--claude-alias={claude_alias}",
        *_model_effort_argv(adapter, model, effort, codex_profile, agy_project),
        f"--log={log_file}",
        f"--resume-state={resume_state}",
        *_system_prompt_argv(prompt_file),
    ]
    state = policy_state if policy_state is not None else PolicyRetryState()
    # Parallel confirmation turns share a phase key; name the target and finding.
    tlc_wait_name = " ".join(filter(None, (resume_target, resume_finding_id))) or phase_key
    claim = resumelib.ResumeClaim(attempt=1, manual=False, resumable=False)
    if resume_logical is not None:
        checkpoint_model, checkpoint_effort = _checkpoint_tuning(adapter, model, effort)
        claim = resumelib.prepare_turn(
            resume_logical,
            phase=resume_phase or phase_key,
            target=resume_target,
            kind=resume_kind,
            adapter=adapter,
            model=checkpoint_model,
            effort=checkpoint_effort,
            codex_profile=codex_profile,
            claude_alias=claude_alias,
            cwd=run_cwd,
            resume_state=resume_state,
            prompt_file=prompt_file,
            log_file=log_file,
            finding_id=resume_finding_id,
        )
    with state._lock:
        if claim.attempt > 1 and state.invocation_attempt == 0:
            # First sight of this turn in this process: restore its ladder position.
            state.ladder = Ladder.from_cursor(claim)
        if claim.attempt > 1:
            state.policy_attempt = max(state.policy_attempt, claim.policy_attempt)
            state.transient_attempt = max(state.transient_attempt, claim.transient_attempt)
            state.invocation_attempt = max(
                state.invocation_attempt,
                claim.invocation_attempt,
                claim.attempt - 1,
            )
            if not claim.manual and state.retry_reason == "fresh":
                state.retry_reason = claim.retry_reason
        if not 0 <= state.policy_attempt <= policy_retries:
            raise ValueError("policy_state attempt must be within policy_retries")
        if not 0 <= state.transient_attempt <= transient_resumes:
            raise ValueError("policy_state transient attempt must be within transient_resumes")
        if claim.manual:
            state.resume_state = resume_state
            state.retry_reason = "manual"
        if state.resume_state is None:
            _clear_attempt_archives((*attempt_files, *_policy_compaction_archives(log_file)))
            _clear_resume_state(resume_state)
            state.resume_state = resume_state
        elif state.resume_state != resume_state:
            raise ValueError("policy_state belongs to a different logical turn")
        # A fresh recovery conversation deliberately leaves the seeded session.
        if resume_from is not None and not resume_state.is_file() and state.ladder.conversation == 0:
            _seed_resume_state(resume_from, resume_state)

        def persist_cursor() -> None:
            if resume_logical is not None:
                resumelib.update_turn(
                    resume_logical,
                    rate_limit_attempt=claim.rate_limit_attempt,
                    policy_attempt=state.policy_attempt,
                    transient_attempt=state.transient_attempt,
                    invocation_attempt=state.invocation_attempt,
                    retry_reason=state.retry_reason,
                    **state.ladder.cursor(),
                )

        # Confirmation agents start in a hidden per-turn cwd inside their finding
        # directory, so that cwd is observed as its own root.
        progress_roots = [gate_dir, *([run_cwd] if run_cwd is not None and run_cwd != gate_dir else [])]
        runtime_files = [
            *_policy_runtime_files(log_file, prompt_file, _system_prompt_path(prompt_file)),
        ]

        def snapshot() -> policy_recovery.Snapshot:
            return policy_recovery.workspace_snapshot(progress_roots, runtime_files)

        keep_tlc_tasks = False
        try:
            while True:
                policy_attempt = state.policy_attempt
                step, state.policy_step = state.policy_step, None
                if state.ladder.fresh_pending and resume_state.is_file():
                    state.ladder.fresh_pending = False
                if step is not None:
                    state.ladder.begin(step)
                state.invocation_attempt += 1
                archived_attempts: dict[Path, Path] = {}
                if state.invocation_attempt > 1:
                    archived_attempts = _archive_attempt(attempt_files, state.invocation_attempt - 1)
                persist_cursor()
                receipt: Path | None = None
                if step is Step.FRESH:
                    # The fresh conversation keeps the workspace, not the session.
                    _clear_resume_state(resume_state)
                    _resource_note_policy(work_dir, "fresh_conversation")
                    state.ladder.baseline = snapshot()
                elif step is Step.COMPACT:
                    receipt = _attempt_path(policy_recovery.compaction_receipt(log_file), state.invocation_attempt)
                # A turn seeded from another session may fail before the provider
                # records its request, so every retry replays that request.
                resumable = resume_state.is_file() and resume_from is None
                prompt_reason = "policy" if policy_attempt > 0 and not resumable else state.retry_reason
                current_prompt = _policy_turn_prompt(
                    prompt,
                    prompt_reason,
                    resumable=resumable,
                    manual_extra=manual_prompt_extra if state.retry_reason == "manual" else "",
                    step=step,
                    ladder=state.ladder,
                )
                if resume_from is not None and state.retry_reason == "manual":
                    current_prompt += manual_prompt_extra  # like every other manual continuation
                prompt_file.write_text(current_prompt)
                with contextlib.suppress(OSError):
                    log_file.unlink()
                with contextlib.suppress(OSError):
                    last_message_path(log_file).unlink()

                usage_path = log_file.with_suffix(".usage.json")
                _resource_note_agent(
                    work_dir,
                    log_file,
                    attempt=state.invocation_attempt,
                    archived_usage_path=archived_attempts.get(usage_path),
                )
                run_cmd = cmd
                if receipt is not None:
                    run_cmd = policy_recovery.compact_command(
                        cmd,
                        adapter_name=adapter.stem,
                        resume_state=resume_state,
                        receipt=receipt,
                        claude_alias=claude_alias,
                        usage=usage_path,
                        root=SPECULAR_ROOT,
                    )
                keep_tlc_tasks = False
                compaction_failed = False
                next_step: Step | None = None
                retry = False
                try:
                    tlc_tasks.prepare_environment(env, log_file, SPECULAR_ROOT)
                    silence_since = _start_silence_clock(log_file, silence_timeout)
                    with subprocess.Popen(
                        run_cmd,
                        env=env,
                        cwd=run_cwd,
                        pass_fds=resumelib.inherited_run_lock_fds(),
                    ) as proc:
                        rc = _wait_blocking_turn(
                            proc, tlc_wait_name, log_file, work_dir, silence_since, silence_timeout
                        )
                    if receipt is not None:
                        if policy_recovery.compaction_completed(receipt):
                            _resource_note_policy(work_dir, "compaction")
                        else:
                            # The wrapper did not start the agent: no new TLC
                            # tasks to wait for, and the step's unit is reused.
                            compaction_failed = rc == POLICY_BLOCKED_RC
                    if rc == POLICY_BLOCKED_RC:
                        if compaction_failed:
                            _resource_forget_agent(work_dir, log_file)
                            state.ladder.compaction_failed()
                        else:
                            _resource_note_policy(work_dir, "interruption")
                            _wait_policy_tlc(tlc_wait_name, work_dir, log_file)
                        next_step = _policy_plan(
                            state.ladder,
                            spent=policy_attempt - (1 if compaction_failed else 0),
                            budget=policy_retries,
                            resume_state=resume_state,
                            adapter_name=adapter.stem,
                            codex_profile=codex_profile,
                            snapshot=snapshot,
                        )
                        retry = next_step is not None
                    # The policy retry below continues this turn; keep its TLC tasks.
                    keep_tlc_tasks = retry
                finally:
                    if not keep_tlc_tasks:
                        tlc_tasks.stop_owned_tasks(work_dir, log_file)
                persist_cursor()
                # A missing answer is an incomplete turn. Never read the log as one:
                # it also lists the agent's tool calls and its notes between them.
                text = read_answer(log_file)
                # Resource runtime is target-level wall time. A Phase 4a target can
                # have sibling turns running, so only outer target schedulers pause it.
                transient_limit = _transient_resume_limit(rc, transient_resumes)
                if transient_limit is not None and state.transient_attempt < transient_limit:
                    state.transient_attempt += 1
                    state.retry_reason = _transient_retry_reason(rc)
                    persist_cursor()
                    delay = _transient_resume_delay(state.transient_attempt)
                    mode = "resuming the exact session" if resume_state.is_file() else "retrying the original request"
                    print(
                        f"[{_ts()}] {_transient_failure_label(rc).capitalize()}; {mode} "
                        f"({state.transient_attempt}/{transient_limit}) after {delay:g}s"
                    )
                    time.sleep(delay)
                    continue
                if rc == POLICY_BLOCKED_RC and retry:
                    state.policy_attempt = policy_attempt if compaction_failed else policy_attempt + 1
                    state.retry_reason = "policy"
                    state.policy_step = next_step
                    persist_cursor()
                    cause = (
                        "Session compaction failed"
                        if compaction_failed
                        else "Provider policy interrupted the agent turn"
                    )
                    print(
                        f"[{_ts()}] {cause}; retrying with a revised request "
                        f"({state.policy_attempt}/{policy_retries}){_policy_retry_note(next_step, state.ladder)}"
                    )
                    continue
                if rc == POLICY_BLOCKED_RC and state.ladder.stalled_out():
                    print(f"[{_ts()}] Provider policy interrupted the agent turn{_policy_stop_note(state.ladder)}")
                if rc == quota.RATE_LIMIT_RC:
                    state.retry_reason = "rate_limit"
                    persist_cursor()
                return rc, text
        except BaseException:
            if keep_tlc_tasks:
                tlc_tasks.stop_owned_tasks(work_dir, log_file)
            raise


class CodeAnalysisPhase(Phase):
    key = "code_analysis"
    next_phase_key = "spec_generation"
    title = "Specular — Code Analysis Batch Runner"
    usage = r"""
Batch launcher: spawn one agent per target system for code analysis.
Each agent follows the code-analysis skill methodology and produces a modeling brief.

Usage:
  specular analyze [options] "name|github|lang|reference" [...]

Single-target (run from your project directory):
  cd my-project
  specular analyze "myproject|me/myproject|Go|Raft"

Batch (run from a directory containing multiple targets):
  cd case-studies
  specular analyze \
    "braft|brpc/braft|C++|Raft (Ongaro 2014)" \
    "sofa-jraft|sofastack/sofa-jraft|Java|Raft (Ongaro 2014)"

Options:
  --dry-run           Print commands without executing
  --check             Only verify repos exist
  --max-parallel=N    Max concurrent agents (default: 1)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --artifact=PATH     Source code path (default: $PWD for single target,
                      $PWD/<name>/artifact/<repo>/ for batch)

"""
    check_header = "Checking repositories..."
    check_fail_msg = (
        "ERROR: Some repositories are missing. Use --artifact=<path> or place repos under <name>/artifact/<repo>/."
    )
    check_ok_msg = "All repos OK."

    def target_name(self, target: str) -> str:
        # code_analysis targets are "name|github|lang|reference"; name is field 1.
        return _trim(target.split("|", 1)[0])

    def check(self, ws: Workspace, names: list[str]) -> bool:
        ok = True
        for name in names:
            repo_dir = ws.find_repo_dir(name)
            if repo_dir:
                # An explicit --artifact has already been validated as a
                # directory, but it need not be a Git checkout. Degrade the
                # optional commit count to "?" when git cannot inspect it.
                commits = "?"
                if Path(repo_dir).is_dir():
                    r = subprocess.run(
                        ["git", "rev-list", "--count", "HEAD"],
                        cwd=repo_dir,
                        capture_output=True,
                        text=True,
                    )
                    if r.returncode == 0:
                        commits = r.stdout.strip()
                print(f"  OK  {name} ({commits} commits)")
            else:
                print(f"  MISSING  {name} — use --artifact=<path> or place repo at {name}/artifact/<repo>/")
                ok = False
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        return {"log": wd / "agent.log", "pid": wd / "agent.pid", "prompt": wd / ".prompt.md", "mkdirs": [wd]}

    def build_prompt(self, ws: Workspace, target: str) -> str:
        # maxsplit=3: bash `IFS='|' read -r name github lang reference` folds any
        # further '|'-separated content (pipes included) into the reference field.
        parts = [_trim(x) for x in target.split("|", 3)]
        parts += [""] * (4 - len(parts))
        name, github, language, reference = parts[0], parts[1], parts[2], parts[3]
        repo_dir = ws.find_repo_dir(name)
        work_dir = ws.work_dir(name)
        prompt = f"""# Code Analysis Task

You are analyzing the following system:

- **Name**: {name}
- **GitHub**: {github}
- **Language**: {language}
- **Reference Algorithm**: {reference}
- **Repository**: {repo_dir}
- **Working Directory**: {work_dir}

## Instructions

Use the installed Specular skill {prompt_skill_ids("code-analysis")}. Read it in full and follow it exactly — it is the single source of methodology (its 4 phases, references, rules, Scenario modeling-brief format, and Category A/B handling).

Do everything the skill specifies. Do not add, relax, or override any step here. Scale the work to the requested scope; the skill sets no fixed counts or document-size targets.

## Output

Write your outputs to:
- `{work_dir}/modeling-brief.md` — The primary deliverable (handoff to Spec Generation)
- `{work_dir}/defect-ledger.json` — The brief's defect ledger (§ 6.2) in JSON (handoff to Bug Confirmation)
- `{work_dir}/analysis-report.md` — Detailed audit trail of all findings
"""
        prompt += notes_section(work_dir, first=True)
        return self._with_extra(ws, name, prompt)

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            brief = wd / "modeling-brief.md"
            report = wd / "analysis-report.md"
            if brief.is_file():
                n = _wc_l(brief)
                print(f"  OK  {name} -> modeling-brief.md ({n} lines)")
            elif report.is_file():
                n = _wc_l(report)
                print(f"  ~~  {name} -> analysis-report.md only ({n} lines, no modeling brief)")
            else:
                print(f"  --  {name} (no output)")


class SpecGenerationPhase(Phase):
    key = "spec_generation"
    next_phase_key = "harness_generation"
    handoff_inputs = ("modeling-brief.md",)
    title = "Specular — Spec Generation Batch Runner"
    usage = r"""
Batch launcher: spawn one agent per target system for TLA+ spec generation.
Each agent follows the spec-generation skill methodology and produces base/MC/Trace specs.

Usage:
  specular specgen [options] "name" [...]

Example:
  specular specgen cometbft
  specular specgen braft sofa-jraft dragonboat

Options:
  --dry-run           Print commands without executing
  --check             Only verify prerequisites exist
  --max-parallel=N    Max concurrent agents (default: 1)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --artifact=PATH     Explicit path to the artifact repo (bypasses auto-detection)

Prerequisites:
  - Selected agent CLI installed and authenticated
  - modeling-brief.md exists at <name>/.specular-output/modeling-brief.md
  - Source repo cloned at <name>/artifact/<repo>/ (or supplied via --artifact)

"""
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites. Run code analysis first."

    def check(self, ws: Workspace, names: list[str]) -> bool:
        ok = True
        byom_path = _byom_path()
        for name in names:
            brief = ws.work_dir(name) / "modeling-brief.md"
            repo_dir = ws.find_repo_dir(name)
            if byom_path is not None and (byom_path.is_file() or byom_path.is_dir()):
                line = f"  {name:<20} BYOM input OK"
            elif byom_path is not None:
                line = f"  {name:<20} BYOM input MISSING"
                ok = False
            elif brief.is_file():
                lines = _wc_l(brief)
                line = f"  {name:<20} modeling-brief.md ({lines} lines)"
            else:
                line = f"  {name:<20} MISSING modeling-brief.md"
                ok = False
            line += "  repo OK" if repo_dir else "  repo MISSING"
            if not repo_dir:
                ok = False
            print(line)
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        return {
            "log": wd / "spec-gen.log",
            "pid": wd / "spec-gen.pid",
            "prompt": wd / ".spec-gen-prompt.md",
            "mkdirs": [wd / "spec"],
        }

    def build_prompt(self, ws: Workspace, target: str) -> str:
        name = self.target_name(target)
        wd = ws.work_dir(name)
        spec_dir = wd / "spec"
        brief = wd / "modeling-brief.md"
        repo_dir = ws.find_repo_dir(name)
        byom_path = _byom_path()
        if byom_path is not None:
            stateright_byom = ""
            if model_backend.is_stateright():
                runtime_crate = model_backend.runtime_crate_path()
                stateright_byom = (
                    f"\n## Rust / Stateright Formalism Override\n\n"
                    f"This run uses `--checker=stateright` (NOT TLA+). For any missing Phase 2 deliverables, follow "
                    f"{prompt_skill_ids('stateright-spec-generation')} (instead of `spec-generation`) and leave a compiling "
                    f"Rust/Stateright crate under `{spec_dir}/` depending on `specular_stateright` at `{runtime_crate}`:\n"
                    f"- `{spec_dir}/Cargo.toml`, `{spec_dir}/src/base.rs`, `{spec_dir}/src/mc.rs`, "
                    f"`{spec_dir}/src/trace.rs`, `{spec_dir}/src/main.rs`, `{spec_dir}/brief-coverage.md`, "
                    f"and `{spec_dir}/instrumentation-spec.md`.\n"
                    f"- Verify `cargo check --manifest-path {spec_dir}/Cargo.toml` passes.\n"
                )
            prompt = f"""# BYOM Phase 2 Task: {name}

Use the installed Specular skill {prompt_skill_ids("byom")}. Read it in full and complete its Phase 2 responsibilities for this target.

- **User-provided artifacts**: {byom_path}
- **Source code**: {repo_dir}
- **Target workspace**: {wd}

Combine those artifacts with the target-specific instructions below. Reuse supplied work, perform the focused Scenario supplement, and leave the ordinary Phase 2 outputs ready for the harness phase.
{stateright_byom}"""
            prompt += notes_section(wd, first=False)
            return self._with_extra(ws, name, prompt)
        if model_backend.is_stateright():
            runtime_crate = model_backend.runtime_crate_path()
            prompt = f"""# Stateright Spec Generation Task

You are generating a Rust/Stateright specification for: **{name}**

## Inputs

- **Modeling Brief**: {brief}
- **Source Code**: {repo_dir}
- **Output Directory**: {spec_dir}
- **Shared Stateright Runtime Crate**: {runtime_crate}

## Instructions

Use the installed Specular skill {prompt_skill_ids("stateright-spec-generation")}. Read it in full and follow it exactly — it is the single source of methodology (its phases, Category A/B handling, `specular_stateright` crate conventions, and the mandatory brief-coverage self-audit).

Do everything the skill specifies. Do not add, relax, or override any step here. Scale the work to the requested scope; the skill sets no fixed counts or document-size targets.

## Output

Create the Rust specification crate under:
  {spec_dir}/

Expected files:
- `{spec_dir}/Cargo.toml` — Crate manifest depending on `specular_stateright` at `{runtime_crate}`
- `{spec_dir}/src/base.rs` — Base Stateright specification (state, actions, invariants, fairness)
- `{spec_dir}/src/mc.rs` — Model checking wrapper with bounded fault injection and named configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`)
- `{spec_dir}/src/trace.rs` — Trace validation adapter (Category A or B) implementing `validate_post_state`
- `{spec_dir}/src/main.rs` — `SpecApp` CLI entrypoint registering MC, liveness, and trace configs
- `{spec_dir}/brief-coverage.md` — Coverage audit mapping the requested scope and brief §2/§5/§6.1 to hunt configs and invariants
- `{spec_dir}/instrumentation-spec.md` — Instrumentation mapping
"""
        else:
            prompt = f"""# TLA+ Spec Generation Task

You are generating a TLA+ specification for: **{name}**

## Inputs

- **Modeling Brief**: {brief}
- **Source Code**: {repo_dir}
- **Output Directory**: {spec_dir}

## Instructions

Use the installed Specular skill {prompt_skill_ids("spec-generation")}. Read it in full and follow it exactly — it is the single source of methodology (its phases, references, rules, Category A/B handling, and the mandatory brief-coverage self-audit).

Do everything the skill specifies. Do not add, relax, or override any step here. Scale the work to the requested scope; the skill sets no fixed counts or document-size targets.

## Output

Create the output directory and write all files to:
  {spec_dir}/

Expected files:
- `{spec_dir}/base.tla` — Base specification
- `{spec_dir}/base.cfg` — Base config
- `{spec_dir}/MC.tla` — Model checking specification
- `{spec_dir}/MC.cfg` — Model checking config
- `{spec_dir}/brief-coverage.md` — Coverage audit mapping the requested scope and brief §2/§5/§6.1 to hunt cfgs and invariants
- `{spec_dir}/Trace.tla` — Trace validation specification
- `{spec_dir}/Trace.cfg` — Trace validation config
- `{spec_dir}/instrumentation-spec.md` — Instrumentation mapping
"""
        prompt += notes_section(wd, first=False)
        return self._with_extra(ws, name, prompt)

    def finalize_outputs(
        self, ws: Workspace, names: list[str], *, adapter: Path, dry_run: bool
    ) -> list[tuple[str, int]]:
        if dry_run:
            return []
        failures: list[tuple[str, int]] = []
        for name in names:
            wd = ws.work_dir(name)
            if not model_backend.is_stateright(work=wd):
                continue
            missing = [
                rel
                for rel in model_backend.STATERIGHT_SPEC_FILES
                if not (wd / rel).is_file() or not (wd / rel).read_bytes().strip()
            ]
            if missing:
                print(f"  {name}: missing required Stateright spec files: {', '.join(missing)}")
                failures.append((name, 1))
                continue
            spec_dir = wd / "spec"
            try:
                cargo = model_backend.cargo_tools()
                problem = model_backend.cargo_check_problem(spec_dir, cargo)
            except model_backend.CargoUnavailable as exc:
                print(f"  {name}: {exc}")
                failures.append((name, 1))
                continue
            if problem is not None:
                print(f"  {name}: {problem.splitlines()[0]}")
                failures.append((name, 1))
        return failures

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            spec_dir = wd / "spec"
            if model_backend.is_stateright(work=wd):
                expected = [
                    ("Cargo.toml", spec_dir / "Cargo.toml"),
                    ("src/base.rs", spec_dir / "src/base.rs"),
                    ("src/mc.rs", spec_dir / "src/mc.rs"),
                    ("src/trace.rs", spec_dir / "src/trace.rs"),
                    ("src/main.rs", spec_dir / "src/main.rs"),
                    ("instrumentation-spec.md", spec_dir / "instrumentation-spec.md"),
                ]
                count = sum(path.is_file() for _, path in expected)
                total = len(expected)
                if count == total:
                    n = _wc_l(spec_dir / "src/base.rs")
                    print(f"  OK  {name} -> {count}/{total} files (src/base.rs: {n} lines)")
                elif count > 0:
                    print(f"  ~~  {name} -> {count}/{total} files (incomplete)")
                    for label, path in expected:
                        if not path.is_file():
                            print(f"        missing: {label}")
                else:
                    print(f"  --  {name} (no output)")
                continue
            base = spec_dir / "base.tla"
            mc = spec_dir / "MC.tla"
            trace = spec_dir / "Trace.tla"
            instr = spec_dir / "instrumentation-spec.md"
            count = sum(f.is_file() for f in (base, mc, trace, instr))
            if count == 4:
                n = _wc_l(base)
                print(f"  OK  {name} -> {count}/4 files (base.tla: {n} lines)")
            elif count > 0:
                print(f"  ~~  {name} -> {count}/4 files (incomplete)")
                if not base.is_file():
                    print("        missing: base.tla")
                if not mc.is_file():
                    print("        missing: MC.tla")
                if not trace.is_file():
                    print("        missing: Trace.tla")
                if not instr.is_file():
                    print("        missing: instrumentation-spec.md")
            else:
                print(f"  --  {name} (no output)")

    def monitor_line(self, ws: Workspace) -> str | None:
        return self._monitor(ws, "spec-gen.log", "  Monitor: tail -f */.specular-output/spec-gen.log")


class HarnessGenerationPhase(Phase):
    key = "harness_generation"
    next_phase_key = "spec_validation"
    handoff_inputs = ("spec/base.tla", "spec/Trace.tla", "spec/instrumentation-spec.md")
    title = "Specular — Harness Generation (Phase 2.5)"
    usage = r"""
Batch launcher: spawn one agent per target system for harness generation (Phase 2.5).
Each agent instruments the source code and collects NDJSON traces for spec validation.

Usage:
  specular harness [options] "name" [...]

Example:
  specular harness cometbft
  specular harness braft sofa-jraft dragonboat
  specular harness --artifact=/path/to/repo myproject

Options:
  --dry-run           Print commands without executing
  --check             Only verify prerequisites exist
  --max-parallel=N    Max concurrent agents (default: 1)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --artifact=PATH     Explicit path to artifact repo (overrides auto-detection)

Prerequisites:
  - Selected agent CLI installed and authenticated
  - Phase 2 complete: spec/base.tla, spec/Trace.tla, spec/instrumentation-spec.md
  - Source repo at <name>/artifact/<repo>/ or specified via --artifact

"""
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites. Run spec generation (Phase 2) first."

    def resolved_handoff_inputs(self) -> tuple[str, ...]:
        return model_backend.harness_handoff_inputs()

    def check(self, ws: Workspace, names: list[str]) -> bool:
        ok = True
        byom_path = _byom_path()
        for name in names:
            wd = ws.work_dir(name)
            spec_dir = wd / "spec"
            repo_dir = ws.find_repo_dir(name)
            line = f"  {name:<20}"
            if model_backend.is_stateright(work=wd):
                specs_ok = all(
                    (spec_dir / rel).is_file()
                    for rel in ("Cargo.toml", "src/base.rs", "src/mc.rs", "src/trace.rs", "src/main.rs")
                )
            else:
                specs_ok = (spec_dir / "base.tla").is_file() and (spec_dir / "Trace.tla").is_file()
            if specs_ok:
                line += "specs OK"
            else:
                line += "specs MISSING"
                ok = False
            if (spec_dir / "instrumentation-spec.md").is_file():
                line += "  instr OK"
            else:
                line += "  instr MISSING"
                ok = False
            if byom_path is not None:
                if (ws.work_dir(name) / "modeling-brief.md").is_file():
                    line += "  brief OK"
                else:
                    line += "  brief MISSING"
                    ok = False
            line += "  repo OK" if repo_dir else "  repo MISSING"
            if not repo_dir:
                ok = False
            print(line)
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        return {
            "log": wd / "harness-gen.log",
            "pid": wd / "harness-gen.pid",
            "prompt": wd / ".harness-gen-prompt.md",
            "mkdirs": [wd / "harness", wd / "traces"],
        }

    def build_prompt(self, ws: Workspace, target: str) -> str:
        name = self.target_name(target)
        wd = ws.work_dir(name)
        spec_dir = wd / "spec"
        repo_dir = ws.find_repo_dir(name)
        byom_path = _byom_path()
        stateright = model_backend.is_stateright(work=wd)
        if byom_path is not None:
            stateright_harness_note = ""
            if stateright:
                stateright_harness_note = (
                    f"\n## Rust / Stateright Trace Validation\n\n"
                    f"This target uses `--checker=stateright`. Run trace smoke checks against `{spec_dir}/Cargo.toml` "
                    f"with `validate.sh -s {spec_dir}/Cargo.toml -c Trace {wd}/traces/*.ndjson` (NOT `Trace.tla`/`Trace.cfg`). "
                    f'Emit standard Specular NDJSON traces (`{{"tag":"trace","event":{{"name":...,"state":...}}}}` for Category A, '
                    f"or one merged NDJSON file per execution containing all threads' timebox records with `pid`, `start`, `end` integers for Category B — "
                    f"never split Category B threads into separate `.ndjson` files because `validate.sh` validates each file independently).\n"
                )
            prompt = f"""# BYOM Phase 2.5 Task: {name}

Use the installed Specular skill {prompt_skill_ids("byom")}. Read it in full and complete its Phase 2.5 responsibilities for this target.

- **User-provided artifacts**: {byom_path}
- **Source code**: {repo_dir}
- **Specification workspace**: {spec_dir}
- **Target workspace**: {wd}

Combine those artifacts with the target-specific instructions below. Reuse supplied instrumentation, harnesses, and traces; fill only what is missing or unusable; then leave the ordinary Phase 2.5 outputs ready for validation.
{stateright_harness_note}"""
            prompt += notes_section(wd, first=False)
            return self._with_extra(ws, name, prompt)
        if stateright:
            formalism_label = "Stateright"
            trace_spec_line = f"- **Trace spec**: {spec_dir}/src/trace.rs + {spec_dir}/Cargo.toml"
            base_spec_line = f"- **Base spec**: {spec_dir}/src/base.rs (for understanding spec actions)"
            smoke_note = (
                f"\n## Rust / Stateright Trace Validation Notes\n\n"
                f"This target uses **Rust + Stateright** (`--checker=stateright`), not TLA+:\n"
                f"- Skim `{spec_dir}/src/trace.rs` and `{spec_dir}/src/base.rs` (instead of `Trace.tla`/`Trace.cfg`).\n"
                f"- `specular_stateright::TraceEvent` directly reads Specular's Category A envelope "
                f'(`{{"tag":"trace","event":{{"name":"...","nid":"...","state":{{...}},"msg":{{...}}}}}}`) '
                f"as well as flat NDJSON objects, and Category B timebox intervals (`pid`, `start`, `end` integers).\n"
                f"- For **Category B**, write **one merged NDJSON file per execution** combining all threads' records "
                f'(and any `"tag":"config"` header) rather than separate per-thread files, because `validate.sh` validates each `.ndjson` file independently.\n'
                f"- Run the end-to-end trace smoke validation with "
                f"`validate.sh -s {spec_dir}/Cargo.toml -c Trace {wd}/traces/*.ndjson`.\n"
            )
        else:
            formalism_label = "TLA+"
            trace_spec_line = f"- **Trace spec**: {spec_dir}/Trace.tla + {spec_dir}/Trace.cfg"
            base_spec_line = f"- **Base spec**: {spec_dir}/base.tla (for understanding spec actions)"
            smoke_note = ""
        prompt = f"""# Trace Harness Generation Task: {name}

You are generating a trace harness for **{name}** — instrumenting the real source code to produce NDJSON traces for {formalism_label} trace validation.

## Inputs

- **Instrumentation spec**: {spec_dir}/instrumentation-spec.md
{trace_spec_line}
{base_spec_line}
- **Modeling brief**: {wd}/modeling-brief.md + {wd}/defect-ledger.json (the Scenarios and ledger rows the traces must reach)
- **Source code**: {repo_dir}

## Workflow

Use the installed Specular skill {prompt_skill_ids("harness-generation")}. Read it in full and follow it exactly — it is the single source of methodology (instrument real code, trace format, run.sh, real coverage and its target, end-to-end validation).

Do everything the skill specifies, including its coverage target. Do not add, relax, or override any step here.
{smoke_note}
## Output

Write all harness files to: {wd}/harness/
Collect traces to: {wd}/traces/

Expected outputs:
- `{wd}/harness/src/` — Trace emission module + test scenarios
- `{wd}/harness/apply.sh` — Apply instrumentation to artifact
- `{wd}/harness/run.sh` — One-command build + run + collect traces
- `{wd}/harness/INSTRUMENTATION.md` — Guide for Phase 3 agent to adjust instrumentation
- `{wd}/harness/trace-coverage.md` — Which model actions real executions cover, action by action
- `{wd}/traces/*.ndjson` — Trace files from test runs
"""
        prompt += notes_section(wd, first=False)
        return self._with_extra(ws, name, prompt)

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            harness_dir = wd / "harness"
            traces_dir = wd / "traces"
            has_run = (harness_dir / "run.sh").is_file()
            has_guide = (harness_dir / "INSTRUMENTATION.md").is_file()
            trace_count = len(list(traces_dir.rglob("*.ndjson"))) if traces_dir.is_dir() else 0
            if has_run and trace_count > 0:
                print(f"  OK  {name} -> run.sh: yes, traces: {trace_count}")
                if not has_guide:
                    print("        warning: missing INSTRUMENTATION.md")
                coverage = output_contract.trace_coverage_headline(wd)
                if coverage:
                    print(f"        {coverage}")
                elif (wd / output_contract.TRACE_COVERAGE_FILE).is_file():
                    print("        warning: trace-coverage.md does not open with its coverage totals")
                else:
                    print("        warning: missing trace-coverage.md")
            elif has_run:
                print(f"  ~~  {name} -> run.sh: yes, traces: 0 (no traces generated)")
            else:
                print(f"  --  {name} (no harness output)")

    def monitor_line(self, ws: Workspace) -> str | None:
        return self._monitor(ws, "harness-gen.log", "  Monitor: tail -f */.specular-output/harness-gen.log")


class BugClassificationPhase(Phase):
    key = "bug_classification"
    title = "Specular — Bug Classification Batch Runner"
    usage = r"""
Batch launcher: spawn one agent per target system for Phase 4b final reporting.
Classify the full confirmation record without changing its findings.
Specular adds ratings and impact explanations to confirmed-bugs.md and updates summary.md.

Usage:
  specular classify [options] "name" [...]

Example:
  specular classify libgomp_3 autobahn_3

Options:
  --dry-run           Print commands without executing
  --check             Only verify prerequisites exist
  --max-parallel=N    Max concurrent agents (default: 1)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)

Prerequisites:
  - A completed confirmation phase for each target

"""
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites. Run Phase 4a ('specular confirm') first."
    accepts_artifact = False  # this launcher takes no --artifact
    artifact_rejection_message = (
        "ERROR: classify does not accept --artifact; this phase reads the existing "
        ".specular-output/confirmed-bugs.md and does not inspect source code."
    )
    dry_prompt_flag = "--prompt-file"  # its dry-run line shows --prompt-file=<prompt>

    def check(self, ws: Workspace, names: list[str]) -> bool:
        ok = True
        for name in names:
            cb = record_path(ws.work_dir(name), CONFIRMATION)
            line = f"  {name:<20}"
            try:
                present = bool(_read_safe_file(cb.parent, cb))
            except (OSError, UnicodeError):
                present = False
            if present:
                line += "confirmed-bugs OK"
            else:
                line += "confirmed-bugs MISSING"
                ok = False
            print(line)
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        return {
            "log": wd / "bug-classification.log",
            "pid": wd / "bug-classification.pid",
            "prompt": wd / ".bug-classification-prompt.md",
            "mkdirs": [],  # bash does not mkdir; work_dir already exists (has confirmed-bugs.md)
        }

    def build_prompt(self, ws: Workspace, target: str) -> str:
        # NOTE: bash bug_classification generate_prompt does NOT inject .prompt-extra.
        name = self.target_name(target)
        wd = ws.work_dir(name)
        prompt = f"""# Final Bug Reporting Task: {name}

You are completing the Phase 4 final reports for **{name}**.

## Input

- **Full confirmation record (from Phase 4a)**: {record_path(wd, CONFIRMATION)}
- Use this exact input path for every reference to the confirmation record in the guide. The reader-facing report omits unconfirmed entries.

## Output

- **Severity classification**: {wd}/{CLASSIFICATION} (write the full internal table here)
- **Findings summary fragment**: {wd}/.summary-findings.md (you create this file)

## Methodology

Use the installed Specular skill {prompt_skill_ids("bug-classification")}. Read it in full and follow it exactly — it is the single source of methodology. For .bug-severity.md, assign a four-tier Severity only to `REPRODUCED`, `ENV_LIMITED`, and `MASKED`; use `—` for `FALSE POSITIVE`, `NEEDS MORE INFO`, `DROPPED`, `PENDING REPAIR`, `DEFERRED`, and `INCOMPLETE`. Assign a three-tier Likelihood only to `REPRODUCED`; use `—` for every other status. Keep reproduced bugs, finding-tier entries, and no-severity dispositions separate in the mandatory Summary. Complete and validate .bug-severity.md before starting .summary-findings.md. The findings summary must not contain severity classifications, internal reproduction levels, likelihood ratings, URLs, or Markdown links. Do not modify either confirmation file or any Status field. Specular adds your validated ratings to the public confirmed-bugs.md.

Do everything the skill specifies. Do not add, relax, or override any step here.
"""
        byom_path = _byom_path()
        if byom_path is None:
            return prompt + notes_section(wd, first=False)
        prompt += f"""
## BYOM Modification Report

After completing and validating the normal Phase 4b outputs, use the installed Specular skill {prompt_skill_ids("byom")} and complete its final modification-report responsibility.

- **Original user-provided artifacts**: {byom_path}
- **Final target workspace**: {wd}
- **Required report**: {wd}/{BYOM_REPORT_FILENAME}

Compare the supplied artifacts with the final workspace, explain what was reused, modified, or added and why, and state any uncertain correspondence. Do not modify verification artifacts while writing this report.
"""
        prompt += notes_section(wd, first=False)
        return prompt + self._read_prompt_extra(ws, name)

    def prepare_fresh_outputs(self, ws: Workspace, name: str) -> None:
        work = ws.work_dir(name)
        try:
            clear_classification(work)
            if _byom_path() is not None:
                (work / BYOM_REPORT_FILENAME).unlink(missing_ok=True)
        except OSError as exc:
            raise RuntimeError(f"cannot clear stale Phase 4b output: {exc}") from exc

    def capture_output_integrity(
        self, ws: Workspace, names: list[str], *, adapter: Path, dry_run: bool
    ) -> dict[str, dict[str, str]]:
        if dry_run:
            return {}
        snapshot = {}
        for name in names:
            work = ws.work_dir(name)
            record = record_path(work, CONFIRMATION)
            public = work / "confirmed-bugs.md"
            content = _read_safe_file(work, record)
            if record.name == CONFIRMATION and not public.exists() and not public.is_symlink():
                # Confirmation may have been interrupted between the two atomic writes.
                write_unrated_report(work, name, content)
            snapshot[name] = {record.name: content, public.name: _read_safe_file(work, public)}
        return snapshot

    def audit_output_integrity(
        self, ws: Workspace, names: list[str], snapshot: Any, *, adapter: Path, dry_run: bool
    ) -> list[tuple[str, int]]:
        failures: list[tuple[str, int]] = []
        if dry_run:
            return failures
        for name in names:
            work = ws.work_dir(name)
            before = snapshot[name]
            with contextlib.suppress(OSError, UnicodeError):
                if record_path(work, CONFIRMATION).name in before and all(
                    _read_safe_file(work, work / key) == value for key, value in before.items()
                ):
                    continue
            print(f"  {name}: classification changed read-only confirmed-bugs.md")
            failures.append((name, 1))
            try:
                clear_classification(work)
                if CONFIRMATION not in before:
                    (work / CONFIRMATION).unlink(missing_ok=True)
                for key, value in before.items():
                    _atomic_write(work, work / key, value)
            except OSError as exc:
                print(f"  {name}: could not restore confirmation outputs: {exc}")
        return failures

    def invalidate_target_output(self, ws: Workspace, name: str) -> None:
        invalidate_summary(ws.work_dir(name), ws.run_dir if ws.run_dir is not None else ws.cwd)

    def discard_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        self.invalidate_target_output(ws, name)
        work = ws.work_dir(name)
        record = work / CONFIRMATION
        if record.is_file():
            write_unrated_report(work, name, _read_safe_file(work, record))

    def publish_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        publish_findings_summary(
            name,
            ws.work_dir(name),
            ws.run_dir if ws.run_dir is not None else ws.cwd,
        )

    def finalize_outputs(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        if dry_run:
            return []
        failures: list[tuple[str, int]] = []
        for name in names:
            issues: list[str] = []
            work = ws.work_dir(name)
            report = record_path(work, CLASSIFICATION)
            report_text = ""
            try:
                confirmed_text = _read_safe_file(work, record_path(work, CONFIRMATION))
            except (OSError, UnicodeError):
                issues.append("confirmed-bugs.md is unreadable")
                confirmed_text = ""
            try:
                report_info = report.lstat()
            except OSError:
                issues.append(f"{CLASSIFICATION} missing")
            else:
                if not stat.S_ISREG(report_info.st_mode):
                    issues.append(f"{report.name} is not a regular file")
                else:
                    try:
                        report_text = _read_safe_file(work, report)
                    except (OSError, UnicodeError):
                        issues.append(f"{report.name} unreadable")
                    else:
                        issue = (
                            severity_report_issue(report_text, confirmed_text, require_likelihood=True)
                            if report_text.strip()
                            else "empty"
                        )
                        if issue:
                            issues.append(f"{report.name} {issue}")
                            # Keep diagnostics out of the index of final reports.
                            try:
                                report.replace(work / "bug-severity.invalid.md")
                            except OSError as exc:
                                issues.append(f"cannot set aside invalid report: {exc}")

            fragment_text = ""
            fragment_issue: str | None = None
            fragment = ws.work_dir(name) / ".summary-findings.md"
            try:
                fragment_info = fragment.lstat()
            except OSError:
                fragment_issue = "missing"
            else:
                if not stat.S_ISREG(fragment_info.st_mode):
                    fragment_issue = "is not a regular file"
                else:
                    try:
                        fragment_text = fragment.read_text()
                    except (OSError, UnicodeError):
                        fragment_issue = "or confirmed-bugs.md is unreadable"
                    else:
                        if not fragment_text.strip():
                            fragment_issue = "empty"
                        else:
                            fragment_issue = findings_fragment_issue(fragment_text, confirmed_text)
            if fragment_issue is not None:
                print(
                    f"  WARNING: {name}: .summary-findings.md {fragment_issue}; "
                    "summary.md will omit the findings fragment"
                )
            if _byom_path() is not None:
                byom_report = ws.work_dir(name) / BYOM_REPORT_FILENAME
                try:
                    byom_report_info = byom_report.lstat()
                except OSError:
                    issues.append(f"{BYOM_REPORT_FILENAME} missing")
                else:
                    if not stat.S_ISREG(byom_report_info.st_mode):
                        issues.append(f"{BYOM_REPORT_FILENAME} is not a regular file")
                    else:
                        try:
                            byom_report_text = byom_report.read_text()
                        except (OSError, UnicodeError):
                            issues.append(f"{BYOM_REPORT_FILENAME} unreadable")
                        else:
                            if not byom_report_text.strip():
                                issues.append(f"{BYOM_REPORT_FILENAME} empty")
            if not issues:
                try:
                    publish_classified_report(
                        work, name, confirmed_text, report_text, fragment_text if not fragment_issue else None
                    )
                except (OSError, ValueError) as exc:
                    issues.append(f"cannot publish classified bug report: {exc}")
            if issues:
                print(f"  {name}: Phase 4b output invalid ({'; '.join(issues)})")
                failures.append((name, 1))
        return failures

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            report = record_path(wd, CLASSIFICATION)
            summary = wd / ".summary-findings.md"
            try:
                report_info = report.lstat()
            except OSError:
                report_info = None
            try:
                summary_info = summary.lstat()
            except OSError:
                summary_info = None
            summary_state = (
                "yes"
                if summary_info is not None and stat.S_ISREG(summary_info.st_mode) and summary_info.st_size > 0
                else "missing"
            )
            if report_info is not None and stat.S_ISREG(report_info.st_mode) and report_info.st_size > 0:
                text = report.read_text(errors="replace")  # bash grep is byte-safe
                bugs = _grep_num(text, "- Reproduced bugs:")
                print(f"  {name}: confirmed bugs={bugs}  summary={summary_state}")
            elif report_info is not None and stat.S_ISREG(report_info.st_mode):
                print(f"  {name}: classification empty (check log)")
            else:
                print(f"  {name}: (no report — check log)")

    def monitor_line(self, ws: Workspace) -> str | None:
        # bash glob omits the .specular-output/ segment — replicated verbatim in legacy.
        return self._monitor(ws, "bug-classification.log", "  Monitor: tail -f */bug-classification.log")


class SpecValidationPhase(Phase):
    key = "spec_validation"
    next_phase_key = "bug_confirmation"
    handoff_inputs = ("spec/base.tla", "spec/MC.tla", "spec/Trace.tla", "spec/instrumentation-spec.md")
    title = "Specular — Spec Validation Batch Runner"
    usage = r"""
Batch launcher: spawn one agent per target system for spec validation.
Each agent iteratively runs trace validation and invariant checking using existing
skills until both pass. Harness and traces must already exist (Phase 2.5).

Usage:
  specular validate [options] "name" [...]

Example:
  specular validate cometbft
  specular validate braft sofa-jraft dragonboat
  specular validate --artifact=/path/to/repo myproject

Options:
  --dry-run           Print commands without executing
  --check             Run a lightweight prerequisite path check
  --repair            Repair mode: process OPEN repair requests (confirmation back-edge)
  --max-parallel=N    Max concurrent agents (default: 1)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --artifact=PATH     Explicit path to the artifact repo (overrides auto-detection)

Prerequisites:
  - Spec files at <name>/.specular-output/spec/ (from Phase 2)
  - Source repo at <name>/artifact/<repo>/ or specified via --artifact

"""
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites. Run spec generation first."
    check_ok_msg = "Required path checks passed; review any warnings above."

    def parse_flag(self, arg: str, extra: dict[str, str | bool]) -> bool:
        if arg == "--repair":
            extra["repair"] = True
            return True
        return False

    def finalize_outputs(
        self, ws: Workspace, names: list[str], *, adapter: Path, dry_run: bool
    ) -> list[tuple[str, int]]:
        from specular.confirmlib import _expected_mc_ids

        failures = []
        if not dry_run:
            for name in names:
                wd = ws.work_dir(name)
                spec_dir = wd / "spec"
                _, errors = _expected_mc_ids(spec_dir, require_complete=True)
                if errors:
                    print(f"  {name}: {errors[0]}")
                    failures.append((name, 1))
                    continue
                if model_backend.is_stateright(work=wd):
                    missing = [
                        rel
                        for rel in model_backend.STATERIGHT_SPEC_FILES
                        if not (wd / rel).is_file() or not (wd / rel).read_bytes().strip()
                    ]
                    if missing:
                        print(f"  {name}: missing required Stateright spec files: {', '.join(missing)}")
                        failures.append((name, 1))
                        continue
                    try:
                        cargo = model_backend.cargo_tools()
                        problem = model_backend.cargo_check_problem(spec_dir, cargo)
                    except model_backend.CargoUnavailable as exc:
                        print(f"  {name}: {exc}")
                        failures.append((name, 1))
                        continue
                    if problem is not None:
                        print(f"  {name}: {problem.splitlines()[0]}")
                        failures.append((name, 1))
        return failures

    def resolved_handoff_inputs(self) -> tuple[str, ...]:
        return model_backend.validation_handoff_inputs()

    def check(self, ws: Workspace, names: list[str]) -> bool:
        ok = True
        for name in names:
            wd = ws.work_dir(name)
            spec_dir = wd / "spec"
            repo_dir = ws.find_repo_dir(name)
            line = f"  {name:<20}"
            if model_backend.is_stateright(work=wd):
                base = spec_dir / "src/base.rs"
                specs_ok = all(
                    (spec_dir / rel).is_file()
                    for rel in ("Cargo.toml", "src/base.rs", "src/mc.rs", "src/trace.rs", "src/main.rs")
                )
            else:
                base = spec_dir / "base.tla"
                specs_ok = base.is_file() and (spec_dir / "MC.tla").is_file() and (spec_dir / "Trace.tla").is_file()
            if specs_ok:
                line += f"specs OK ({_wc_l(base)}L)"
            else:
                line += "specs MISSING"
                ok = False
            if (spec_dir / "instrumentation-spec.md").is_file():
                line += "  instr OK"
            else:
                line += "  instr MISSING"
                ok = False
            line += "  repo OK" if repo_dir else "  repo MISSING"
            if not repo_dir:
                ok = False
            traces_dir = ws.work_dir(name) / "traces"
            n = len(list(traces_dir.rglob("*.ndjson"))) if traces_dir.is_dir() else 0
            line += f"  traces OK ({n})" if n > 0 else "  traces WARN (0 ndjson files)"
            print(line)
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        tag = "spec-repair" if ws.opts.get("repair") else "spec-validation"
        return {
            "log": wd / f"{tag}.log",
            "pid": wd / "spec-validation.pid",  # bash always writes spec-validation.pid
            "prompt": wd / f".{tag}-prompt.md",
            "mkdirs": [wd / "traces"],
        }

    def build_prompt(self, ws: Workspace, target: str) -> str:
        name = self.target_name(target)
        wd = ws.work_dir(name)
        spec_dir = wd / "spec"
        repo_dir = ws.find_repo_dir(name)
        stateright = model_backend.is_stateright(work=wd)
        if ws.opts.get("repair"):
            if stateright:
                spec_desc = f"{spec_dir}   (Cargo.toml, src/base.rs, src/mc.rs, src/trace.rs, src/main.rs)"
                val_method = (
                    f"- {prompt_skill_ids('stateright-validation-workflow')} — repair and re-validate without "
                    "overfitting (trace validation via `validate.sh`, safety/liveness checks via `run_model_check.sh` / `start_tlc`, and `cargo check`)."
                )
            else:
                spec_desc = f"{spec_dir}   (base.tla, MC.tla, Trace.tla, *.cfg, MC_hunt_*.cfg)"
                val_method = (
                    f"- {prompt_skill_ids('validation-workflow')} — repair and re-validate without overfitting, "
                    f"including the {prompt_skill_ids('tla-trace-workflow')} and {prompt_skill_ids('tla-checking-workflow')} skills it delegates to."
                )
            prompt = f"""# Spec Repair Task (confirmation back-edge): {name}

You are running spec validation in **REPAIR MODE**. The bug-confirmation phase handed
back counterexamples it judged to be spec / fault-model / invariant **artifacts** (not
real bugs), each recorded as a repair request. Use each request's cited evidence and
cross-check the relevant implementation, tests, documentation, and declared failure model
to revise the spec, fault model, or invariant so it faithfully expresses what the system
permits and guarantees; do not optimize merely for making the artifact disappear.
Run the complete conformance pass (full trace validation and model checking), update
the existing evidence and repair-request History, write the current violations to
`findings.json`, and mark each request CONSUMED. Do not run confirmation here.

## Inputs
- **Repair requests**: {spec_dir}/repair-requests/   (process ONLY status OPEN)
- **Spec directory**: {spec_desc}
- **Source code**: {repo_dir}
- **Modeling brief**: {wd}/modeling-brief.md
- **Traces**: {wd}/traces/

## Methodology — use these installed skills and follow them exactly
- {prompt_skill_ids("bug-confirmation")} — apply its repair-request format, request state machine, and per-request repair procedure (how to repair each target, the full-trace soundness gate, and the OPEN → IN_REPAIR → CONSUMED transitions you own).
{val_method}

Process ONLY OPEN requests. Do everything those skills specify; do not add, relax, or override any step here.
"""
        elif stateright:
            prompt = f"""# Spec Validation Task (Stateright): {name}

You are validating the Rust/Stateright specification for **{name}** through iterative trace validation and model checking.

## Inputs

- **Spec directory**: {spec_dir}
  - Cargo.toml — Crate manifest depending on `specular_stateright`
  - src/base.rs — Base specification (state, actions, invariants, fairness)
  - src/mc.rs — Model checking wrapper and named configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`)
  - src/trace.rs — Trace validation adapter (Category A or B)
  - src/main.rs — `SpecApp` CLI entrypoint
  - instrumentation-spec.md — Action-to-code mapping for harness generation
- **Source code**: {repo_dir}
- **Modeling brief**: {wd}/modeling-brief.md

## Workflow

Use the installed Specular skill {prompt_skill_ids("stateright-validation-workflow")}. Read it in full and follow it exactly — it is the single source of methodology (its iterative trace-validation ↔ model-checking loop, Case A/B/C classification, convergence, BFS/Sym-DFS + simulation + exact liveness bug hunting, and required artifacts such as changelog.md / bug-report.md / findings.json).

Do everything the skill specifies. Do not add, relax, or override any step here. Harness and traces already exist from Phase 2.5 under `{wd}/traces/` and `{wd}/harness/`; the skill's Phase 0 covers verifying and (if needed) regenerating them.
"""
        else:
            prompt = f"""# Spec Validation Task: {name}

You are validating the TLA+ specification for **{name}** through iterative trace validation and invariant checking.

## Inputs

- **Spec directory**: {spec_dir}
  - base.tla, base.cfg — Base specification
  - MC.tla, MC.cfg — Model checking specification
  - Trace.tla, Trace.cfg — Trace validation specification
  - instrumentation-spec.md — Action-to-code mapping for harness generation
- **Source code**: {repo_dir}
- **Modeling brief**: {wd}/modeling-brief.md

## Workflow

Use the installed Specular skill {prompt_skill_ids("validation-workflow")}. Read it in full and follow it exactly — it is the single source of methodology (its iterative trace-validation ↔ model-checking loop, the Case A/B/C classification, convergence, bug hunting, and required artifacts such as changelog.md / bug-report.md), including the {prompt_skill_ids("tla-trace-workflow")} and {prompt_skill_ids("tla-checking-workflow")} skills it delegates to.

Do everything the skill specifies. Do not add, relax, or override any step here. Harness and traces already exist from Phase 2.5 under `{wd}/traces/` and `{wd}/harness/`; the skill's Phase 0 covers verifying and (if needed) regenerating them.
"""
        prompt += """
In `spec/findings.json`, set the top-level boolean `workflow_complete` to true only after completing the required checks on the current model. If work remains, set it to false, preserve the findings so far and list unfinished checks in `spec/bug-report.md`. Keep working through recoverable interruptions and end the phase with `workflow_complete=false` only when genuinely blocked from making further progress.
"""
        prompt += notes_section(wd, first=False)
        return self._with_extra(ws, name, prompt)

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            changelog = ws.work_dir(name) / "spec" / "changelog.md"
            if changelog.is_file() and changelog.stat().st_size > 0:
                print(f"  {name}: changelog written ({_wc_l(changelog)} lines)")
            elif changelog.is_file():
                print(f"  {name}: changelog empty (check log)")
            else:
                print(f"  {name}: no changelog (check log)")

    def monitor_line(self, ws: Workspace) -> str | None:
        # bash uses an absolute ${PWD} path and always spec-validation.log (even
        # in --repair mode, whose log is spec-repair.log) — replicated verbatim in legacy.
        return self._monitor(
            ws, "spec-validation.log", f"  Monitor: tail -f {ws.cwd}/*/.specular-output/spec-validation.log"
        )


class BugConfirmationPhase(Phase):
    key = "bug_confirmation"
    next_phase_key = "bug_classification"
    handoff_inputs = ("spec/bug-report.md", "modeling-brief.md")
    title = "Specular — Bug Confirmation Batch Runner"
    usage = r"""
Bug confirmation for each target system. By DEFAULT this runs parallel
per-finding confirmation (step 0 consolidate + dedup, then one Reproducer agent
per finding, in parallel — see confirmlib.py). `--legacy-confirm` reverts to the
single agent that consolidates and reproduces every finding in one context.

Usage:
  specular confirm [options] "name" [...]

Example:
  specular confirm hashicorp-raft nuraft

Options:
  --dry-run           Print commands without executing
  --check             Only verify prerequisites exist
  --legacy-confirm    Single-agent confirmation (one agent, all findings) instead of parallel
  --repair-round=N    Internal: confirm only Phase-3 violations from repair round N
  --repair-token=ID   Internal: durable identity of the committed Phase-3 repair result
  --reconfirm-all     Internal, with --repair-round: also confirm again the violations whose verdict the repair did not change
  --scenarios-only    Confirm only the Phase 1 Scenarios; no model outputs are needed or read
  --after-scenarios   Confirm model checking against sealed Scenario results (<name>/confirm-first/)
  --debate            Add an adversarial Challenger after each confirmation (parallel mode; default off)
  --rounds=N          Max debate rounds with --debate (default: 5; range: 1-5)
  --max-parallel=N    Hard limit for concurrent findings in parallel mode, or concurrent target agents in
                      --legacy-confirm (defaults: 4 in parallel mode, 1 otherwise)
  --max-turns=N       Max agent turns (default: 0 = unlimited)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --artifact=PATH     Explicit path to the artifact repo (overrides auto-detection)

Prerequisites:
  - Bug report at <name>/spec/bug-report.md (from Phase 3; not with --scenarios-only)
  - Modeling brief at <name>/modeling-brief.md (from Phase 1)
  - Source repo at <name>/artifact/<repo>/ (or supplied via --artifact)

"""
    check_header = "Checking prerequisites..."
    check_fail_msg = "ERROR: Missing prerequisites. Run full pipeline first."

    def parse_flag(self, arg: str, extra: dict[str, str | bool]) -> bool:
        if arg == "--legacy-confirm":
            extra["legacy"] = True
            return True
        if arg == "--debate":
            extra["debate"] = True
            return True
        if arg.startswith("--repair-round="):
            extra["repair_round"] = arg[len("--repair-round=") :]
            return True
        if arg.startswith("--repair-token="):
            extra["repair_token"] = arg[len("--repair-token=") :]
            return True
        if arg == "--reconfirm-all":
            extra["reconfirm_all"] = True
            return True
        if arg.startswith("--rounds="):
            extra["rounds"] = arg[len("--rounds=") :]
            return True
        if arg in ("--scenarios-only", "--after-scenarios"):
            extra[arg[2:].replace("-", "_")] = True
            return True
        return False

    def default_max_parallel(self, extra: dict[str, str | bool]) -> int:
        return 1 if extra.get("legacy") else 4

    def validate_options(self, extra: dict[str, str | bool]) -> str | None:
        if extra.get("legacy") and extra.get("debate"):
            return "Invalid options: --legacy-confirm and --debate cannot be used together"
        if extra.get("legacy") and "repair_round" in extra:
            return "Invalid options: --legacy-confirm and --repair-round cannot be used together"
        if extra.get("scenarios_only") and extra.get("after_scenarios"):
            return "Invalid options: --scenarios-only and --after-scenarios cannot be used together"
        if extra.get("legacy") and (extra.get("scenarios_only") or extra.get("after_scenarios")):
            return "Invalid options: --legacy-confirm cannot be used with --scenarios-only or --after-scenarios"
        if extra.get("scenarios_only") and "repair_round" in extra:
            return "Invalid options: --scenarios-only and --repair-round cannot be used together"
        if "repair_token" in extra and "repair_round" not in extra:
            return "Invalid options: --repair-token requires --repair-round"
        if "repair_round" in extra and "repair_token" not in extra:
            return "Invalid options: --repair-round requires --repair-token"
        if extra.get("reconfirm_all") and "repair_round" not in extra:
            return "Invalid options: --reconfirm-all requires --repair-round"
        if "repair_round" in extra:
            raw_repair_round = str(extra["repair_round"])
            try:
                repair_round = int(raw_repair_round)
            except ValueError:
                return f"Invalid --repair-round: '{raw_repair_round}' (expected an integer >= 1)"
            if repair_round < 1:
                return f"Invalid --repair-round: '{raw_repair_round}' (expected an integer >= 1)"
        if "repair_token" in extra:
            repair_token = str(extra["repair_token"])
            if re.fullmatch(r"[0-9a-f]{32}", repair_token) is None:
                return "Invalid --repair-token (expected 32 lowercase hexadecimal characters)"
        raw_rounds = str(extra.get("rounds", "5"))
        try:
            rounds = int(raw_rounds)
        except ValueError:
            return f"Invalid --rounds: '{raw_rounds}' (expected an integer from 1 to {MAX_DEBATE_ROUNDS})"
        if not 1 <= rounds <= MAX_DEBATE_ROUNDS:
            return f"Invalid --rounds: '{raw_rounds}' (expected an integer from 1 to {MAX_DEBATE_ROUNDS})"
        return None

    def run_alternate(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        claude_alias: str,
        max_parallel: int,
        max_turns: str,
        dry_run: bool,
    ) -> int | None:
        """Parallel per-finding confirmation — the DEFAULT first-pass mode.
        `--legacy-confirm` falls back to the single-agent path. None defers to the
        single-agent loop in Phase.run."""
        if ws.opts.get("legacy"):
            if dry_run:
                return None
            # Legacy confirmation bypasses the normal dispatcher's input checks.
            from specular.confirmlib import _expected_mc_ids

            for name in names:
                _, errors = _expected_mc_ids(ws.work_dir(name) / "spec")
                if errors:
                    print(f"  {name}: {errors[0]}")
                    return 1
            preflight_failures = self._legacy_rr_identity_failures(
                ws,
                names,
                adapter=adapter,
                verify_against_report=True,
                require_active_report_link=False,
                stage="preflight",
            )
            if preflight_failures:
                print()
                print("Repair identity preflight failures:")
                for name, rc in preflight_failures:
                    print(f"  FAILED  {name}: invalid existing repair identity (exit {rc})")
                return self._failure_code(preflight_failures)
            return None
        # Local import: confirmlib imports phaselib, so a top-level import here
        # would be circular.
        from specular.confirmlib import ConfirmConfig, run_parallel_confirmation

        debate = bool(ws.opts.get("debate"))
        rounds = int(str(ws.opts.get("rounds", "5")))
        repair_round = int(str(ws.opts["repair_round"])) if "repair_round" in ws.opts else None
        repair_token = str(ws.opts["repair_token"]) if "repair_token" in ws.opts else None
        failures: list[tuple[str, int]] = []
        successful_names: list[str] = []
        retry_limit = self._rate_limit_retries()
        for name in names:
            _resource_start_target(name, ws.work_dir(name))
            if not dry_run:
                print(f"  Monitor: tail -f {ws.work_dir(name)}/bug-confirmation.log")
            cfg = ConfirmConfig(
                name=name,
                ws=ws,
                adapter=adapter,
                repo_dir=ws.find_repo_dir(name),
                max_parallel=max_parallel,
                max_turns=max_turns,
                debate=debate,
                rounds=rounds,
                claude_alias=claude_alias,
                model=self._model,
                effort=self._effort,
                codex_profile=self._codex_profile,
                agy_project=self._agy_project,
                policy_retries=self._policy_retries,
                transient_resumes=self._transient_resumes,
                silence_timeout=self._silence_timeout,
                repair_round=repair_round,
                repair_token=repair_token,
                reconfirm_all=bool(ws.opts.get("reconfirm_all")),
                scenarios_only=bool(ws.opts.get("scenarios_only")),
                after_scenarios=bool(ws.opts.get("after_scenarios")),
                dry_run=dry_run,
                prompt_extra=self._read_prompt_extra(ws, name),
                resume_prompt_extra=self._manual_prompt_extra(ws, name),
            )
            attempt = 1
            try:
                while True:
                    # This also tells confirmation that a 75 is replayed, so a
                    # batch whose rate-limited findings sit beside a permanent
                    # failure returns 75 while a retry remains and 1 after it.
                    will_retry_rate_limit = (
                        not failures and self._reactive_rate_limit_enabled() and attempt <= retry_limit
                    )
                    code = run_parallel_confirmation(
                        cfg,
                        retain_rate_limited_state=will_retry_rate_limit,
                    )
                    if code == quota.RATE_LIMIT_RC and will_retry_rate_limit:
                        _resource_pause_target(name)
                        print(f"[{_ts()}] Rate limited: waiting before retrying {name}")
                        self._wait_for_rate_limit()
                        _resource_start_target(name, ws.work_dir(name))
                        attempt += 1
                        continue
                    break
            finally:
                try:
                    # A quota wait can abort (or the process can be interrupted)
                    # after the confirmation driver deliberately retained its exact
                    # session/worktree. Never leak that runtime lease when no next
                    # replay will execute in this process.
                    cfg.clear_retry_runtime()
                finally:
                    if not dry_run:
                        _refresh_target_indexes(ws, [name])
            if code != 0:
                _resource_finish_target(name)
                failures.append((name, code))
                if code == quota.RATE_LIMIT_RC:
                    break
            else:
                _resource_finish_target(name)
                successful_names.append(name)
        handoff_failures = self.check_handoff(ws, successful_names, dry_run=dry_run)
        self.summarize(ws, names)
        if not dry_run:
            self._acceptance(ws, names)
        if handoff_failures:
            print()
            print("Handoff validation failures:")
            for name, rc in handoff_failures:
                print(f"  FAILED  {name}: next-phase prerequisites not met (exit {rc})")
        return self._failure_code(failures + handoff_failures)

    def publish_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        if not ws.opts.get("legacy"):
            return
        # The legacy writer replaces the public page with its raw confirmation.
        # Compare against the page as it was before the worker started.
        work = ws.work_dir(name)
        raw = _read_safe_file(work, work / "confirmed-bugs.md")
        previous = snapshot[name]["reports"].get("confirmed-bugs.md")
        publish_confirmation(work, name, without_severity_fields(raw), previous_public=previous)

    def discard_target_output(self, ws: Workspace, name: str, snapshot: Any) -> None:
        # Legacy confirmation writes directly to the public fallback path.
        # A failed replacement must never become the input to classification or CI.
        if not ws.opts.get("legacy"):
            return
        work = ws.work_dir(name)
        for filename, previous in snapshot[name]["reports"].items():
            path = work / filename
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write(work, path, previous)

    def finalize_outputs(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        """Make legacy agent-authored RRs safe before returning success."""
        if dry_run or not ws.opts.get("legacy"):
            return []
        return self._legacy_rr_identity_failures(
            ws,
            names,
            adapter=adapter,
            verify_against_report=True,
            require_active_report_link=True,
            stage="validation",
        )

    def capture_output_integrity(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        dry_run: bool,
    ) -> Any:
        if dry_run or not ws.opts.get("legacy"):
            return {}
        from specular.confirmlib import ConfirmConfig, snapshot_terminal_rr_audit

        snapshots: dict[str, Any] = {}
        for name in names:
            cfg = ConfirmConfig(name=name, ws=ws, adapter=adapter)
            work = ws.work_dir(name)
            reports: dict[str, str | None] = {}
            for filename in (
                CONFIRMATION,
                "confirmed-bugs.md",
                CLASSIFICATION,
                "bug-severity.md",
                ".summary-findings.md",
                "summary.md",
            ):
                path = work / filename
                if not path.exists() and not path.is_symlink():
                    reports[filename] = None
                else:
                    with contextlib.suppress(OSError, UnicodeError):
                        reports[filename] = _read_safe_file(work, path)
            snapshots[name] = {"repairs": snapshot_terminal_rr_audit(cfg), "reports": reports}
        return snapshots

    def audit_output_integrity(
        self,
        ws: Workspace,
        names: list[str],
        snapshot: Any,
        *,
        adapter: Path,
        dry_run: bool,
    ) -> list[tuple[str, int]]:
        if dry_run or not ws.opts.get("legacy") or not isinstance(snapshot, dict):
            return []
        from specular.confirmlib import ConfirmConfig, restore_terminal_rr_audit

        failures: list[tuple[str, int]] = []
        for name in names:
            cfg = ConfirmConfig(name=name, ws=ws, adapter=adapter)
            try:
                violations = restore_terminal_rr_audit(cfg, snapshot[name]["repairs"])
            except (OSError, UnicodeError, ValueError) as exc:
                print(f"  {name}: terminal repair audit restore FAILED ({exc})")
                failures.append((name, 1))
                continue
            if violations:
                for violation in violations:
                    print(f"  {name}: {violation}")
                failures.append((name, 1))
        return failures

    def _legacy_rr_identity_failures(
        self,
        ws: Workspace,
        names: list[str],
        *,
        adapter: Path,
        verify_against_report: bool,
        require_active_report_link: bool,
        stage: str,
    ) -> list[tuple[str, int]]:
        from specular.confirmlib import (
            ConfirmationFailed,
            ConfirmConfig,
            ensure_rr_stable_identities,
            validate_report_repair_references,
        )

        failures: list[tuple[str, int]] = []
        for name in names:
            cfg = ConfirmConfig(
                name=name,
                ws=ws,
                adapter=adapter,
                repo_dir=ws.find_repo_dir(name),
                model=self._model,
                effort=self._effort,
                codex_profile=self._codex_profile,
                prompt_extra=self._read_prompt_extra(ws, name),
                legacy_output=ws.work_dir(name) / "confirmed-bugs.md" if require_active_report_link else None,
            )
            try:
                ensure_rr_stable_identities(
                    cfg,
                    verify_against_report=verify_against_report,
                    require_active_report_link=require_active_report_link,
                )
                if require_active_report_link:
                    validate_report_repair_references(cfg)
            except (ConfirmationFailed, OSError, UnicodeError, ValueError) as exc:
                print(f"  {name}: legacy repair identity {stage} FAILED ({exc})")
                failures.append((name, 1))
        return failures

    def check(self, ws: Workspace, names: list[str]) -> bool:
        from specular import confirm_first

        ok = True
        repair_mode = "repair_round" in ws.opts
        scenarios_only = bool(ws.opts.get("scenarios_only"))
        for name in names:
            wd = ws.work_dir(name)
            repo_dir = ws.find_repo_dir(name)
            repair_has_findings = True
            line = f"  {name:<20}"
            if ws.opts.get("after_scenarios"):
                try:
                    confirm_first.load(wd)
                    line += "Scenario results OK  "
                except confirm_first.SealError as exc:
                    line += f"Scenario results INVALID ({exc})  "
                    ok = False
            if scenarios_only:
                line += "Scenarios only"
            elif repair_mode and (wd / "spec" / "findings.json").is_file():
                line += "findings OK"
                try:
                    findings_doc = json.loads((wd / "spec" / "findings.json").read_text())
                    repair_has_findings = bool(findings_doc.get("findings"))
                except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
                    # The dispatcher reports the precise schema error.
                    repair_has_findings = True
            elif repair_mode:
                line += "findings MISSING"
                ok = False
            elif (wd / "spec" / "bug-report.md").is_file():
                line += "bug-report OK"
            else:
                line += "bug-report MISSING"
                ok = False
            if repair_mode:
                line += "  repair-scoped"
            elif (wd / "modeling-brief.md").is_file():
                line += "  brief OK"
            else:
                line += "  brief MISSING"
                ok = False
            repo_required = not repair_mode or repair_has_findings
            line += "  repo OK" if repo_dir else ("  repo NOT NEEDED" if not repo_required else "  repo MISSING")
            if repo_required and not repo_dir:
                ok = False
            print(line)
        return ok

    def agent_files(self, ws: Workspace, name: str) -> AgentFiles:
        wd = ws.work_dir(name)
        tag = "bug-confirmation"
        return {
            "log": wd / f"{tag}.log",
            "pid": wd / "bug-confirmation.pid",  # bash always writes bug-confirmation.pid
            "prompt": wd / f".{tag}-prompt.md",
            "mkdirs": [],
        }

    def build_prompt(self, ws: Workspace, target: str) -> str:
        name = self.target_name(target)
        wd = ws.work_dir(name)
        spec_dir = wd / "spec"
        repo_dir = ws.find_repo_dir(name)
        # Multi-finding orchestration lives in a prompt file (like the parallel
        # mode's reproduce.md), rendered here — the loop + aggregation around the
        # single-bug skill (guide.md), which it applies to each candidate. After a
        # Phase-3 repair the pipeline re-runs THIS same confirmation on the fresh
        # bug-report (no separate re-check mode).
        prompt = render(
            "confirmation/orchestrate",
            name=name,
            bug_report=str(spec_dir / "bug-report.md"),
            brief=modeling_brief.listing(wd),
            repo=repo_dir,
            spec_dir=str(spec_dir),
            repro_dir=str(wd / "repro"),
            report=str(wd / "confirmed-bugs.md"),
            bug_confirmation_skill=prompt_skill_ids("bug-confirmation"),
        )
        prompt += notes_section(wd, first=False)
        return self._with_extra(ws, name, prompt)

    def summarize(self, ws: Workspace, names: list[str]) -> None:
        print()
        print("========================================")
        print(" Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            report = wd / "confirmed-bugs.md"
            repro_dir = wd / "repro"
            repro_count = len([p for p in repro_dir.rglob("test_bug*") if p.is_file()]) if repro_dir.is_dir() else 0
            if report.is_file() and report.stat().st_size > 0:
                n = _wc_l(report)
                print(f"  {name}: confirmed-bugs.md written ({n} lines, repro/ tests: {repro_count})")
            elif report.is_file():
                print(f"  {name}: confirmed-bugs.md empty (check log; repro/ tests: {repro_count})")
            else:
                print(f"  {name}: (no report — check log; repro/ tests: {repro_count})")

    def monitor_line(self, ws: Workspace) -> str | None:
        # bash glob omits the .specular-output/ segment and always bug-confirmation.log —
        # replicated verbatim in legacy.
        return self._monitor(ws, "bug-confirmation.log", "  Monitor: tail -f */bug-confirmation.log")


class ReviewPhase(Phase):
    """Inter-phase review agent (used by launch_pipeline.sh between phases; off by
    default). The outlier: args are `<phase> <name...>`, no --dry-run/--check, an
    inline --prompt, and hardcoded --max-turns=30 — so it overrides run() wholesale
    instead of using the shared driver. The review's contract is the agent-facing
    prompt it assembles."""

    key = "review"
    _review_retry: _ReviewRetry | None = None
    usage = r"""
Run a review agent on phase outputs.
Used by specular run between phases. Can also be used standalone.

Usage:
  specular review <phase> <name> [name ...]

Options (after <phase>):
  --agent=NAME        Agent adapter to use (default: claude-code)
  --claude-alias=NAME Claude CLI profile (default: claude)
  --model=NAME        Model forwarded to the selected adapter
  --effort=LEVEL      Reasoning effort forwarded to the selected adapter
  --codex-profile=NAME  Codex config profile ($CODEX_HOME/NAME.config.toml; codex only)
  --agy-project=NAME  Antigravity CLI project name or ID (default: AGY_PROJECT; agy only)
  --policy-retries=N  Policy-block recovery retries (default: 40; 0 disables)
  --transient-resumes=N  Transient provider/transport session resumes (default: 20; 0 disables)
  --silence-timeout=MIN  Stop and resume an agent that prints nothing for MIN minutes (default: 70; 0 disables)

Phases:
  analysis    — Review code analysis output (modeling-brief.md, analysis-report.md)
  specgen     — Review spec generation output (base.tla, MC.tla, Trace.tla)
  validation  — Review validation results (validation-report.md)

Output:
  analysis:    .specular-output/review-analysis.md
  specgen:     .specular-output/spec/review-specgen.md
  validation:  .specular-output/spec/review-validation.md

"""

    def run(self, argv: list[str]) -> int:
        phase = argv[0] if argv else ""
        if phase in ("--help", "-h"):
            sys.stdout.write(self.usage)
            return 0
        agent = "claude-code"
        claude_alias = os.environ.get("CLAUDE_ALIAS") or "claude"
        model: str | None = None
        effort: str | None = None
        codex_profile: str | None = None
        agy_project: str | None = None
        policy_retries = DEFAULT_POLICY_RETRIES
        transient_resumes = DEFAULT_TRANSIENT_RESUMES
        silence_timeout = DEFAULT_SILENCE_TIMEOUT
        targets: list[str] = []
        for arg in argv[1:]:
            if arg.startswith("--agent="):
                agent = arg[len("--agent=") :]
            elif arg.startswith("--claude-alias="):
                claude_alias = arg[len("--claude-alias=") :]
            elif arg.startswith("--model="):
                model = arg[len("--model=") :]
            elif arg.startswith("--effort="):
                effort = arg[len("--effort=") :]
            elif arg.startswith("--codex-profile="):
                codex_profile = arg[len("--codex-profile=") :]
            elif arg.startswith("--agy-project="):
                agy_project = arg[len("--agy-project=") :]
            elif arg.startswith("--policy-retries="):
                raw = arg[len("--policy-retries=") :]
                try:
                    policy_retries = _parse_policy_retries(raw)
                except ValueError:
                    print(f"Invalid --policy-retries: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg.startswith("--transient-resumes="):
                raw = arg[len("--transient-resumes=") :]
                try:
                    transient_resumes = _parse_transient_resumes(raw)
                except ValueError:
                    print(f"Invalid --transient-resumes: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg.startswith("--silence-timeout="):
                raw = arg[len("--silence-timeout=") :]
                try:
                    silence_timeout = _parse_silence_timeout(raw)
                except ValueError:
                    print(f"Invalid --silence-timeout: '{raw}' (expected a non-negative integer)")
                    return 1
            elif arg in ("--help", "-h"):
                sys.stdout.write(self.usage)
                return 0
            else:
                targets.append(arg)

        profile_error = _codex_profile_option_error(agent, codex_profile)
        if profile_error is not None:
            print(profile_error)
            return 1
        self._model = model if model is not None else (os.environ.get("SPECULAR_MODEL") or None)
        self._effort = effort if effort is not None else (os.environ.get("SPECULAR_EFFORT") or None)
        self._codex_profile = codex_profile
        self._agy_project = agy_project
        self._policy_retries = policy_retries
        self._transient_resumes = transient_resumes
        self._silence_timeout = silence_timeout
        self._policy_ladders: dict[str, Ladder] = {}

        if not phase or not targets:
            print("Usage: specular review <analysis|specgen|validation> name [name ...]")
            return 1
        if self._runtime_stack is not None:
            runtime.preflight(self._runtime_stack, {"review"}, {agent})

        adapter = LAUNCH_DIR / "adapters" / f"{agent}.sh"
        if not adapter.is_file():
            print(f"ERROR: Unknown agent '{agent}' — adapter not found at {adapter}")
            return 1
        warn_unsandboxed_agents([agent])
        self._agent = agent

        ws = Workspace(targets)
        names = [_trim(t) for t in targets]
        for name in names:
            if not is_safe_target_name(name):
                print(f"ERROR: unsafe target name: {name!r}")
                return 1
        try:
            _activate_private_sources(ws, names)
        except SnapshotError as exc:
            print(f"ERROR: cannot restore private source: {exc}")
            return 1
        duplicate = duplicate_target_name(names)
        if duplicate is not None:
            print(f"ERROR: duplicate target name: {duplicate!r}")
            return 1

        completed_prefix = ("review", phase)
        try:
            if resumelib.manual_mode():
                completed_calls = resumelib.completed_logicals(completed_prefix)
                for logical in completed_calls:
                    resumelib.reconcile_completed(logical)
            else:
                resumelib.clear_completed(completed_prefix)
                completed_calls = set()
        except resumelib.ResumeError as exc:
            print(f"ERROR: {exc}")
            return 1
        accepted_names = {
            logical[2] for logical in completed_calls if len(logical) == 3 and logical[:2] == completed_prefix
        }

        resume_phase = f"review:{phase}"
        try:
            resumelib.ensure_phase(resume_phase)
            recovering = resumelib.previous_entries(phase=resume_phase)
        except resumelib.ResumeError as exc:
            print(f"ERROR: {exc}")
            return 1
        if recovering:
            order = {str(entry.get("target")): index for index, entry in enumerate(recovering)}
            names = sorted(names, key=lambda name: order.get(name, len(order)))
        recovery_cursors = {str(entry["target"]): entry for entry in recovering}

        _refresh_target_indexes(ws, names)

        print("========================================")
        print(f" Specular — Review Agent ({phase})")
        print("========================================")
        print(f"Policy retries: {policy_retries}")
        print(f"Transient resumes: {transient_resumes}")
        print(f"Silence timeout: {silence_timeout} min")
        print()

        with _cleanup_on_signal():
            for name in names:
                if name in accepted_names:
                    continue
                cursor = recovery_cursors.get(name)
                request = (
                    _LaunchRequest(
                        name,
                        rate_limit_attempt=cursor.get("rate_limit_attempt", 1),
                        policy_attempt=cursor.get("policy_attempt", 0),
                        transient_attempt=cursor.get("transient_attempt", 0),
                        invocation_attempt=max(1, cursor.get("invocation_attempt", 0)),
                        retry_reason=cursor.get("retry_reason", "fresh"),
                    )
                    if cursor is not None
                    else _LaunchRequest(name)
                )
                while True:
                    _resource_start_target(name, ws.work_dir(name))
                    try:
                        rc = self._launch_review(
                            ws,
                            name,
                            phase,
                            adapter,
                            claude_alias,
                            rate_limit_attempt=request.rate_limit_attempt,
                            policy_attempt=request.policy_attempt,
                            transient_attempt=request.transient_attempt,
                            invocation_attempt=request.invocation_attempt,
                            retry_reason=request.retry_reason,
                            policy_step=request.policy_step,
                        )
                    finally:
                        _refresh_target_indexes(ws, [name])
                    if (
                        rc == quota.RATE_LIMIT_RC
                        and self._reactive_rate_limit_enabled()
                        and request.rate_limit_attempt <= self._rate_limit_retries()
                    ):
                        _resource_pause_target(name)
                        print(f"[{_ts()}] Rate limited: waiting before retrying {name}")
                        self._wait_for_rate_limit()
                        request = _LaunchRequest(
                            name,
                            rate_limit_attempt=request.rate_limit_attempt + 1,
                            policy_attempt=request.policy_attempt,
                            transient_attempt=request.transient_attempt,
                            invocation_attempt=request.invocation_attempt + 1,
                            retry_reason="rate_limit",
                        )
                        continue
                    plan = self._review_retry
                    if rc == POLICY_BLOCKED_RC and plan is not None and plan.retry:
                        _resource_pause_target(name)
                        cause = (
                            "session compaction failed"
                            if plan.compaction_failed
                            else "provider policy interrupted the review"
                        )
                        print(
                            f"[{_ts()}] {name}: {cause}; retrying with a revised request "
                            f"({plan.policy_attempt}/{self._policy_retries})"
                            f"{_policy_retry_note(plan.step, self._policy_ladder(name))}"
                        )
                        request = _LaunchRequest(
                            name,
                            rate_limit_attempt=request.rate_limit_attempt,
                            policy_attempt=plan.policy_attempt,
                            transient_attempt=request.transient_attempt,
                            invocation_attempt=request.invocation_attempt + 1,
                            retry_reason="policy",
                            policy_step=plan.step,
                        )
                        continue
                    if rc == POLICY_BLOCKED_RC:
                        stop_note = _policy_stop_note(self._policy_ladder(name))
                        if stop_note:
                            print(f"[{_ts()}] {name}: provider policy interrupted the review{stop_note}")
                    transient_limit = _transient_resume_limit(rc, self._transient_resumes)
                    if transient_limit is not None and request.transient_attempt < transient_limit:
                        _resource_pause_target(name)
                        next_transient_attempt = request.transient_attempt + 1
                        delay = _transient_resume_delay(next_transient_attempt)
                        print(
                            f"[{_ts()}] {name}: {_transient_failure_label(rc)}; resuming review "
                            f"({next_transient_attempt}/{transient_limit}) after {delay:g}s"
                        )
                        time.sleep(delay)
                        request = _LaunchRequest(
                            name,
                            rate_limit_attempt=request.rate_limit_attempt,
                            policy_attempt=request.policy_attempt,
                            transient_attempt=next_transient_attempt,
                            invocation_attempt=request.invocation_attempt + 1,
                            retry_reason=_transient_retry_reason(rc),
                        )
                        continue
                    if rc != 0:
                        _resource_finish_target(name)
                        return self._failure_code([(name, rc)])
                    _resource_finish_target(name)
                    resumelib.mark_completed(("review", phase, name))
                    break

        print()
        print("Review agents completed.")

        print()
        print("========================================")
        print(" Review Results")
        print("========================================")
        for name in names:
            wd = ws.work_dir(name)
            if phase == "specgen":
                review_file = wd / "spec" / "review-specgen.md"
            elif phase == "validation":
                review_file = wd / "spec" / "review-validation.md"
            else:  # analysis
                review_file = wd / "review-analysis.md"
            if review_file.is_file() and review_file.stat().st_size > 0:
                print(f"  {name}: review written ({_wc_l(review_file)} lines)")
            elif review_file.is_file():
                print(f"  {name}: review empty (check log)")
            else:
                print(f"  {name}: (no review file generated — check log)")
        try:
            resumelib.clear_completed(completed_prefix)
        except resumelib.ResumeError as exc:
            print(f"ERROR: {exc}")
            return 1
        return 0

    def _launch_review(
        self,
        ws: Workspace,
        name: str,
        phase: str,
        adapter: Path,
        claude_alias: str,
        *,
        rate_limit_attempt: int = 1,
        policy_attempt: int = 0,
        transient_attempt: int = 0,
        invocation_attempt: int = 1,
        retry_reason: str = "fresh",
        policy_step: Step | None = None,
    ) -> int:
        """Run one review invocation; on a policy stop, record its retry in ``_review_retry``."""
        self._review_retry = None
        wd = ws.work_dir(name)
        # specgen/validation logs go under spec/ to match pipeline summary expectations
        log_dir = wd / "spec" if phase in ("specgen", "validation") else wd
        log_file = log_dir / f"review-{phase}.log"
        if phase == "analysis":
            prompt = self._analysis_prompt(wd, name)
        elif phase == "specgen":
            prompt = self._specgen_prompt(wd, name)
        elif phase == "validation":
            prompt = self._validation_prompt(wd, name)
        else:
            print(f"Unknown phase: {phase}")
            raise SystemExit(1)
        print(f"[{_ts()}] Reviewing {name} ({phase})...")
        log_dir.mkdir(parents=True, exist_ok=True)
        pid_file = log_dir / f"review-{phase}.pid"
        prompt_file = log_dir / f".review-{phase}-prompt.md"
        activity_log = log_file.with_suffix(".activity.jsonl")
        resume_state = _resume_state_path(log_file)
        attempt_files = (
            prompt_file,
            log_file,
            last_message_path(log_file),
            activity_log,
            log_file.with_suffix(".raw.json"),
            log_file.with_suffix(".usage.json"),
        )
        repo_dir = ws.find_repo_dir(name)
        launch_cwd = Path.cwd().resolve()
        if ws.uses_private_source():
            if not repo_dir:
                raise RuntimeError(f"private source is missing for {name!r}")
            launch_cwd = Path(repo_dir)
        resume_logical = ("review", phase, name)
        checkpoint_model, checkpoint_effort = _checkpoint_tuning(adapter, self._model, self._effort)
        claim = resumelib.prepare_turn(
            resume_logical,
            phase=f"review:{phase}",
            target=name,
            kind="review",
            adapter=adapter,
            model=checkpoint_model,
            effort=checkpoint_effort,
            codex_profile=self._codex_profile,
            claude_alias=claude_alias,
            cwd=launch_cwd,
            resume_state=resume_state,
            prompt_file=prompt_file,
            log_file=log_file,
        )
        if claim.manual:
            rate_limit_attempt = claim.rate_limit_attempt
            policy_attempt = claim.policy_attempt
            transient_attempt = claim.transient_attempt
            retry_reason = "manual"
        # Without resume records every claim reports attempt 1; the caller's
        # request count still tells a retry from a new turn.
        new_turn = claim.attempt == 1 and invocation_attempt <= 1 and not claim.manual
        invocation_attempt = claim.attempt
        known_ladder = self._ladder_map().get(name)
        if new_turn:
            ladder = Ladder()
        elif known_ladder is None:
            ladder = Ladder.from_cursor(claim) if claim.manual or claim.attempt > 1 else Ladder()
        else:
            ladder = known_ladder
        self._ladder_map()[name] = ladder
        if ladder.fresh_pending and resume_state.is_file():
            ladder.fresh_pending = False
        if policy_step is not None:
            ladder.begin(policy_step)
        resumelib.update_turn(
            resume_logical,
            rate_limit_attempt=rate_limit_attempt,
            policy_attempt=policy_attempt,
            transient_attempt=transient_attempt,
            invocation_attempt=invocation_attempt,
            retry_reason=retry_reason,
            **ladder.cursor(),
        )
        archived_attempts: dict[Path, Path] = {}
        compaction_receipt: Path | None = None
        if invocation_attempt == 1:
            _clear_attempt_archives((*attempt_files, *_policy_compaction_archives(log_file)))
            _clear_resume_state(resume_state)
        else:
            archived_attempts = _archive_attempt(attempt_files, invocation_attempt - 1)
        if policy_step is Step.FRESH:
            _clear_resume_state(resume_state)
            _resource_note_policy(wd, "fresh_conversation")
        elif policy_step is Step.COMPACT:
            compaction_receipt = _attempt_path(policy_recovery.compaction_receipt(log_file), invocation_attempt)
        resumable = resume_state.is_file()
        prompt_reason = (
            "manual" if claim.manual else ("policy" if policy_attempt > 0 and not resumable else retry_reason)
        )
        prompt = _policy_turn_prompt(
            prompt,
            prompt_reason,
            resumable=resumable,
            manual_extra=self._manual_prompt_extra(ws, name) if claim.manual else "",
            step=policy_step,
            ladder=ladder,
        )
        prompt_file.write_text(prompt)
        system_prompt_args = _system_prompt_argv(prompt_file)
        with contextlib.suppress(OSError):
            activity_log.unlink()
        env = os.environ.copy()
        for key in (RESOURCE_INVOCATION_ENV, RESOURCE_ROOT_ENV, RESOURCE_PHASE_ENV):
            env.pop(key, None)
        env["SPECULAR_WORK_DIR"] = str(wd)
        if ws.uses_private_source():
            env["SPECULAR_TARGET_REPO_DIR"] = repo_dir
            env["PWD"] = str(launch_cwd)
            sanitize_snapshot_git_environment(env, ceiling=ws.private_git_ceiling([name]))
        else:
            env["PWD"] = str(launch_cwd)
        env.pop("SPECULAR_ACTIVITY_LOG", None)
        show_progress = progress.enabled()
        if show_progress:
            env["SPECULAR_ACTIVITY_LOG"] = str(activity_log)

        ignored: set[Path] = set()
        for path in (
            log_file,
            pid_file,
            _system_prompt_path(prompt_file),
            last_message_path(log_file),
            activity_log,
            log_file.with_suffix(".raw.json"),
            log_file.with_suffix(".usage.json"),
            resume_state,
        ):
            with contextlib.suppress(ValueError):
                ignored.add(path.relative_to(wd))
        snapshot = progress.workspace_snapshot(wd, ignored)
        runtime_files = [wd / path for path in ignored] + list(_policy_compaction_archives(log_file))
        if policy_step is Step.FRESH:
            ladder.baseline = policy_recovery.workspace_snapshot([wd], runtime_files)
        prelaunch_log_stamp = progress.file_stamp(log_file)
        prelaunch_activity_stamp = progress.file_stamp(activity_log)
        proc: subprocess.Popen[bytes] | None = None
        running: progress.RunningAgent | None = None
        try:
            usage_path = log_file.with_suffix(".usage.json")
            _resource_note_agent(
                wd,
                log_file,
                attempt=invocation_attempt,
                archived_usage_path=archived_attempts.get(usage_path),
            )
            tlc_tasks.prepare_environment(env, log_file, SPECULAR_ROOT)
            command = [
                str(adapter),
                # bash: prompt=$(generate_..._prompt) — command substitution
                # strips trailing newlines before the adapter sees the prompt.
                f"--prompt={prompt.rstrip(chr(10))}",
                "--max-turns=30",
                f"--claude-alias={claude_alias}",
                *_model_effort_argv(adapter, self._model, self._effort, self._codex_profile, self._agy_project),
                f"--log={log_file}",
                f"--resume-state={resume_state}",
                *system_prompt_args,
                "--background",
            ]
            if compaction_receipt is not None:
                command = policy_recovery.compact_command(
                    command,
                    adapter_name=adapter.stem,
                    resume_state=resume_state,
                    receipt=compaction_receipt,
                    claude_alias=claude_alias,
                    usage=usage_path,
                    root=SPECULAR_ROOT,
                )
            silence_since = _start_silence_clock(log_file, self._silence_timeout)
            proc = subprocess.Popen(
                command,
                env=env,
                cwd=launch_cwd,
                start_new_session=True,
                pass_fds=resumelib.inherited_run_lock_fds(),
            )
            running = progress.RunningAgent(
                name=name,
                proc=proc,
                work_dir=wd,
                log=log_file,
                activity_log=activity_log,
                ignored=ignored,
                reported_snapshot=snapshot,
                log_stamp=prelaunch_log_stamp,
                activity_stamp=prelaunch_activity_stamp,
                adapter_name=adapter.stem,
                target=name,
                policy_attempt=policy_attempt,
                transient_attempt=transient_attempt,
                invocation_attempt=invocation_attempt,
                resume_state=resume_state,
                silence_since=silence_since,
            )
            pid_file.write_text(f"{proc.pid}\n")
            print(f"  PID={proc.pid}  Log: {log_file}")
            while True:
                if show_progress:
                    progress.report([running], self.progress_config)
                _, completed = self._reap_agents([running], show_progress)
                if completed:
                    rc = completed[0][1]
                    compaction_failed = False
                    if compaction_receipt is not None:
                        if policy_recovery.compaction_completed(compaction_receipt):
                            _resource_note_policy(wd, "compaction")
                        else:
                            compaction_failed = rc == POLICY_BLOCKED_RC
                    if rc == POLICY_BLOCKED_RC:
                        # Reaped: an interrupt during the wait must not signal its reused PID.
                        proc = None
                        if compaction_failed:
                            _resource_forget_agent(wd, log_file)
                            ladder.compaction_failed()
                        else:
                            _resource_note_policy(wd, "interruption")
                        step = _policy_plan(
                            ladder,
                            spent=policy_attempt - (1 if compaction_failed else 0),
                            budget=self._policy_retries,
                            resume_state=resume_state,
                            adapter_name=adapter.stem,
                            codex_profile=self._codex_profile,
                            snapshot=lambda: policy_recovery.workspace_snapshot([wd], runtime_files),
                        )
                        running.policy_retry = step is not None
                        self._review_retry = _ReviewRetry(
                            retry=step is not None,
                            step=step,
                            policy_attempt=policy_attempt if compaction_failed else policy_attempt + 1,
                            compaction_failed=compaction_failed,
                        )
                        if not compaction_failed:
                            _wait_policy_tlc(name, wd, log_file)
                        self._end_policy_tlc_wait(running)
                    return rc
                time.sleep(self.progress_config.poll_seconds)
        except BaseException:
            if proc is not None:
                self._terminate_processes([proc])
            raise

    def _analysis_prompt(self, wd: Path, name: str) -> str:
        return f"""# Code Analysis Review: {name}

Review the code analysis outputs for quality and completeness.

## Files to Review

- Modeling Brief: {wd}/modeling-brief.md
- Analysis Report: {wd}/analysis-report.md

## Review Checklist

Score each item 1-5 (1=missing, 3=adequate, 5=excellent):

1. **Coverage Statistics**: Are they reported? Is coverage sufficient for the requested scope?
2. **Scenarios**: Are mechanisms and interactions well-defined and supported by evidence? Judge coverage against the scope, without a fixed Scenario count.
3. **Evidence Quality**: Does each bug cite file:line, issue numbers, and commit references?
4. **Model-Checkable Findings**: Are findings classified? How many are model-checkable?
5. **Modeling Brief Completeness**: Variables, actions, invariants, extensions all specified for the requested scope?
6. **False Positive Control**: Were excluded issues documented with reasons?
7. **Source Code Annotations**: Are file:line references present throughout?

## Output

Write your review to: {wd}/review-analysis.md

Format:
```markdown
# Code Analysis Review: {name}

## Scores
| Criterion | Score | Notes |
|-----------|-------|-------|
| Coverage Statistics | X/5 | ... |
| Scenarios | X/5 | ... |
| Evidence Quality | X/5 | ... |
| Model-Checkable Findings | X/5 | ... |
| Modeling Brief Completeness | X/5 | ... |
| False Positive Control | X/5 | ... |
| Source Code Annotations | X/5 | ... |

## Overall: X/35

## Issues Found
- ...

## Verdict: PASS / NEEDS_IMPROVEMENT
```
"""

    def _specgen_prompt(self, wd: Path, name: str) -> str:
        spec_dir = wd / "spec"
        if model_backend.is_stateright(work=wd):
            header = f"""# Spec Generation Review (Stateright): {name}

Review the generated Rust/Stateright specification crate for correctness and completeness.

## Files to Review

- Manifest: {spec_dir}/Cargo.toml
- Base Spec: {spec_dir}/src/base.rs
- MC Spec: {spec_dir}/src/mc.rs
- Trace Spec: {spec_dir}/src/trace.rs
- CLI Entrypoint: {spec_dir}/src/main.rs
- Instrumentation: {spec_dir}/instrumentation-spec.md
- Modeling Brief (reference): {wd}/modeling-brief.md
- Coverage Audit: {spec_dir}/brief-coverage.md

## Review Checklist

Score each item 1-5:

1. **Scope and Scenario Coverage**: Does the spec cover the requested scope and each Scenario in the brief, including behavior without a bug hypothesis?
2. **Action Design**: Are actions named after impl functions? Are code paths split where they diverge?
3. **Source Annotations**: Does every logic block cite file:line?
4. **Invariant Coverage**: Are standard + extension invariants present for each Scenario?
5. **MC Spec Structure**: Are only fault-injection actions bounded? Symmetry (`Representative`) and named configs (`MC`, `MC_hunt_*`, `MC_hunt_*_live`) present?
6. **Trace Spec Design**: Are silent actions tightly constrained? `validate_post_state` implemented (not a stub)?
7. **Instrumentation Mapping**: Is there a 1:1 mapping between spec actions and code locations?
8. **Logical Correctness**: Check for tautologies, impossible guards, typos in temporal properties, and clean `cargo check`."""
        else:
            header = f"""# Spec Generation Review: {name}

Review the generated TLA+ specs for correctness and completeness.

## Files to Review

- Base Spec: {spec_dir}/base.tla
- Base Config: {spec_dir}/base.cfg
- MC Spec: {spec_dir}/MC.tla
- MC Config: {spec_dir}/MC.cfg
- Trace Spec: {spec_dir}/Trace.tla
- Trace Config: {spec_dir}/Trace.cfg
- Instrumentation: {spec_dir}/instrumentation-spec.md
- Modeling Brief (reference): {wd}/modeling-brief.md
- Coverage Audit: {spec_dir}/brief-coverage.md

## Review Checklist

Score each item 1-5:

1. **Scope and Scenario Coverage**: Does the spec cover the requested scope and each Scenario in the brief, including behavior without a bug hypothesis?
2. **Action Design**: Are actions named after impl functions? Are code paths split where they diverge?
3. **Source Annotations**: Does every logic block cite file:line?
4. **Invariant Coverage**: Are standard + extension invariants present for each Scenario?
5. **MC Spec Structure**: Are only fault-injection actions bounded? Symmetry/view/constraints present?
6. **Trace Spec Design**: Are silent actions tightly constrained? Post-state validation present?
7. **Instrumentation Mapping**: Is there a 1:1 mapping between spec actions and code locations?
8. **Logical Correctness**: Check for tautologies, impossible guards, typos in temporal properties."""
        return (
            header
            + f"""

## Output

Write your review to: {spec_dir}/review-specgen.md

Format:
```markdown
# Spec Generation Review: {name}

## Scores
| Criterion | Score | Notes |
|-----------|-------|-------|
| Scope and Scenario Coverage | X/5 | ... |
| Action Design | X/5 | ... |
| Source Annotations | X/5 | ... |
| Invariant Coverage | X/5 | ... |
| MC Spec Structure | X/5 | ... |
| Trace Spec Design | X/5 | ... |
| Instrumentation Mapping | X/5 | ... |
| Logical Correctness | X/5 | ... |

## Overall: X/40

## Issues Found
- ...

## Verdict: PASS / NEEDS_IMPROVEMENT
```
"""
        )

    def _validation_prompt(self, wd: Path, name: str) -> str:
        spec_dir = wd / "spec"
        syntax_tool = "cargo check" if model_backend.is_stateright(work=wd) else "SANY"
        return f"""# Validation Review: {name}

Review the spec validation results and summarize readiness for trace validation.

## Files to Review

- Validation Report: {spec_dir}/validation-report.md
- Quick MC Log (if exists): {spec_dir}/quick-mc.log

## Review Checklist

1. **Syntax**: Did all specs pass {syntax_tool}?
2. **MC Results**: Any violations found? Expected or unexpected?
3. **Readiness**: Is the spec ready for trace validation? What needs instrumentation first?

## Output

Write your review to: {spec_dir}/review-validation.md

Format:
```markdown
# Validation Review: {name}

## Status
- Syntax: PASS/FAIL
- MC: PASS/FAIL/TIMEOUT/SKIPPED
- Ready for trace validation: YES/NO

## Next Steps
- ...

## Verdict: PASS / NEEDS_IMPROVEMENT
```
"""


PHASES: dict[str, Phase] = {
    p.key: p
    for p in [
        CodeAnalysisPhase(),
        SpecGenerationPhase(),
        HarnessGenerationPhase(),
        BugClassificationPhase(),
        SpecValidationPhase(),
        BugConfirmationPhase(),
        ReviewPhase(),
    ]
}


def main(argv: list[str]) -> int:
    rename_check.exit_on_legacy_settings()
    exit_on_invalid_switches()
    # bash echo flushed per line; python block-buffers when stdout is a pipe
    # (launch_pipeline.sh tees everything), which would hold progress lines —
    # including the Monitor hint — in the buffer for the hours p.wait() blocks.
    # errors="replace": progress now relays agent-written text, and an ambient
    # non-UTF-8 locale must not kill the launcher on the first non-ASCII byte.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True, errors="replace")
    if argv and argv[0] == "incremental":
        from specular.ci_phase import IncrementalPhase

        PHASES["incremental"] = IncrementalPhase()
    elif argv and argv[0] == "main":
        from specular.single_session import SingleSessionPhase, apply_prompt_defaults

        apply_prompt_defaults()
        PHASES["main"] = SingleSessionPhase()
    if not argv or argv[0] not in PHASES:
        print(f"usage: phaselib.py <phase> [options] <target>...\nphases: {', '.join(PHASES)}", file=sys.stderr)
        return 2
    global _RESOURCE_RECORDER
    recorder = ResourceInvocationRecorder.from_environment()
    previous_recorder = _RESOURCE_RECORDER
    _RESOURCE_RECORDER = recorder
    try:
        phase = PHASES[argv[0]]
        with contextlib.ExitStack() as stack:
            phase._runtime_stack = stack
            stack.callback(setattr, phase, "_runtime_stack", None)
            return phase.run(argv[1:])
    finally:
        _RESOURCE_RECORDER = previous_recorder


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
