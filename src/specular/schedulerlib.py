"""Python port of scripts/exp/scheduler.sh (migration step 6).

Overnight batch scheduler: runs queue tasks through launch_pipeline.sh with N
parallel workers, pausing on quota and retrying transient API failures. Every
observable behavior (log lines, status files, summary tallies, exit codes) is
pinned by tests/unit/test_schedulerlib.py and the batch dry-run in tests/e2e.
The cutover changes and wart fixes below are deliberate deviations from the
bash original (git history preserves it).

Cutover changes (per-task isolation, agreed 2026-07-04):
  - every task's pipeline gets --run-id=<scheduler-run>-<n>-<name>: outputs go
    to an isolated runs/<id>/ workspace instead of the canonical
    case-studies/<name>/ dirs (which keep holding the artifact clone this
    scheduler sets up). One run dir per task,
    not per scheduler run — the run-scoped artifacts (pipeline.log, run.json)
    live at the run root and would collide across parallel workers.
  - the transient-retry agent.log probe reads the isolated run's real phase-1
    log; the bash probed case-studies/<name>/agent.log, which was never
    written, so that whole retry branch was dead.
  - the FAIL line reports the pipeline's real exit code (bash always said
    exit=0: `local rc=$?` read the failed `if` statement's own status).
  - unparseable usage JSON warns and proceeds like the pipeline's quota gate
    (bash treated it as over-quota and slept through reset windows).
  - queue parsing: an unterminated final line is kept (bash dropped the task);
    a whitespace-only line is blank (a tabs-only line was a phantom task); the
    queue-format help no longer advertises the never-implemented per-task
    prompt_file column.

Wart fixes (step 7, 2026-07-04 — goldens intentionally regenerated):
  - setup runs once, in main()'s setup phase. The bash ran setup_task again
    inside every run_task, doubling the setup logs; a clone failure now aborts
    the scheduler in the setup phase (the bash main-scope set -e did the same)
    instead of also having a silent per-task death path.
  - the summary tally counts dry-run tasks (`Dry=N`); the bash printed their
    DRY lines but counted them nowhere, so the tally didn't add up to Total.
  - the exit code is 1 when any task failed (0 otherwise); the bash always
    exited 0, invisible to cron/CI wrappers. Quota-drained ("not-started")
    tasks are a scheduling outcome, not a failure — they don't flip it.
  - setup paths are pathlib joins; the bash string interpolation leaked
    artifacts like `case-studies//artifact/` into logs when a malformed queue
    line yielded an empty name/repo field (identical for well-formed names).

Concurrency: bash forked a subshell per task; here each task runs in a thread
whose only work is spawning the pipeline subprocess, log/status bookkeeping and
backoff sleeps — the actual parallelism is the pipeline child processes, same
as bash.

Sleeps go through the external `sleep` command deliberately, so a test can stub
`sleep` on PATH to run the poll loop instantly (tests/e2e stubs it for the batch
dry-run).

Sanctioned deviations from the bash (agreed 2026-07-04, unit-test pinned):
  - malformed resets_at timestamps: bash's `date -d` died under set -e and took
    the whole scheduler down; _epoch degrades to the 60s floor instead
    (pipelinelib semantics).
  - numeric flags (--workers/--windows/--max-turns/--threshold*) are validated
    at parse time; bash accepted garbage and then hung or spun in arithmetic.
    --workers additionally requires >= 1: bash took 0/negative and the fill
    loop spun forever without ever dispatching a task.
  - a flag missing its value errors out cleanly; bash died on `set -u`.
  - a relative --prompt resolves via abspath; missing or unreadable guidance
    fails before scheduler logs or task workspaces are created.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from contextlib import ExitStack, suppress
from datetime import datetime
from pathlib import Path

# scheduler.sh runs this file by path, which puts src/specular/ on sys.path but
# not src/; add the package root as pipelinelib does.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from specular import layout, quota, runtime
from specular.adapters.utils.run_lock import inherited_run_lock_fds
from specular.adapters.utils.switches import exit_on_invalid as exit_on_invalid_switches
from specular.agent_config import AgentConfigError, load_agent_routing
from specular.output_index import is_safe_target_name

SCRIPT_DIR = Path(__file__).resolve().parent  # src/specular
SPECULAR_ROOT = SCRIPT_DIR.parent.parent
# usage.sh stays under scripts/exp/
EXP_DIR = SPECULAR_ROOT / "scripts" / "exp"

# the bash --help printed the scheduler.sh header comment via sed (lines 2 to
# the first blank line, `# ` stripped); the text is pinned by help_scheduler
HELP = """
Overnight batch scheduler for Specular pipeline.

