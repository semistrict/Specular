# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Use `specular run --checker=manyan` to model check with [Manyan](docs/Usage.md#manyan). Specular installs it as a dependency.
- Use `specular run --checker=apalache-mc` for [bounded symbolic checks with Apalache](docs/Usage.md#apalache).
- Use `specular run --checker=warpspec` for experimental [WarpSpec](docs/Usage.md#warpspec) model checking and simulation. TLC remains the default.
- Use `specular run --checker=statehound` for experimental [Statehound](docs/Usage.md#statehound) model checking and simulation.
- Use `specular run --checker=irontla` for experimental [IronTLA](docs/Usage.md#irontla) model checking and simulation.
- Specular automatically replays invariant violations from compatible checkers with TLC and flags unconfirmed traces.
- The optional agent sandbox (`SPECULAR_SANDBOX=on`) now also supports OpenCode and Pi.
- An agent that prints nothing for `--silence-timeout` minutes, for example while a test waits on standard input, is now stopped and its session resumed, at most 3 times. An agent is not stopped while a TLC task it started is running. Set the limit with `--silence-timeout=MIN` (default `70`), also when attaching with `--run-id`; `--silence-timeout=0` turns it off.
- `--phase-time-limit=PHASE=MIN,...` stops a run when a phase takes too long, for example because its agent keeps working after its outputs are done. It prints how to continue the run. There is no limit by default.

### Changed

- Start with `summary.md` to see newly identified bugs, prior reports and reproduction conditions. Follow a bug number to `confirmed-bugs.md` for its severity, impact and evidence. Select the reproduction method to open the test.

- Bug confirmation labels each bug's novelty `NEW`, `PARTIALLY KNOWN`, or `KNOWN`, and `summary.md` groups partially known bugs separately. A bug is partially known when part of it is already on record: one of the defects it needs, another path to the same wrong outcome, or a code comment that describes the same failure. Issues closed without a fix, and reports filed against another component that describe the same defect, now make a bug known; a code-review finding they already report is dropped before reproduction.

- For a partially known bug, `confirmed-bugs.md` now says which part is already known and which part is new.

- Each reproduced bug now has a likelihood (`High`, `Medium` or `Low`) next to its severity, with the conditions it needs. `summary.md` sorts bugs by severity, then likelihood. Severity still depends only on impact.

### Fixed

- `confirmed-bugs.md` now holds only each agent's final answer. With every agent except Codex, it also showed the agent's work log, such as `running …` and `reading …` lines. The full log is still in the run's `.log` files.
- Cursor's log no longer leaves out a message that arrives right after a background command finishes.
- With Pi and OpenCode, when a model call fails partway and is retried, Specular no longer takes a verdict from the failed attempt.
- Specular rates each finding once using its impact. Confirmed bugs and their final ratings now appear together in `confirmed-bugs.md`.
- `specular batch` now counts a task as failed when it cannot be started, for example when its log file cannot be opened, and exits with 1. Before, the task stayed `running` and the batch exited with 0.
- A step now fails when its agent leaves a file the next step needs empty, such as `modeling-brief.md` or `spec/base.tla`. Before, the step passed and the next step started from an empty file.

## [1.7.1] - 2026-12-19

### Security

- Specular reads Codex token counts directly from the CLI event stream. It no longer launches a package runner in the project under review to collect usage.
- The Claude quota check runs from Specular's own directory with Python in isolated mode.

### Changed

- Codex cost estimates use a bundled table of Standard API prices. Specular checks for price updates at most once every 24 hours when estimating cost. Set `SPECULAR_PRICING_AUTO_UPDATE=off` to use only local data. When a price is unavailable, the summary still shows the reported token counts.

See the [v1.7.1 release notes](docs/releases/v1.7.1.md) for upgrade steps.

## [1.7.0] - 2026-12-19

### Added

- Specular is now published on PyPI as `specular-cli`. Install it with `pipx install specular-cli` and run `specular setup`; the installed CLI does not need a checkout. See [Install](docs/Usage.md#install).
- The installed CLI keeps runs, logs and tools under `~/.specular`. Set `SPECULAR_HOME` to an absolute path to use another directory. Editable installs and the `./specular` launcher keep using the checkout. See [Tool and data directories](docs/Usage.md#tool-and-data-directories).
- `specular setup --check` checks the tools and the agent settings Specular knows about without changing them. `specular setup --tools-only` installs or repairs only the tools, without changing agent profiles or skills. See [Upgrades and repairs](docs/Usage.md#upgrades-and-repairs).
- Before a run, Specular checks the selected agents and the tools that the requested phases need. In a terminal, it offers to repair missing tools and then continues; in CI or with redirected input, it stops before the agent starts and asks you to run `specular setup --tools-only`.
- The GitHub Actions template can resume an unfinished Specular CI check by its saved run ID without starting a fresh check.
- Added Kiro CLI as a supported agent (`--agent=kiro-cli`), including per-phase selection with `--agent-config`, model and effort selection, exact session resume, rate-limit and transient-failure classification, credit usage reporting, and skills and MCP servers installed by `specular setup`. See [Kiro CLI](docs/agents/kiro-cli.md).
- The optional agent sandbox (`SPECULAR_SANDBOX=on`) now also supports Antigravity CLI.
- The optional agent sandbox now also supports GitHub Copilot CLI.
- Antigravity CLI now has a usage check: before each phase and `specular batch` task, and after a rate limit, Specular reads its quota with `agy -p /usage` and waits for the weekly reset when the quota is over the threshold.
- Antigravity CLI now gets Specular's per-run tools, as the other agents do: the TLC task tools on every launch, and the context tools in `--incremental` and `--orchestration=single-session` runs. Specular also compacts its conversation with agy's own `/compact`, when the agent asks for it or during policy recovery; it used to resume without compacting.
- GitHub Copilot CLI has an opt-in usage check (`SPECULAR_COPILOT_QUOTA=on`): Specular asks the CLI for the account's Copilot quota before each phase and `specular batch` task and after a rate limit.
- Antigravity CLI now runs with the stop gate, as Claude Code and Codex do: the agent cannot end its turn while a background job it started, such as TLC, is still running, or before the phase's deliverable is written.
- On macOS, commands that start agents now warn when GNU `timeout` is not on `PATH` and suggest `brew install coreutils`.
- `SPECULAR_CLAUDE_COMMAND` runs a Claude Code-compatible CLI in place of `claude` for `--agent=claude-code` and `specular setup`. See [Claude Code](docs/agents/claude-code.md#claude-code-compatible-clis).

### Changed

- The Python distribution is now named `specular-cli`; it was `specular`. If you installed an earlier version with `uv tool install -e .`, remove it with `uv tool uninstall specular` before you install 1.7.0.
- `specular setup` now shows the tool directory, the project for local skills and the detected agent commands, and in a terminal asks before it changes anything. It reuses compatible TLA+ JARs and tool environments, installs local skills into the directory where you start it (an editable install still uses the checkout), lists the configured agents and incomplete integrations at the end, and exits with status `3` when a selected agent integration fails. It no longer needs `curl` or `wget`.
- When `specular setup` finds Specular's MCP servers registered from a checkout, including one that has since been deleted, it shows their old and new locations and, in a terminal, asks whether to update them. Answers piped from a script leave them unchanged, and setup exits with status `3`. `specular setup --check` names such entries.
- On/off settings (`SPECULAR_SANDBOX`, `SPECULAR_STOP_GATE`, `SPECULAR_PROGRESS`, `SPECULAR_RULES`, `SPECULAR_NOTES`, `SPECULAR_DELEGATION`, `SPECULAR_STRICT_OUTPUTS`, `SPECULAR_COPILOT_QUOTA` and `SPECULAR_CURSOR_QUOTA`) now accept only `on` or `off`, in any letter case. Any other value, such as `1` or `true`, stops the run with an error that names the setting. Each setting used to accept its own set of values and ignore the rest without a warning, so `SPECULAR_SANDBOX=1` ran agents outside the sandbox. If you set `SPECULAR_CURSOR_QUOTA=1`, as 1.6.0 documented, change it to `SPECULAR_CURSOR_QUOTA=on`.
- `specular batch` now requires `--queue`. Without it, the command used to run `scripts/exp/tasks.queue`, a queue of Raft repositories kept in the checkout; that file is removed.
- `specular setup` now asks whether to install the Antigravity CLI skills globally, into `~/.gemini/config/skills`, or locally, into the project's `.agents/skills`. It used to install them only locally, so `agy` started outside the checkout did not find them.
- With `--agent-config`, Specular now warns when the profiles use more than one agent and `SPECULAR_MODEL` or `SPECULAR_EFFORT` is used for a profile that sets no `model` or `effort`. The warning names the variable, its value and those profiles. The value was used without notice, so a model name meant for one agent could reach another.
- The validation phase now fails with `validation incomplete (workflow_complete=false)` when the agent ends it before the required checks are done, instead of passing partial findings to bug confirmation. `spec/bug-report.md` lists the unfinished checks, and `specular run --run-id` resumes the phase.
- When a bug-confirmation worker writes its evidence but no valid `VERDICT:` line, Specular now asks the same session once for the verdict line and keeps the evidence.
- In incremental CI, the agent now writes properties for what users must not lose at changed code, such as latency, availability, progress and data, and treats a violation that leaves users worse off than the previous version as a bug candidate unless the update's purpose requires it.

### Fixed

- A CI check whose Agent stopped before saving its session no longer offers a resume command; resuming it failed with `native session state is unavailable`.
- In the agent sandbox on macOS, Go programs such as `gh` can now verify TLS certificates; they failed with `x509: OSStatus -26276`.
- Codex now runs in the agent sandbox when `SPECULAR_SANDBOX` is set to `ON` or `On`; it ran without the sandbox and without a warning.
- `SPECULAR_STOP_GATE=OFF` (or `Off`) now turns the stop gate off for Codex, as it already did for Claude Code; the Codex adapter only recognised lowercase `off`.
- Codex now starts in the agent sandbox; it exited at startup with `Read-only file system` (`Operation not permitted` on macOS) because it could not write its own state.
- In the agent sandbox, Claude Code can now resume its session; the session was not saved, so a retried turn failed with `No conversation found with session ID`.
- The turn and tool-use counts in Claude Code's `.usage.json` are now filled in when the working directory's path contains characters such as `_` or `.`.
- `specular setup` now installs skills globally when you answer `global` after an invalid answer to its global-or-local question; it installed them locally.
- `specular setup` now stops with an error when its input ends before a question is answered, for example when a script pipes too few answers; it repeated the question forever.
- Antigravity CLI no longer stops Specular's MCP tool calls, such as trace validation, after 3 minutes: `specular setup` now gives the three MCP servers it registers a 30-minute `timeoutSeconds`. Rerun `specular setup` to apply it.
- Specular's rules no longer replace a `developer_instructions` set in the Codex profile file selected with `--codex-profile` (`codex_profile` in `--agent-config`); they replaced it without a warning.
- OpenCode's usage now adds up correctly when one session runs over several launches. Each context-control round counted the session's earlier subagents again. For a retried turn, the summary showed only the last attempt and marked the usage as incomplete; it now adds up every attempt.
- When Codex or Copilot CLI fails for a reason Specular does not classify, such as not being logged in or an unknown model, the terminal and `pipeline.log` now show the CLI's exit status and the last lines of the phase log next to the phase failure, with the log's path.
- With `SPECULAR_SANDBOX=on`, Specular no longer compacts the conversation of Claude Code, Codex or GitHub Copilot CLI, because compaction started the CLI outside the sandbox without a warning. Policy recovery moves on to a fresh conversation instead, and an incremental CI or single-session round continues the same conversation and tells the agent not to request compaction again.
- The usage summary now counts the turn in which a bug-confirmation worker corrects its issue proposal; that turn's usage was left out with an `unexpected resource usage path` warning, and the phase's usage was marked incomplete.
- In an incremental CI or single-session run, when the agent asks for compaction and its next launch writes no usage, the usage summary no longer counts the launch before it twice; it marks that run's usage as incomplete.
- A TLC process that exits at the moment Specular checks it is now read as exited. Where pidfd is not available (a Python build without `os.pidfd_open`, a Linux kernel before 5.3, or a container that blocks it), the check could fail with `cannot inspect the managed TLC process state`.
- Bug confirmation now works when the source has no Git history of its own: a plain directory, a repository subdirectory copied by `--keep-original`, or a repository without commits. It used to stop every finding with `worktree isolation requested but '<path>' is not a git checkout`. For a directory that its repository ignores, each finding's isolated checkout now contains the directory's files; it used to contain only the rest of the repository.
- On macOS, `codex.sh --help` and `copilot-cli.sh --help` print their usage; they exited 1 with a `sed` error and no output.
- `specular setup` now stops at once when the `python3` on `PATH` is older than 3.10, the version Specular requires, and says so; it went on although the MCP tools it installs need 3.10. When such a `python3` is first on `PATH` anyway, as `/usr/bin/python3` 3.9 is on a stock Mac, the Claude Code adapter now starts and Codex keeps its stop gate; both failed with a `TypeError`.
- When a run is still locked by a live phase or agent, the error now names the processes holding the lock on macOS too, such as an orphaned agent; it named them only on Linux.
- When a resumed agent conversation comes back in a different session, as with a compatible CLI that opens a new session on resume, `specular run --run-id` now goes on in the new session and prints both session IDs; set `SPECULAR_RESUME_SESSION_CHECK=on` to stop instead. Where Specular stops, as for an automatic resume in a run started without `--run-id`, it stops a Claude Code agent at once and prints the commands that go on in the new session or restart the phase. The phase used to fail with `changed session ID` after the agent had worked through the whole turn, and nothing said how to continue.
- Where Specular stops a resumed conversation that comes back in a different session, it now stops Codex, GitHub Copilot CLI, Cursor CLI, Kiro CLI, OpenCode, Pi and Antigravity CLI at once and prints the commands that go on, as it already did for Claude Code. The agent used to work through the whole turn in the new session before the phase failed with `changed session ID`, and nothing said how to continue.
- On macOS without GNU coreutils on `PATH`, `wait_for_pid.sh` now waits for a background job such as TLC; it exited at once, so the stop gate could let the agent stop while the job still ran.
- `--effort=default`, or `default` in an agent's effort variable such as `CODEX_EFFORT`, now passes no effort to every agent, as it already did for Claude Code; the other agents received the literal value `default`.
- On macOS, stopping a run with SIGTERM no longer ends it with a `PermissionError` traceback and exit status 1; it exits with status 143, as on Linux.
- On macOS, a GitHub Copilot CLI agent that resumes its session with `SPECULAR_PROGRESS=off` no longer fails with `mktemp: ... File exists` while another such agent runs, or after one left its temporary file behind.

See the [v1.7.0 release notes](docs/releases/v1.7.0.md) for upgrade steps.

## [1.6.0] - 2026-12-03

### Added

- Added Cursor CLI as a supported agent (`--agent=cursor-cli`), including per-phase selection with `--agent-config`, exact chat resume, usage reporting, skills and MCP tools installed by `specular setup`.
- The optional agent sandbox (`SPECULAR_SANDBOX=on`) now also supports Cursor CLI.
- Added Google Antigravity CLI as a supported agent (`--agent=agy`), with model and effort selection, exact conversation resume, usage reporting, and skills and MCP tools installed by `specular setup`.

### Changed

- When Claude Code, OpenCode, Pi, Antigravity or Cursor CLI fails for a reason Specular does not classify, such as not being logged in or an unknown model, the terminal and `pipeline.log` now show the CLI's own message next to the phase failure, and name the file that keeps the full message when it has more lines or is shortened.
- A repair round now confirms again only the findings the repair can have changed and keeps every other verdict; `--reconfirm-all` restores confirming every current violation.
- Policy recovery now escalates from continuing the same session to compacting it and then to fresh conversations, stops early when fresh conversations make no progress, and defaults to 40 retries.
- After a policy interruption, Specular waits up to one hour for the TLC tasks the interrupted turn started before it retries or ends the turn.
- Trace validation counts coverage only from real executions, targets 90% of the modeled actions, and records a per-action audit in `harness/trace-coverage.md`.
- Usage checks now run per agent: Cursor CLI gets a usage check alongside Claude Code, and `specular batch` checks Claude usage only before tasks that run Claude Code. Thresholds apply by window length, with new names `--threshold-short`/`--threshold-long` and `QUOTA_SHORT`/`QUOTA_LONG`; the old names keep working.
- Plan usage-limit errors from Codex, Cursor CLI, OpenCode, Pi and Copilot CLI are treated as rate limits, so the run waits and retries instead of failing the phase.
- The run header lists the agent, model and effort each phase uses.
- Refreshed the case-study snapshot with new guava-retrying, LiteBox, cass-operator and TLAPS-Bench records and further Asterinas, etcd, NVFlare and OpenRaft results.

### Fixed

- Trace validation reports a trace spec that has no initial state as a failure.
- When Claude Code cannot reach the API, for example after a DNS failure (`ENOTFOUND`) or a dropped connection, Specular now resumes the session like other transient failures instead of failing the phase.
- Bug confirmation accepts reproduction tests written under the finding's own directory and no longer fails when parallel findings rewrite a shared work file.
- A policy retry no longer stops the TLC tasks of the conversation it continues, and those tasks are stopped when the retry never starts.
- A quoted Markdown table in a finding's evidence is no longer read as a row of the `confirmed-bugs.md` disposition table, which could fail a repair round.
- On macOS, interrupt cleanup now stops every agent when some agents have already exited.

See the [v1.6.0 release notes](docs/releases/v1.6.0.md) for upgrade steps.

## [1.5.0] - 2026-11-19

### Added

- Added `--confirm-first=only` to reproduce bug candidates from code analysis before any model is built, and `--confirm-first=continue` to then run the full workflow.
- Added liveness checking: modeling briefs cover liveness properties, generated specs include liveness patterns, and model checking runs liveness configurations and classifies liveness counterexamples.
- Added experimental `--orchestration=single-session`, which runs analysis through validation and repairs in one agent session.

### Changed

- Renamed the project from Specula to Specular: the command is now `specular`, environment variables use the `SPECULAR_` prefix, and run outputs go to `.specular-output/`. Existing installs must switch once; see [Switching from Specula](docs/Usage.md#switching-from-specula).
- Scaled modeling guidance and verification to the requested scope.

### Fixed

- Bound confirmation verdicts to the inspected snapshot, kept repair limits across resume, and recovered after partial repairs.
- Improved TLC cleanup and timeouts and retries after rate limits.
- Handled Claude Code safeguard refusals as policy blocks and reported per-invocation cost for resumed sessions.
- Fixed macOS compatibility issues.

See the [v1.5.0 release notes](docs/releases/v1.5.0.md) for the steps to switch from Specula.

## [1.2.0] - 2026-09-16

### Added

- Added persistent CI with `--ci-init`, `--ci-dir`, and `--incremental`, evolving an existing model and trace harness as the target source changes.
- Added `specula ci` and a GitHub Actions workflow template for push, pull request, merge queue, scheduled, and manual checks, including reuse of matching PR results after merge.
- Added `specula run --byom=PATH` for continuing Phase 2 onward from user-provided model, instrumentation, harness, or trace artifacts, with a final modification report for each target.
- Added BYOM support to CI initialization, reusing supplied verification assets through the standard workflow before publishing a persistent CI baseline.
- Added persistent unresolved findings for one-shot and CI runs, with `--findings-from=PATH` and `specula findings` for importing, inspecting, and reusing applicable prior results.
- Added native context compaction for incremental CI and tools for starting and waiting on TLC tasks.

### Changed

- Made CI outcomes reflect current confirmation results while retaining usable models for subsequent updates. Reports distinguish findings, validation evidence, and model-checking limits.
- Preserved pipeline logs across starts and resumes, with invocation timestamps and exit codes, and retained per-finding error history across retries.
- Refreshed the case-study snapshot and catalogs with new NVFlare, Temporal, CloudNativePG, vsr-rs, Nanvix, Solr Operator, and SlateDB records, plus updated CometBFT reproduction evidence and libspdm classifications.

### Fixed

- Preserved nested repository contents when creating confirmation worktree snapshots.
- Corrected review-agent routing when resuming runs.
- Kept Codex TLC waits outside Code Mode to preserve pending tool responses.
- Aligned new incremental runs with the standard retry defaults and rejected unsupported incremental options before starting work.

See the [v1.2.0 release notes](docs/releases/v1.2.0.md) for upgrade instructions and CI requirements.

## [1.1.0] - 2026-08-13

### Added

- Added exact-session resume for unfinished agent conversations across supported adapters. `specula run --run-id` returns to the interrupted work, while `--fresh-context` explicitly starts with a new agent context.
- Added per-target `.specula-output/summary.md` reports with run status, findings, evidence limits, report links, timing, token usage, estimated cost, and configured resource limits.
- Added optional `--guidance=PATH` input for target-specific modeling priorities, with a reusable template and completed example carried through code analysis and specification generation.

### Changed

- Made `--keep-original` snapshots honor project ignore rules and produce reviewable Git patches without embedding binary or trace payloads.
- Kept resumed and incomplete summaries target-local and excluded stale or invalid findings from final results.

## [1.0.0] - 2026-08-01

### Added

- Linked the first public Specula paper from the README and added its BibTeX citation.
- Added a durable repair-confirmation checkpoint tied to the exact committed `findings.json`, allowing interrupted runs to finish the correct scoped result pass before resuming upstream phases.

### Changed

- Scoped repair-loop result handling to the findings in the current `findings.json` while retaining full trace validation and model checking for affected configurations.
- Preserved evidence from repaired findings by recording resolved `PENDING REPAIR` artifacts as `FALSE POSITIVE` without rerunning the finding agent.

### Fixed

- Corrected the bundled TLC wrapper so `-D` enables deadlock checking.
- Bound Codex usage accounting to the exact native root session and its descendants, including current cache-token fields, without guessing between concurrent sessions or failing successful runs when usage is unavailable.

See the [v1.0.0 release notes](https://github.com/specular-org/Specular/releases/tag/v1.0.0) for upgrade instructions and known limitations.

## [0.3.0] - 2026-07-26

### Added

- Added run-level and per-target human-readable output indexes that surface confirmation and severity reports first.
- Added `--keep-original` to run against a private copy of the target checkout and produce a Git-format `changes.patch` while leaving the original unchanged.
- Added JSON `--agent-config` routing for assigning different agents, models, and effort levels to individual phases.
- Added OpenCode and Pi adapters alongside Claude Code, Codex, and Copilot CLI.
- Added run-wide TLC memory and optional worker budgets, with pre-launch rejection when a run would exceed its configured resources.
- Added configurable recovery for provider policy blocks and transient capacity, transport, and 5xx failures, including exact native-session resume where supported.

### Changed

- Renamed `--skip-validation` to `--skip-validate`; the old spelling is no longer accepted.
- Moved final reports from `.specula-output/spec/confirmed-bugs.md` and `.specula-output/spec/bug-severity.md` to `.specula-output/confirmed-bugs.md` and `.specula-output/bug-severity.md`.
- Replaced the modeling term **Bug Family** with **Scenario**. Findings schema version 2 uses `scenario`, and the bug-tracker helper uses `--scenario`.
- Limited setup prompts to agent CLIs available on `PATH` and expanded `~` in artifact paths.

### Fixed

- Hardened confirmation and repair handoffs, preserved still-valid invariant coverage during repairs, and recovered stale confirmation worktrees through fresh isolated paths.

See the [v0.3.0 release notes](https://github.com/specular-org/Specular/releases/tag/v0.3.0) for migration details, resource requirements, and known limitations.

## [0.2.0] - 2026-07-14

### Added

- Added the unified `specula` CLI for full runs, individual phases, batch execution, reviews, and setup.
- Added isolated, resumable runs under `runs/<run-id>/`, including summaries and audit metadata.
- Added streamed agent activity, file-change monitoring, structured activity logs, and visible failures when required deliverables are missing.
- Added a consistent `--model` and `--effort` interface for Claude Code, Codex, and Copilot CLI.
- Added composable skill installation, generated Codex plugin support, and automated Copilot MCP setup.
- Added an optional macOS and Linux sandbox for restricting workspace writes by agent processes and their children.
- Expanded the modeling workflow with distributed- and concurrent-system examples, specification-fidelity checks, fault-scenario guidance, and practical TLC guidance.

### Changed

- Made isolated output the default; `--no-isolate` retains the legacy output layout.
- Made parallel per-finding confirmation the default; `--legacy-confirm` retains the v0.1 confirmation flow.
- Moved core orchestration into tested Python components and added lint, type-checking, unit-test, and CLI dry-run CI gates.

### Removed

- Stopped shipping the internal `bug_recording` skill to users.

See the [v0.2.0 release notes](https://github.com/specular-org/Specular/releases/tag/v0.2.0) for installation instructions and known limitations.

## [0.1.0] - 2026-03-29

### Added

- Published the initial Specula skill-based workflow for code analysis, TLA+ specification generation, trace-harness generation, trace validation, model checking, and bug confirmation.
- Added interactive and scripted workflows for applying Specula to a target codebase.
- Added initial support for Claude Code, Codex, and Copilot CLI.
- Added the trace-debugger MCP tooling and curated methodology for validating model fidelity before interpreting model-checking results.

[Unreleased]: https://github.com/specular-org/Specular/compare/v1.7.1...HEAD
[1.7.1]: https://github.com/specular-org/Specular/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/specular-org/Specular/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/specular-org/Specular/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/specular-org/Specular/compare/v1.2.0...v1.5.0
[1.2.0]: https://github.com/specular-org/Specular/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/specular-org/Specular/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/specular-org/Specular/compare/v0.3.0...v1.0.0
[0.3.0]: https://github.com/specular-org/Specular/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/specular-org/Specular/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/specular-org/Specular/tree/v0.1.0