Runs tasks from a queue file with N parallel workers.
Pauses when usage exceeds threshold, waits for 5-hour window reset, resumes.
Stops after exhausting MAX_WINDOWS resets.

Usage:
  specular batch --queue FILE [options]

Options:
  --workers N         Parallel workers (default: 3)
  --threshold N       Usage % to pause at for windows up to a day long,
                      such as Claude's 5-hour window (default: 80);
                      alias: --threshold-short
  --threshold-7day N  Usage % to pause at for longer windows, such as
                      Claude's 7-day window, Antigravity's weekly quota or
                      Cursor's billing cycle (default: 95); alias:
                      --threshold-long
                      (Cursor's usage is checked only with
                      SPECULAR_CURSOR_QUOTA=on, Copilot's only with
                      SPECULAR_COPILOT_QUOTA=on)
  --windows N         Max resets to wait through (default: 3)
  --queue FILE     Task queue file (required)
  --max-turns N    Max agent turns per task (default: 0 = unlimited)
  --prompt FILE     Pass one guidance file to every task
  --setup-only     Only clone repos, don't run pipeline
  --dry-run        Print commands without executing
  --claude-alias NAME  Claude CLI profile (default: claude).
                       Forwarded to specular run so quota checks target the
                       same account.

Queue format (tab-separated):
  name|github|lang|reference[TAB]flags

  - flags: optional specular run flags (e.g. --skip-analysis)
  - --run-id, --isolate, and --no-isolate are reserved for the scheduler

Workspace: every task's pipeline runs isolated under runs/<run>-<n>-<name>/
(scheduler passes --run-id; canonical inputs stay in case-studies/<name>/).
When --prompt is set, the file is forwarded as modeling guidance to every task.
"""

_TRANSIENT_RE = re.compile(r"API Error: 5[0-9][0-9]|Internal server error|overloaded_error|Overloaded")


def _epoch(ts: str) -> int:
    """`date -d "$ts" +%s`. On unparseable input the bash died under set -e
    (sanctioned deviation): degrade to 0 → hugely negative wait → the 60s
    floor, matching pipelinelib._epoch."""
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _grep(path: str, pattern: re.Pattern[str] | str) -> bool:
    """`grep -q <pattern> <path> 2>/dev/null` — byte-tolerant, missing file is
    just a miss."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return False
    if isinstance(pattern, str):
        return pattern in text
    return pattern.search(text) is not None


class Scheduler:
    def __init__(self) -> None:
        self.workers = 3
        self.threshold = "80"  # raw strings: displayed verbatim + exported to QUOTA_5H/7D
        self.threshold_7day = "95"
        self.max_windows = 3
        self.unchecked_agents_noted: set[str] = set()
        self.over_report = ""  # what check_usage found over quota, for the log
        self.queue_file = ""
        self.max_turns = 0
        self.prompt_file = ""
        self.dry_run = False
        self.setup_only = False
        self.claude_alias = os.environ.get("CLAUDE_ALIAS") or "claude"

        self.run_id = ""
        self.log_dir = ""
        self.windows_used = 0
        self.task_targets: list[str] = []
        self.task_flags: list[str] = []
        self._log_lock = threading.Lock()

    # ── logging ─────────────────────────────────────────────────────────────
    def log(self, msg: str) -> None:
        """`echo "[$(date ...)] $*" | tee -a scheduler.log`."""
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        with self._log_lock:
            print(line, flush=True)
            with open(f"{self.log_dir}/scheduler.log", "a") as f:
                f.write(line + "\n")

    def _sleep(self, secs: int) -> None:
        subprocess.run(["sleep", str(secs)], check=False)

    # ── arg parsing ─────────────────────────────────────────────────────────
    def parse_args(self, argv: list[str]) -> int | None:
        def val(i: int, flag: str) -> str | None:
            if i + 1 >= len(argv):
                print(f"ERROR: {flag} requires a value", file=sys.stderr)
                return None
            return argv[i + 1]

        def num(flag: str, v: str, as_int: bool) -> str | None:
            try:
                (int if as_int else float)(v)
            except ValueError:
                print(f"ERROR: invalid value for {flag}: '{v}'", file=sys.stderr)
                return None
            return v

        i = 0
        while i < len(argv):
            a = argv[i]
            if a in (
                "--workers",
                "--threshold",
                "--threshold-short",
                "--threshold-7day",
                "--threshold-long",
                "--windows",
                "--queue",
                "--max-turns",
                "--prompt",
                "--claude-alias",
            ):
                v = val(i, a)
                if v is None:
                    return 1
                if a in ("--workers", "--windows", "--max-turns"):
                    if num(a, v, as_int=True) is None:
                        return 1
                if a.startswith("--threshold") and num(a, v, as_int=False) is None:
                    return 1
                if a == "--workers":
                    self.workers = int(v)
                    if self.workers < 1:  # 0/negative would spin the fill loop forever
                        print(f"ERROR: --workers must be >= 1 (got {v})", file=sys.stderr)
                        return 1
                elif a in ("--threshold", "--threshold-short"):
                    self.threshold = v
                elif a in ("--threshold-7day", "--threshold-long"):
                    self.threshold_7day = v
                elif a == "--windows":
                    self.max_windows = int(v)
                elif a == "--queue":
                    self.queue_file = v
                elif a == "--max-turns":
                    self.max_turns = int(v)
                elif a == "--prompt":
                    self.prompt_file = v
                else:
                    self.claude_alias = v
                i += 2
            elif a.startswith("--claude-alias="):
                self.claude_alias = a.split("=", 1)[1]
                i += 1
            elif a == "--setup-only":
                self.setup_only = True
                i += 1
            elif a == "--dry-run":
                self.dry_run = True
                i += 1
            elif a in ("-h", "--help"):
                print(HELP.rstrip("\n"))
                return 0
            else:
                print(f"Unknown: {a}", file=sys.stderr)
                return 1
        return None

    # ── usage gate ──────────────────────────────────────────────────────────
    def check_usage(
        self,
        agents: Sequence[str] = ("claude-code",),
        models: Mapping[str, Collection[str | None]] | None = None,
    ) -> bool:
        """True = under quota, proceed. When an agent is over a threshold,
        writes the earliest resets_at into .reset_at and returns False. A
        fetch or parse failure warns and proceeds. *models* lists the models a
        task may run per agent (Cursor's usage depends on the model)."""
        resets: list[str] = []
        over_any = False
        self.over_report = ""
        queries: list[tuple[str, str | None]] = []
        for agent in agents:
            # A check that does not depend on the model is asked once per agent.
            per_model = (models or {}).get(agent) if agent in quota.MODEL_DEPENDENT_CHECKS else None
            queries += [(agent, model) for model in sorted(per_model or {None}, key=str)]
        for agent, model in queries:
            check = quota.check_for_agent(agent)
            if check is None:
                continue
            query = quota.QuotaQuery(usage_script=EXP_DIR / "usage.sh", claude_alias=self.claude_alias, model=model)
            try:
                status = check(query)
            except Exception:  # a failing check must not stop the scheduler
                status = quota.QuotaStatus(error="fetch")
            # Raw provider output for debugging; Claude's keeps its old name.
            name = ".usage.json" if agent == "claude-code" else f".usage-{agent}.json"
            Path(f"{self.log_dir}/{name}").write_bytes(status.raw)
            if status.error:
                kind = "parse" if status.error == "parse" else "fetch"
                self.log(f"WARN: usage {kind} failed for {agent}")
                continue
            try:
                over = quota.over_windows(status, self.threshold, self.threshold_7day)
            except ValueError:
                self.log(f"WARN: usage parse failed for {agent}")
                continue
            if over:
                over_any = True
                resets += [window.resets_at for window, _ in over]
                described = ", ".join(quota.describe(window, threshold) for window, threshold in over)
                if f"{agent} {described}" not in self.over_report:  # e.g. two models in one Cursor pool
                    self.over_report = f"{self.over_report}; {agent} {described}".lstrip("; ")
        if not over_any:
            return True
        known = sorted(r for r in resets if r)
        Path(f"{self.log_dir}/.reset_at").write_text(known[0] if known else "")
        return False

    def task_models(self, idx: int) -> dict[str, set[str | None]] | None:
        """Models task idx may run, by agent: its --agent and --model (the
        pipeline default is claude-code), or the default profile and every
        profile routed to a phase in its --agent-config. A model of None is
        the agent's own default. None when that config is unreadable; the
        pipeline then reports the error itself."""
        default_model = os.environ.get("SPECULAR_MODEL") or None  # as the pipeline resolves an unset model
        agent, model = "claude-code", default_model
        for flag in self.task_flags[idx].split():
            if flag.startswith("--agent="):
                agent = flag.split("=", 1)[1]
            elif flag.startswith("--model="):
                model = flag.split("=", 1)[1] or None
            elif flag.startswith("--agent-config="):
                try:
                    routing = load_agent_routing(Path(flag.split("=", 1)[1]).expanduser())
                except (AgentConfigError, RuntimeError):  # RuntimeError: unknown ~user
                    return None
                models: dict[str, set[str | None]] = {}
                for selection in [routing.default, *(routing.profiles[name] for name in routing.phases.values())]:
                    chosen = default_model if selection.model is None else selection.model or None
                    models.setdefault(selection.agent, set()).add(chosen)
                return models
        return {agent: {model}}

    def task_agents(self, idx: int) -> set[str] | None:
        """Agents task idx may run; None when its --agent-config is unreadable."""
        models = self.task_models(idx)
        return None if models is None else set(models)

    def quota_agents(self, idx: int) -> list[str]:
        """Agents of task idx whose quota is checked before it starts, noting
        once per agent that the others have no pre-run check. An unreadable
        --agent-config keeps the default agent's check."""
        agents = self.task_agents(idx)
        if agents is None:
            agents = {"claude-code"}
        checked = sorted(agent for agent in agents if quota.check_for_agent(agent) is not None)
        for agent in sorted(agents - set(checked) - self.unchecked_agents_noted):
            self.unchecked_agents_noted.add(agent)
            self.log(
                f"NOTE: no pre-run usage check for {agent} ({quota.no_check_reason(agent)}); "
                "relying on rate-limit detection"
            )
        return checked

    def wait_for_quota(
        self,
        agents: Sequence[str] = ("claude-code",),
        models: Mapping[str, Collection[str | None]] | None = None,
    ) -> bool | None:
        """Block until under quota. False once MAX_WINDOWS resets are exhausted:
        the scheduler stops. None when the reset is too far away to wait for:
        only the task being started is skipped."""
        while not self.check_usage(agents, models):
            over = f"Over quota: {self.over_report}" if self.over_report else "Over quota"
            reset_at = ""
            with suppress(OSError):
                reset_at = Path(f"{self.log_dir}/.reset_at").read_text().rstrip("\n")
            sleep_secs = 600
            if reset_at:
                sleep_secs = _epoch(reset_at) - int(time.time()) + 120
                if sleep_secs < 60:
                    sleep_secs = 60
            if sleep_secs > quota.MAX_QUOTA_WAIT_SECONDS:
                self.log(
                    f"{over}; the reset at {reset_at} is {sleep_secs / 86400:.1f} days away, "
                    "past the 7-day wait limit, so not waiting"
                )
                return None
            self.windows_used += 1
            if self.windows_used > self.max_windows:
                self.log(over)
                self.log(f"Max resets ({self.max_windows}) exhausted, stopping scheduler")
                return False
            if reset_at:
                self.log(
                    f"{over}, sleeping {sleep_secs}s until {reset_at} (reset {self.windows_used}/{self.max_windows})"
                )
            else:
                self.log(f"{over}, no reset time, sleeping {sleep_secs}s")
            self._sleep(sleep_secs)
        return True

    # ── task queue ──────────────────────────────────────────────────────────
    def load_queue(self) -> None:
        if not os.path.isfile(self.queue_file):
            self.log(f"Queue file not found: {self.queue_file}")
            raise SystemExit(1)
        text = Path(self.queue_file).read_text()
        # cutover fixes over the bash `while IFS= read -r` loop: an unterminated
        # final line is kept (bash silently dropped the task), and a
        # whitespace-only line is blank (bash stripped spaces only, so a
        # tabs-only line became a phantom task with an empty name)
        for line_number, line in enumerate(text.split("\n"), start=1):
            if not line.strip() or re.match(r"^\s*#", line):
                continue
            if "\t" in line:
                target, flags = line.split("\t", 1)
                flags = flags.lstrip("\t")
            else:
                target, flags = line, ""
            for flag in flags.split():
                if flag in {"--run-id", "--isolate", "--no-isolate"} or flag.startswith("--run-id="):
                    self.log(f"Queue line {line_number}: scheduler-reserved flag {flag}")
                    raise SystemExit(1)
            name = target.split("|")[0]
            if not is_safe_target_name(name):
                self.log(f"Queue line {line_number}: unsafe target name {name!r}")
                raise SystemExit(1)
            self.task_targets.append(target)
            self.task_flags.append(flags)
        self.log(f"Loaded {len(self.task_targets)} tasks from {self.queue_file}")

    # ── setup: clone repo ───────────────────────────────────────────────────
    def setup_task(self, idx: int) -> None:
        target = self.task_targets[idx]
        fields = target.split("|")
        name = fields[0]
        github = fields[1] if len(fields) > 1 else ""

        work_dir = layout.data_root(SPECULAR_ROOT) / "case-studies" / name
        (work_dir / "spec").mkdir(parents=True, exist_ok=True)
        (work_dir / "artifact").mkdir(parents=True, exist_ok=True)

        repo_name = github.split("/")[-1]
        artifact_dir = work_dir / "artifact" / repo_name
        dotgit = artifact_dir / ".git"
        if not dotgit.is_dir() and not dotgit.is_file():
            self.log(f"CLONE {name}: github.com/{github} -> {artifact_dir}")
            if self.dry_run:
                self.log(f"DRY-RUN: git clone --depth 1 https://github.com/{github} {artifact_dir}")
            else:
                proc = subprocess.run(
                    ["git", "clone", "--depth", "1", f"https://github.com/{github}", str(artifact_dir)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                )
                lines = proc.stdout.splitlines()
                if lines:  # bash: `git clone ... 2>&1 | tail -1` (raw stdout, not log())
                    print(lines[-1], flush=True)
                if proc.returncode != 0:
                    # set -e parity: aborts the scheduler from main()'s setup
                    # phase before any task starts
                    raise SystemExit(proc.returncode)

    # ── worker ──────────────────────────────────────────────────────────────
    def _write_status(self, idx: int, status: str) -> None:
        Path(f"{self.log_dir}/status/{idx}").write_text(status + "\n")

    def task_run_id(self, idx: int) -> str:
        """The pipeline --run-id for task idx: <scheduler-run>-<n>-<name>,
        sanitized to the run-id charset (it becomes a path segment under
        runs/). The index keeps duplicate queue names from attaching to the
        same run dir."""
        name = self.task_targets[idx].split("|")[0]
        return f"{self.run_id}-{idx + 1}-" + re.sub(r"[^A-Za-z0-9._-]", "_", name)

    def task_args(self, idx: int) -> list[str]:
        """Use the same options for runtime preflight and the isolated worker."""
        args = [
            f"--claude-alias={self.claude_alias}",
            f"--run-id={self.task_run_id(idx)}",
            *self.task_flags[idx].split(),
        ]
        if self.max_turns > 0:
            args.append(f"--max-turns={self.max_turns}")
        if self.prompt_file:
            args.append(f"--guidance={self.prompt_file}")
        args.append(self.task_targets[idx])
        return args

    def run_task(self, idx: int) -> None:
        name = self.task_targets[idx].split("|")[0]
        task_log = f"{self.log_dir}/{idx + 1}-{name}.log"

        self.log(f"START #{idx + 1} {name}")
        self._write_status(idx, "running")
        cmd = ["bash", f"{SPECULAR_ROOT}/scripts/launch/launch_pipeline.sh", *self.task_args(idx)]

        if self.dry_run:
            self.log("DRY-RUN: " + " ".join(cmd))
            self._write_status(idx, "dry-run")
            return

        try:
            self._launch(idx, name, cmd, task_log)
        except Exception as exc:
            self._write_status(idx, "failed")
            self.log(f"FAIL  #{idx + 1} {name}  (launch error: {type(exc).__name__}: {exc})")

    def _launch(self, idx: int, name: str, cmd: list[str], task_log: str) -> None:
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            start_ts = int(time.time())
            with open(task_log, "w") as lf:
                rc = subprocess.run(
                    cmd, stdout=lf, stderr=subprocess.STDOUT, check=False, pass_fds=inherited_run_lock_fds()
                ).returncode
            elapsed = int(time.time()) - start_ts
            if rc == 0:
                self.log(f"DONE  #{idx + 1} {name}  (success, {elapsed}s, attempt {attempt})")
                self._write_status(idx, "success")
                return
            # cutover fix: the bash FAIL line always said exit=0 (`local rc=$?`
            # read the failed `if` statement's own status); report the real code

            is_transient = _grep(task_log, _TRANSIENT_RE)
            # cutover fix: the bash probed case-studies/<name>/agent.log, a path
            # the pipeline never wrote (phase agent logs live under the work
            # dir); probe the isolated run's actual phase-1 agent log.
            # Best-effort, two known edges: retries reuse the run dir (run-id is
            # per task, not per attempt), so an attempt that dies before phase 1
            # truncates agent.log can read the previous attempt's API error and
            # misclassify a real failure as transient — costs at most the
            # remaining bounded backoffs.
            run_dir = layout.data_root(SPECULAR_ROOT) / "runs" / self.task_run_id(idx)
            agent_log = f"{run_dir}/{name}/.specular-output/agent.log"
            if os.path.isfile(agent_log) and _grep(agent_log, "API Error:"):
                is_transient = True

            if is_transient and attempt < max_retries:
                backoff = 180 * attempt
                self.log(f"RETRY #{idx + 1} {name}  (API error, attempt {attempt}/{max_retries}, backoff {backoff}s)")
                self._sleep(backoff)
                continue

            self.log(f"FAIL  #{idx + 1} {name}  (exit={rc}, {elapsed}s, attempt {attempt})")
            self._write_status(idx, "failed")
            return

        # unreachable in practice (attempt 3's failure returns above) — bash had
        # the same dead tail, kept for parity
        self.log(f"FAIL  #{idx + 1} {name}  (exhausted {max_retries} retries)")
        self._write_status(idx, "failed")

    # ── main loop ───────────────────────────────────────────────────────────
    def main_loop(self) -> None:
        task_idx = 0
        active: list[threading.Thread] = []
        stopped = False

        while task_idx < len(self.task_targets) or active:
            # reap finished workers (bash: kill -0 sweep)
            active = [t for t in active if t.is_alive()]

            # fill worker slots
            while len(active) < self.workers and task_idx < len(self.task_targets):
                agents = self.quota_agents(task_idx)
                under = self.wait_for_quota(agents, self.task_models(task_idx)) if agents else True
                if under is None:  # nothing to wait for: skip this task, keep the rest of the queue
                    name = self.task_targets[task_idx].split("|")[0]
                    self.log(f"SKIP  #{task_idx + 1} {name}  (over quota)")
                    self._write_status(task_idx, "over-quota")
                    task_idx += 1
                    continue
                if not under:
                    self.log(f"Draining {len(active)} active tasks...")
                    for t in active:
                        t.join()
                    active = []
                    stopped = True
                    break
                t = threading.Thread(target=self.run_task, args=(task_idx,))
                t.start()
                active.append(t)
                task_idx += 1
                self._sleep(3)
            if stopped:
                break

            self._sleep(30)

        for t in active:
            t.join()

    def summary(self) -> int:
        self.log("===========================================")
        self.log("SUMMARY")
        total = len(self.task_targets)
        success = failed = dry = other = 0
        for i in range(total):
            name = self.task_targets[i].split("|")[0]
            try:
                s = Path(f"{self.log_dir}/status/{i}").read_text().rstrip("\n")
            except OSError:
                s = "not-started"
            if s == "success":
                success += 1
                self.log(f"  OK   {name}")
            elif s == "failed":
                failed += 1
                self.log(f"  FAIL {name}")
            elif s == "dry-run":
                dry += 1
                self.log(f"  DRY  {name}")
            else:
                other += 1
                self.log(f"  ---- {name} ({s})")
        self.log(
            f"Total={total}  Success={success}  Failed={failed}  Dry={dry}  Skipped={other}  Resets={self.windows_used}"
        )
        self.log(f"Logs: {self.log_dir}/")
        self.log("===========================================")
        return failed

    def main(self) -> int:
        self.log("===========================================")
        self.log(f"Specular Scheduler  run={self.run_id}")
        self.log(f"Workers={self.workers}  Threshold={self.threshold}%  MaxWindows={self.max_windows}")
        self.log("===========================================")

        self.load_queue()
        if not self.task_targets:
            self.log("Empty queue")
            return 0

        with ExitStack() as stack:
            if not self.dry_run and not self.setup_only:
                from specular.pipelinelib import Pipeline

                phases: set[str] = set()
                agents: set[str] = set()
                requirements: list[tuple[set[str], set[str], str]] = []
                for idx in range(len(self.task_targets)):
                    pipeline = Pipeline()
                    rc = pipeline.parse_options(self.task_args(idx))
                    if rc is not None:
                        return rc
                    if not pipeline.dry_run:
                        task_phases, task_agents = pipeline.runtime_requirements()
                        phases.update(task_phases)
                        agents.update(task_agents)
                        requirements.append((task_phases, task_agents, pipeline.checker))
                runtime.preflight(stack, phases, agents, interactive=False, requirements=requirements)
            return self._run_queue()

    def _run_queue(self) -> int:
        self.log("--- Setup phase ---")
        for i in range(len(self.task_targets)):
            self.setup_task(i)
        self.log("--- Setup complete ---")

        if self.setup_only:
            self.log("Setup-only mode, exiting")
            return 0

        self.main_loop()
        # wart fix (step 7): task failures surface in the exit code — the bash
        # always exited 0, so cron/CI wrappers couldn't tell a wiped-out run
        # from a clean one
        return 1 if self.summary() > 0 else 0

    def run(self, argv: list[str]) -> int:
        rc = self.parse_args(argv)
        if rc is not None:
            return rc
        if not self.queue_file:
            print("ERROR: --queue is required", file=sys.stderr)
            return 1

        # forward thresholds to launch_pipeline.sh's internal quota gate (its
        # QUOTA_5H/QUOTA_7D defaults don't read --threshold flags)
        os.environ["QUOTA_5H"] = os.environ["QUOTA_SHORT"] = self.threshold
        os.environ["QUOTA_7D"] = os.environ["QUOTA_LONG"] = self.threshold_7day

        if self.prompt_file and not self.prompt_file.startswith("/"):
            self.prompt_file = os.path.abspath(self.prompt_file)
        if self.prompt_file:
            try:
                with Path(self.prompt_file).open("rb"):
                    pass
            except OSError as exc:
                print(f"ERROR: cannot read --prompt file '{self.prompt_file}': {exc}", file=sys.stderr)
                return 1

        self.run_id = time.strftime("%Y%m%d_%H%M%S")
        self.log_dir = f"{layout.data_root(SPECULAR_ROOT)}/logs/scheduler/{self.run_id}"
        Path(self.log_dir, "status").mkdir(parents=True, exist_ok=True)

        return self.main()


def main(argv: list[str]) -> int:
    exit_on_invalid_switches()
    return Scheduler().run(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
