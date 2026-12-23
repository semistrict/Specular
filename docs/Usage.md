# Usage Guide

## Getting Started

### Supported platforms

- **Linux:** supported directly.
- **macOS:** supported. Agents need GNU `timeout`; install it with `brew install coreutils`.
- **Windows:** use [WSL2](https://learn.microsoft.com/windows/wsl/install), and install the prerequisites, the agent CLI and Specular inside it. The target repository must be accessible from WSL2. Native Windows terminals are not supported.

### Requirements

`specular setup` does not install these; install them separately as needed.

| Dependency | Used for |
|---|---|
| [uv](https://docs.astral.sh/uv/) or pipx (optional) | Installing the CLI in a separate environment |
| Python 3.10+ with `pip` and `venv` | CLI, launchers, MCP tool environments |
| JDK 21+ and Maven | TLC, SANY, and building the CFA tool |
| Git and Bash | Source/history analysis, worktrees, and launch scripts |
| Standard POSIX utilities (`tee`, `tail`, `du`, and others) | Logging and process coordination |
| GitHub CLI (`gh`) | Issue and repository research |
| Claude Code, Codex, GitHub Copilot CLI, Cursor CLI, Kiro CLI, OpenCode, Pi, or Antigravity CLI | Agent execution |
| Target language toolchain and test dependencies | Harness generation and bug reproduction |

The first setup needs network access to GitHub, PyPI, and Maven Central; agent runs need access to the agent's provider.

Use a strong reasoning LLM at high effort: the agent does the code analysis and the reasoning about counterexamples. Harness generation builds and instruments the target, so check that the target builds normally before a full run.

Some providers block bug reproduction in the `confirm` step as a cybersecurity risk. If yours does, run `confirm` on an LLM that allows it through a [hybrid agent configuration](#hybrid-agent-configuration).

Model checking can take a lot of memory and disk; see [TLC Resources](#tlc-resources).

### Install

```bash
pipx install specular-cli
specular --version
specular setup
```

You can also use `uv tool install specular-cli`, or `python -m pip install specular-cli` in a virtual environment.
To use unreleased changes, install from a checkout instead:

```bash
git clone https://github.com/specular-org/Specular.git
pipx install ./Specular
```

Installation does not run setup, download Java tools, or change agent profiles.

Setup checks the prerequisites and shows the tool directory, local project directory, and detected agent commands.
In a terminal, press Enter to cancel without changes. Enter `y` to continue.
If a script supplies answers through standard input, the first answer still applies to the first agent.

On the first install, setup downloads two TLA+ JARs, builds the analyzer, and creates five Python tool environments.
It tests the JARs together on a small model. It reuses compatible tools on later runs.
It asks which [agents](agents/README.md) to configure. For local skills, start setup in the trusted project directory.
Some agents register MCP servers for the whole profile even with local skills.
Private source copies and confirmation worktrees omit untracked skill links created by this installation.
Keep those links out of Git. Specular never removes them from your project.
The summary lists configured agents and incomplete integrations. It does not check your agent login.
If a selected integration fails, setup continues with the other agents and returns status `3`.
If a server is registered from a Specular checkout, setup shows its old and new locations and asks in a terminal whether to update it.
Specular keeps conflicting entries. Check which project owns the entry before you change it.
Then run `specular setup` again.

For Claude Code, setup shows the profile, configuration file, and a command to inspect the server.
Use that command to check the profile that Specular uses.
If `claude mcp list` shows different servers, you do not need to copy them between profiles for Specular runs.

Copilot context compaction needs Python 3.11 or later.

For development, use `python -m pip install -e .` or `uv tool install -e .`.
Editable installs and the `./specular` launcher use the checkout for tools, local skills, and output.
Keep the checkout in place. If you used an earlier editable install, remove that tool environment before you switch.
Use `uv tool list` or `python -m pip show specular` to identify it first.
After you switch, run `specular setup` in a terminal; it offers to update the MCP servers registered from the checkout.

### Tool and data directories

The installed CLI stores runs, logs, case studies, and tools under `~/.specular`.
The tool directory is `runtime/<install-id>`. The installation path determines the ID, not the CLI version.
Two separate installations have separate tools. An upgrade in the same location reuses the directory.
The checkout launcher and editable installs use the same checks but keep their files in the checkout.

To change the installed CLI's data directory, set `SPECULAR_HOME` to an absolute path before setup.

```bash
export SPECULAR_HOME="/mnt/data/my-specular"
specular setup
```

Use the same setting for future commands. Changing it does not move existing files.
It does not change agent profiles, credentials, sandbox settings, or an explicit run or CI directory.

Java uses `:` to separate classpath entries on Linux and macOS. Avoid this character in the tool directory.
If Java reports `Error decoding percent encoded characters`, try a simpler directory name on the same volume.
Then run `specular setup` to prepare the tools and update your agent integrations.

### Upgrades and repairs

Finish active runs before you change the CLI installation.
To upgrade, use `pipx upgrade specular-cli`, `uv tool upgrade specular-cli`, or `python -m pip install --upgrade specular-cli` with the original installer.

| Command | What it does |
|---|---|
| `specular setup --check` | Tests the tools and checks known agent settings without installing or changing them. |
| `specular setup --tools-only` | Installs or repairs tools without questions. It does not change agent profiles or skills. |
| `specular setup` | Checks and repairs the tools. It also lets you select agents and update their configuration. |

Run the check from the project where you installed local skills.
The check reports disabled Codex skills and servers. Specular does not enable them automatically.
If a skill blocks a launch, correct the setting and retry with the same `--run-id`.
Specular uses the original launch directory, even if you run the command elsewhere.
Status `0` means the requested checks passed. On a new profile, this can mean only the tools are ready.
Status `1` indicates a tool problem. Status `3` indicates a problem with a selected integration, such as a stale server path.
Status `2` indicates invalid arguments. Status `130` indicates an interruption.
If you use `--tools-only`, Specular does not install skills or register agent servers.
Codex can read the bundled skills without registration. This does not configure the MCP servers.
The check does not contact an AI provider or verify agent logins.
If you used a version-specific tool directory, run regular setup to update old server paths.
Setup keeps old directories. Check all agent profiles before you remove any old tools.

Before a run, Specular checks the selected agents and the tools that the requested phases need.
For example, code analysis alone does not require TLC. A full run does.
If tools need repair, an interactive run asks for permission. If you agree, it repairs the tools and continues.
In CI or with redirected input, the command stops before the agent starts. Run `specular setup --tools-only` and retry.
If a run uses the tools, wait for it to finish before you start setup.

The CLI version alone does not prevent a resume. The saved run and agent session must still be compatible.
Tool repair does not rewrite saved runs or convert old session formats.

### Removal

To remove the CLI, use `pipx uninstall specular-cli`, `uv tool uninstall specular-cli`, or `python -m pip uninstall specular-cli`, matching how you installed it.
The uninstaller leaves run data, tools, agent configuration, and skill links in place.
Remove obsolete registrations and links in the agent before you remove its tool directory.
Keep `~/.specular/runs` and your CI directories if you need the results.

### Optional sandbox dependencies

The agent sandbox is off by default, and normal runs do not need it. `specular setup` does not install its dependencies.

To use it with Claude Code, Codex, Cursor CLI, Antigravity CLI, GitHub Copilot CLI, or OpenCode, install Node.js 20.11+ and SRT:

```bash
npm install -g @anthropic-ai/sandbox-runtime
```

On Linux and WSL2, also install `bubblewrap` (the `bwrap` executable), `socat` and `ripgrep`, and enable unprivileged user namespaces. macOS uses its built-in Seatbelt sandbox instead.

Enable it per run with `SPECULAR_SANDBOX=on`, and allow writes to the target checkout and its build caches:

```bash
export SPECULAR_SANDBOX=on
export SPECULAR_SANDBOX_EXTRA_WRITE="/path/to/source:$HOME/.cache"
specular run --artifact=/path/to/source "name|owner/repository|language|reference"
```

The sandbox is a guardrail, not a security boundary: its default policy restricts writes but leaves reads and network access open. Kiro CLI does not run in it; it prints a warning and runs without it. The first sandboxed run copies the default policy to `~/.specular/sandbox.json` unless a policy already exists there or in `.specular/sandbox.json` in the launch directory. Read the [sandbox guide](../scripts/launch/sandbox/README.md) before enabling it or tightening the policy.

### First run

From the Specular checkout, point Specular at the source repository to analyze:

```bash
specular run \
  --artifact=/absolute/path/to/source \
  "name|github-owner/repository|language|reference"
```

For example:

```bash
specular run \
  --artifact=/work/cometbft \
  "cometbft|cometbft/cometbft|Go|Tendermint BFT"
```

Quote the target descriptor, because `|` is special in the shell. Its fields are the output name, the GitHub repository, the primary language, and the reference algorithm or design document.

By default Specular works in the `--artifact` checkout itself, and harness generation and bug reproduction may modify it. Add `--keep-original` to work on a private copy instead; see [Output Structure](#output-structure).

Guidance is optional; without it, Specular chooses the modeling scope itself. For a more consistent scope across runs, focused on your most important modules and scenarios, start from the [modeling guidance template](./modeling-guidance-template.md) (see the [completed SONiC linkmgrd example](./modeling-guidance-example.md)) and pass your file to a single-target run:

```bash
specular run \
  --artifact=/work/cometbft \
  --guidance=/absolute/path/to/cometbft-guidance.md \
  "cometbft|cometbft/cometbft|Go|Tendermint BFT"
```

Select an agent, LLM, and reasoning effort when needed:

```bash
specular run \
  --agent=codex \
  --model=MODEL_NAME \
  --effort=high \
  --artifact=/absolute/path/to/source \
  "name|owner/repository|language|reference"
```

[Agents](agents/README.md) lists the `--agent` value of each supported agent; each agent's page says how to list its `--model` and `--effort` values.

## Add Specular to CI

Specular keeps a TLA+ model and harness that evolve with your code in a persistent CI directory. Choose a directory outside the source checkout, and use it for initialization and every later check.

### Initialize once

Initialization runs the full Specular workflow on the current source. `--guidance` is optional:

```bash
specular run --ci-init --ci-dir=/work/project-ci \
  --artifact=/work/project --guidance=/work/project-guidance.md \
  "name|owner/repository|language|reference"
```

For a long-lived baseline, we recommend initializing from source as above. To start from an existing model or verification assets instead, add [BYOM](#bring-your-own-model-byom):

```bash
specular run --ci-init --ci-dir=/work/project-ci \
  --byom=/work/existing-model-or-assets --artifact=/work/project \
  --guidance=/work/project-guidance.md \
  "name|owner/repository|language|reference"
```

The agent adapts and completes the supplied assets, keeping the model's scope unless your guidance asks to expand it, and reports what it changed in `byom-modification-report.md`. Keep the BYOM files unchanged until initialization and any resume finish. CI initialization supports one target.

### Check updates

For each update, check out the target commit in the source repository and run:

```bash
specular run --incremental --ci-dir=/work/project-ci
```

Specular takes the source changes since the current model's version and runs an agent that updates the existing model and harness for them; new findings from model checking and code review are confirmed as in a normal run. The repository path and guidance are reused. Use `--agent`, `--model`, and `--effort` to select the agent, or a [hybrid agent configuration](#hybrid-agent-configuration) to use a separate agent for confirmation. See `specular run --incremental --help` for the options.

A completed run updates `current/model/` in the CI directory. Reports, diffs, and logs are saved under `runs/<run-id>/`.

The check exits with `2` when the confirmation results contain `REPRODUCED` or `ENV_LIMITED` bugs, whether or not the update introduced them. A remaining `PENDING REPAIR` also fails the check; `NEEDS MORE INFO` and `DEFERRED` do not. `MASKED` findings print a warning and exit `0`, as do checks without findings. An unfinished check exits nonzero. `ci-report.md` and `ci-verdict.json` hold the result and its evidence; initialization derives the same verdict from the full confirmation record.

For automation, each run records its outcome in `runs/<run-id>/ci-result.json`: `"complete": true` with the verdict, or `"complete": false` with the exit code, a `failure` category, and `resume`, the command that resumes the run (`null` when it cannot be resumed):

| `failure` | Meaning |
|---|---|
| `provider` | The agent's provider stopped the run after its retry budget; `reason` is `rate_limit`, `temporary`, `credentials`, or `policy`. |
| `interrupted` | The run received SIGINT, SIGTERM, or SIGHUP. |
| `incomplete` | The workflow did not produce an accepted result, but its conversation or post-confirmation work can be resumed. |
| `error` | Specular stopped on an error and the run cannot be resumed; fix it and start a new run. |

None of these categories is a finding about the checked source. Both completed and unfinished results include `usage`: the run's runtime, tokens, and estimated cost, with `null` for values that were not measured.

### Resume an interrupted run

An unfinished run leaves the current model unchanged. Resume its agent conversation with:

```bash
specular run --ci-dir=/work/project-ci --run-id=<run-id>
```

This also resumes BYOM initialization, without repeating `--ci-init` or `--byom`. Persistent CI does not support `--fresh-context`; to start over, rerun the initialization or incremental command without `--run-id`. Run one check at a time per CI directory.

### Run automatically with GitHub Actions

Install Specular, the agent, and the project's build dependencies on a dedicated Linux runner labeled `specular`, under the account that will run the checks, and initialize the CI directory under that same account.

Copy the [workflow template](../examples/ci/specular-ci.yml) to `.github/workflows/specular-ci.yml` in your project. Set the repository variables `SPECULAR_CI_DIR` and `SPECULAR_MODEL`, and optionally `SPECULAR_AGENT` and `SPECULAR_EFFORT`. Edit the branch filters to suit your repository; each independently evolving branch needs its own CI directory.

- A push checks all changes since the last completed model version in one check; intermediate commits are not checked separately.
- A same-repository PR checks the merged code without changing the branch's model. After the merge, including squash and rebase merges, a matching result is reused without running the agent again. PRs from forks do not run automatically on the runner.
- Manual runs are available in the Actions tab. To run on a schedule, uncomment `schedule`; `SPECULAR_CI_BRANCH` selects a non-default branch. Change `SPECULAR_CI_ENVIRONMENT` when you change the runner's toolchain or configuration, so earlier results are not reused.

The Actions summary lists each revision's outcome, runtime, and estimated cost, with the reports to download; working files stay in the CI directory. A failed check is not rerun automatically. If the summary shows a resume command, select **Run workflow**, enter the **Specular run** ID from the summary in **Resume run ID**, leave **revision** empty and **force** off, and use the same branch, CI directory, and runner account. If the branch baseline has moved on or the run cannot resume, the job stops without starting a fresh check.

## Bring Your Own Model (BYOM)

Use `--byom` when you already have a TLA+ model or other verification assets:

```bash
specular run \
  --byom=/absolute/path/to/model-or-assets \
  --artifact=/absolute/path/to/source \
  "name|owner/repository|language|reference"
```

The path may be one model file or a directory with any combination of models, configs, TraceSpec files, instrumentation, harnesses, traces, and replay instructions. Clearly describe in your prompt what the BYOM path provides and how those artifacts should be used. In a multi-target run, every target gets the same path and selects its own assets.

BYOM skips code analysis. The agents reuse what the assets cover and fill in what is missing or incompatible; the usual validation, confirmation, and classification follow. Specular does not modify the original path. At the end, `byom-modification-report.md` lists what was reused, modified, or added, and why.

BYOM cannot be combined with `--no-isolate` or any `--skip-*` option. Keep the original files unchanged until the run and any resume finish. For persistent CI, use [BYOM initialization](#initialize-once).

## Reuse unresolved findings

To carry unresolved findings into a new single-target run, pass the previous target's output directory:

```bash
specular run mysys --artifact=/path/to/source \
  --findings-from=/path/to/previous-run/mysys/.specular-output
```

A prior finding's evidence is reused only after checking that it still describes the same issue and that its assumptions still apply. Fixed findings and false positives are not carried over. Persistent CI does this automatically. Use `specular findings --help` to look up stored findings.

## Confirm bugs during code analysis

Use `--confirm-first` to reproduce the bug candidates from code analysis right away, before any model is built:

```bash
specular run --confirm-first=only --artifact=/path/to/source \
  "name|owner/repository|language|reference"
```

- `only` confirms these candidates, classifies the results, and stops.
- `continue` confirms them first and then runs the full workflow. A model-checking finding that repeats an already confirmed bug reuses its verdict, and the pipeline summary shows how many model-checking findings were new.

The early results are kept in `confirm-first/` in the target's output.

## Hybrid agent configuration

Use an agent configuration file to select different agents or LLMs for different pipeline phases:

```bash
specular run --agent-config=/abs/path/hybrid-agents.json ...
```

```json
{
  "version": 1,
  "default_profile": "reasoning",
  "profiles": {
    "reasoning": {
      "agent": "claude-code",
      "model": "fable",
      "effort": "max"
    },
    "reproduction": {
      "agent": "codex",
      "model": "gpt-6.1-sol",
      "effort": "ultra"
    }
  },
  "phases": {
    "confirm": "reproduction"
  }
}
```

Phase keys are `analyze`, `specgen`, `harness`, `validate`, `confirm`, `repair`, `classify`, and `review`. Unmapped phases use `default_profile`; `repair` follows `validate`, and reviews follow the phase they review, unless mapped explicitly. With `--orchestration=single-session`, `main` selects the profile of the single session that runs Phases 1-3. With `--incremental`, `default_profile` selects the main agent and `phases.confirm` optionally selects the confirmation agent; other phases cannot be mapped.

`--agent-config` cannot be combined with `--agent`, `--model`, or `--effort`. A profile without `model` or `effort` takes `SPECULAR_MODEL` or `SPECULAR_EFFORT` when they are set; when the profiles use more than one agent, give every profile its own `model` and `effort`.

To run a `codex` profile on another provider's LLM, see [Use other model providers with Codex](codex-model-providers.md).

### Models tested by the Specular team

> [!WARNING]
> For your first run, choose a combination from **Reliable in our testing** and use high reasoning effort.
> Weaker models can miss bugs.

We have tested the following agent and model combinations. These observations summarize our own runs and are not guarantees for every target or configuration.

- **Reliable in our testing:** Claude Code with Claude Opus 5.5 or Fable 5.2, and Codex with GPT-6-Astra or GPT-6.1-Sol. These combinations reliably completed the full Specular workflow, followed instructions consistently throughout, and produced almost no false positives in our runs.
- **Completed the workflow, but requires additional review:** Claude Code with GLM-5.4 completed the full workflow and followed instructions, but produced more hallucinations and occasionally a small number of false positives.
- **Use with debate and careful review:** Claude Code with Kimi 2.7 or DeepSeek V4 produced substantially more hallucinations. Kimi 2.7 sometimes failed to complete tasks—for example, its repair process did not converge. DeepSeek V4 sometimes reported successful reproductions that were not supported by the generated tests or evidence. When using either model, enable `--confirm-debate` and review the confirmation evidence carefully.

## Agents and Authentication

Specular supports Claude Code (the default), Codex, GitHub Copilot CLI, Cursor CLI, Kiro CLI, OpenCode, Pi and Antigravity CLI. Select one with `--agent`, or per phase in a [hybrid agent configuration](#hybrid-agent-configuration). [Agents](agents/README.md) compares the agents and links a page for each one with its installation, login, `--model` and `--effort` values, and other details.

Specular runs the installed agent CLI with its existing credentials, so log in before starting a run. Claude Code runs default to maximum reasoning effort.

When a provider policy interrupts an agent, Specular recovers up to `--policy-retries=N` times (default `40`; `0` disables it): it continues the same session, then compacts it, then starts a fresh conversation that keeps the workspace files. After a temporary provider or network failure, it resumes the same session up to `--transient-resumes=N` times (default `20`). Rate limits are retried automatically without using the policy budget. The run summary reports the recoveries.

## Output Structure

For a regular install, the paths below start at `SPECULAR_HOME` (default: `~/.specular/`). For an editable install, they start at the checkout.
The same rule applies to `logs/` and `case-studies/`. An explicit CI directory stays at the path you specify.

```text
runs/<run-id>/
├── index.md
├── run.json
├── tlc-resources.json
├── pipeline.log
├── pipeline-summary.md
└── <name>/
    ├── .specular-output/
    │   ├── index.md
    │   ├── summary.md       # Per-target results and resource usage
    │   └── ...             # Existing phase outputs stay in place
    ├── source/          # --keep-original only
    └── changes.patch   # --keep-original only
```

Open `runs/latest/index.md` to select a target. Its `.specular-output/` directory contains three main reports.

| Report | What to look for |
|---|---|
| `summary.md` | Start here. Reproduced bugs are grouped by prior reports and sorted by severity, then likelihood, within each group. Check the conditions and validation limits before applying a result. |
| `confirmed-bugs.md` | Compare confirmed bugs by severity, likelihood and impact. Follow a bug number for the trigger, root cause, evidence and suggested fix. |
| `index.md` | Find models, validation records, per-finding tests, investigations, logs and discussions. |

Bug numbers match across reports for the same target and run. Select a method in **Reproduction** to open the corresponding test when available. The details retain the observed trial counts. “Reproduced” means the method was not recorded. “Newly identified” reflects the prior reports Specular could find. A bug fixed upstream can still affect the tested revision.

Severity says how bad a bug is. Likelihood says how easily a user can hit it. `High` means normal use can hit it. `Medium` needs something more, such as an optional feature or a narrow race. `Low` needs an unusual combination, such as a rare setup, or several events that must also hit a narrow race. Likelihood is a judgment from the evidence, not a measured probability. Only reproduced bugs have one, and incremental CI reports show severity only.

With `--skip-classification`, Specular produces no new ratings. A change to the confirmation results invalidates previous ratings. See `pipeline-summary.md` in the run directory for stage status.

`--keep-original` runs every phase on a private copy of the `--artifact` checkout and writes the source changes to `changes.patch`. It needs roughly one extra copy of the checkout and its Git history, and rejects layouts such as submodules, nested repositories, and linked worktrees. Without the sandbox, it does not prevent a command from deliberately writing to the original path.

`--no-isolate` selects the legacy layout, which writes to `.specular-output/` in the current directory, or `<name>/.specular-output/` for several targets. It cannot be combined with `--keep-original`.

## TLC Resources

TLC can use substantial memory and temporary disk space. The bundled `scripts/tlc/run_model_check.sh` stores states under `TMPDIR` (or `/tmp`); set `TLC_STATE_DIR` to a larger or faster file system when needed.

All TLC processes of a run share one memory budget: by default, 80% of the memory available when the first TLC starts. A TLC launch that would exceed the remaining budget is rejected before Java starts. To divide a machine among several runs, set the budget explicitly:

```bash
specular run --tlc-memory-limit=64G ...
```

The budget covers TLC heap and direct memory only, so leave headroom for the OS and other JVM memory. For an individual phase or an interactive agent session, use `SPECULAR_TLC_MEMORY_LIMIT=64G`. TLC workers are not limited by default; `--tlc-worker-limit=N` sets a total for the run.

### Manyan

[Manyan](https://github.com/soasme/manyan) is a native TLA+ model checker. Specular installs it as a dependency, so there is nothing more to set up:

```bash
specular run mysys --artifact=/path/to/repo --checker=manyan
```

To use another build, put `manyan` in `lib/` under the [tool directory](#tool-and-data-directories). Specular checks `lib/` first, then its own Python environment, then `PATH`.

The run uses `manyan` for model checks and simulation, including those launched through the TLC task tools. Resuming a run keeps its checker. Start a new run to switch checkers. Implementation trace validation still uses TLC. If Manyan is missing or rejects a check, Specular reports the error without switching engines.

`-m` and `-M` reserve their sum against the shared budget (1G each by default). They do not cap native memory use, so increase the reservation for larger models before running checks concurrently. Checkpoints default to off, and `-C` cannot be combined with checkpointing (`-k 0`). The `-A` flag requires TLC. Specular passes `-allow-io` and the CommunityModules jar to Manyan, as it does to TLC.

### Apalache

[Apalache](https://apalache-mc.org/docs/apalache/running.html) uses a solver to check executions up to a fixed number of steps. Install the [distribution](https://github.com/apalache-mc/apalache/releases) and put its `bin/` directory on `PATH` (tested with 0.63.0 and Java 21). The spec must pass Apalache’s [type checker](https://apalache-mc.org/docs/apalache/typechecker-snowcat.html).

```bash
specular run mysys --artifact=/path/to/repo --checker=apalache-mc
```

Each model check uses `apalache-mc check` with the selected TLC configuration. The default bound is 10 steps. To change it, pass `-d N` with a positive integer to the model checking tool or `scripts/tlc/run_model_check.sh`. A successful check covers only that bound. Exit 12 means Apalache found a counterexample. The log lists the output directory under `<log>.apalache/`, including [ITF traces](https://apalache-mc.org/docs/adr/015adr-trace.html) on violations.

Use `-w auto` or `-w 1` for one solver and `-D` to check deadlocks. The `-m` heap limit and `-M` off-heap reservation default to 1 GiB each. Solver memory can exceed the reservation. Simulation, checkpoints, continuation, action composition and TLC JSON output are unsupported.

Specular disables local `.apalache.json` overrides and rejects TLC configurations with `CONSTRAINT`, `ACTION_CONSTRAINT`, `SYMMETRY`, `VIEW`, `ALIAS` or `POSTCONDITION`, which Apalache 0.63 ignores, and with `PROPERTY`, because Apalache ignores fairness. Apalache reads a name that starts with one of these keywords, such as `VIEW_SAFE`, as the keyword, so rename such definitions. Use TLC when a check depends on these directives. Implementation trace validation still uses TLC.

### WarpSpec

TLC is the default. [WarpSpec](https://github.com/praveenperera/warpspec) is an experimental backend for model checking and simulation (tested with 0.4.0). Put the `warpspec` executable on `PATH` or in `lib/` under the [tool directory](#tool-and-data-directories) shown by `specular setup --check`. A checkout uses its own `lib/`. Specular checks `lib/` first.

```bash
specular run mysys --artifact=/path/to/repo --checker=warpspec
```

The run uses `warpspec tlc` for model checks, including those launched through the TLC task tools. Resuming a run keeps its checker. Start a new run to switch checkers. Implementation trace validation still uses TLC. If WarpSpec is missing or rejects a check, Specular reports the error without switching engines.

`run.json` records the checker and its initial version. If the checker version changes before a CI run resumes, the run can finish but CI will not reuse the result.

For WarpSpec, `-m` and `-M` reserve their sum against the shared budget (1G each by default). They do not cap native memory use. Increase the reservation for larger models before running checks concurrently. Checkpoints default to off. The `-A` flag requires TLC.

With `-C`, inspect the log even after a successful exit. WarpSpec can report one representative trace for many violations of the same invariant. Omit `-C` when requesting a JSON counterexample (`-j`), simulation (`-S`), or checkpointing.

### Statehound

[Statehound](https://github.com/allthingssecurity/statehound) is an experimental backend for model checking and simulation. Install Statehound 0.4.2 or later and its `everystate` engine on `PATH` or together in `lib/` under the [tool directory](#tool-and-data-directories). Specular looks for `everystate` beside `statehound` first, then on `PATH`. Set `STATEHOUND_EVERYSTATE` to select a different executable.

```bash
specular run mysys --artifact=/path/to/repo --checker=statehound
```

Resuming a run keeps its checker. Implementation trace validation still uses TLC. Specular disables Statehound's local result cache. CI uses the engine SHA-256 recorded in `run.json` to distinguish builds that report the same version.

Statehound can run guided searches (hunters) alongside the exhaustive search. Each hunter counts as one worker. Set `STATEHOUND_HUNTERS` to choose the count or `0` to disable hunters.

- `-w auto` reserves one worker per CPU, including up to two hunters by default. Specular reduces the hunter count as needed to leave at least one worker for exhaustive search, even if you set the count explicitly.
- `-w N` reserves N search workers plus the hunters. By default, `-w 1` reserves two workers in total and `-w 4` reserves six.
- JSON traces (`-j`) and simulation (`-S`) use only search workers.

`-m` and `-M` reserve their sum against the shared budget (1G each by default). They do not cap native memory use. Omit `-C` and `-A` and leave checkpoints off (`-k 0`).

### IronTLA

[IronTLA](https://github.com/miolini/irontla) is an experimental native backend for model checking and simulation. Install `irontla` on `PATH` or in `lib/` under the [tool directory](#tool-and-data-directories). From a Specular checkout or the tool directory, the installer verifies the release checksum and runs a version check before replacing the executable.

```bash
./scripts/tlc/install_irontla.sh --version v1.0.8
specular run mysys --artifact=/path/to/repo --checker=irontla
```

Omit `--version` for the latest release. Set `SPECULAR_IRONTLA_BIN` to use a specific executable. The run and its TLC task tools use the same binary. Implementation trace validation still uses TLC.

**Use TLC to check invariants at constraint boundaries.** IronTLA 1.0.8 skips successors excluded by `CONSTRAINT` or `ACTION_CONSTRAINT` before it checks invariants. TLC checks those successors before it stops exploring that path. An IronTLA run can therefore pass while TLC reports a violation.

IronTLA selects CPU or GPU automatically. Set `SPECULAR_IRONTLA_GPU=off` for CPU only or `on` to require a GPU. Use CPU mode for simulation (`-S`), continuation (`-C`) and depth limits (`-d`). `SPECULAR_IRONTLA_FLAGS` accepts space-separated tuning options `--compact`, `--fp128`, `--no-dense-bitmap`, `--aot-cpu` and `--no-aot`.

Use TLC for JSON counterexamples (`-j`), simulation files (`-f`), periodic checkpoints (`-k` other than 0) or action composition (`-A`). Memory settings `-m` and `-M` reserve their sum against the shared budget (1G each by default). They do not cap native memory use.

### Checking counterexamples with TLC

When another checker reports an invariant violation (exit 12), Specular uses TLC’s Java API to check the reported initial state, each transition and the named invariant at the last state. TLC checks the state constraint before the action constraint. A false constraint stops further exploration but still allows an invariant violation on the last state. If a constraint fails to evaluate, the trace is unconfirmed.

Successful checks are silent. If a step fails or TLC cannot verify the path, the log shows `TLC replay: unconfirmed` with a reason. `wait_tlc` returns the same message in `replay_warning`. The original exit code stays 12. A warning means the path needs review. For example, `ALIAS` can hide state values, so Specular marks these traces as unconfirmed.

Specular reads TLC-style printed states by default. A temporary module preserves TLA+ values such as sets and functions. The original spec and configuration stay unchanged. Backends can set `REPLAY_FORMAT=json` to request a JSON trace as WarpSpec does, or `REPLAY_FORMAT=none` for unsupported formats. Specular checks the JSON against the typed states. Without printed values, only integer and Boolean JSON states are supported. JSON traces go to `<log>.trace.json` unless you specify a path with `-j`.

Replay uses one worker, a 256 MiB heap and 128 MiB of direct memory. It has up to 60 seconds within the remaining check budget. It skips TLC itself, clean runs, `-C` (multiple violations), deadlocks and liveness errors.

## Resuming a Run

Use a stable ID when a run may need to be resumed:

```bash
specular run \
  --run-id=my-run \
  --artifact=/path/to/source \
  "name|owner/repository|language|reference"
```

If an agent call is interrupted, attach to the same run. Specular restores omitted run settings, returns to the interrupted phase, and resumes the unfinished agent conversation:

```bash
specular run --run-id=my-run
```

A run created with `--guidance` reads the same file again on resume; you may edit it between invocations, but not switch to a different path. After the resumed phase finishes, later phases follow the skip options on the current command.

If the previous phase or agent is still running, for example after `specular` itself was stopped, Specular refuses the attach and lists the processes that still hold the run. Wait for them to finish or stop them before retrying.

Only unfinished conversations can be resumed. If resume state is unavailable, Specular stops instead of silently starting a new conversation. To keep the run's files but start with a fresh agent context, add `--fresh-context`. Without skip flags it restarts from code analysis, so skip the phases before the one you want:

```bash
specular run --run-id=my-run --fresh-context --skip-analysis --skip-specgen --skip-harness
```

## Individual Steps

Most users should run `specular run`, which executes every step in order. The commands below are for running or debugging one step at a time.

| Command | What it does | Required input | Main output |
|---|---|---|---|
| `analyze` | Launches an agent to inspect the source, mine Git history and issues, identify evidence-backed modeling Scenarios, and decide what should be modeled | Target source and the four-field target descriptor | `modeling-brief.md`, `analysis-report.md` |
| `specgen` | Converts the modeling brief into code-faithful TLA+ specifications | Source and `modeling-brief.md` | `spec/base.tla`, `spec/MC.tla`, `spec/Trace.tla`, configs, and `instrumentation-spec.md` |
| `harness` | Instruments the implementation and runs test scenarios to collect execution traces | Source and generated specifications | `harness/` and `traces/*.ndjson` |
| `validate` | Checks real traces against the specification, runs TLC, and investigates counterexamples | Source, specifications, harness, and traces | `spec/bug-report.md`, `spec/findings.json`, TLC output, and `spec/changelog.md` |
| `confirm` | Audits and reproduces each candidate bug against the real implementation | Source, modeling brief, and bug report | `confirmed-bugs.md`, reproduction tests, and any repair requests |
| `classify` | Assigns severity and likelihood and prepares the concise findings text used by the target summary | Full confirmation record | Ratings in `confirmed-bugs.md` and findings in `summary.md` |

For example, run only the code analysis with Codex:

```bash
specular analyze \
  --agent=codex \
  --artifact=/path/to/source \
  "name|owner/repository|language|reference"
```

Later steps take only the target `name`. Keep passing `--artifact` to `specgen`, `harness`, `validate`, and `confirm` so they can read the source; `classify` reads only the generated report and does not accept `--artifact`:

```bash
specular specgen --agent=codex --artifact=/path/to/source name
```

A single-target command uses `.specular-output/` in the current directory, and a multi-target command uses `<name>/.specular-output/`; when `SPECULAR_RUN_DIR` is set, every target uses `$SPECULAR_RUN_DIR/<name>/.specular-output/`.

Use `--check` to check a step's input paths without starting an agent. It does not validate file contents:

```bash
specular validate --check --artifact=/path/to/source name
```

When an agent finishes a step, the step fails if a file the next step needs is empty.

## CLI Reference

### `specular run`

Run the complete analysis-to-classification pipeline:

```bash
specular run [options] "name|owner/repository|language|reference"
```

| Option | Purpose |
|---|---|
| `--dry-run` | Print the step commands without starting agents; still creates the run's metadata and log |
| `--agent=NAME` | Select `claude-code`, `codex`, `copilot-cli`, `cursor-cli`, `kiro-cli`, `opencode`, `pi`, or `agy` |
| `--agent-config=PATH` | Select agent/LLM profiles by pipeline phase from a JSON file |
| `--checker=NAME` | Select the model checker for a run (default `tlc`). See `specular run --help` for the available choices |
| `--model=NAME` | Override the configured model |
| `--effort=LEVEL` | Override reasoning effort |
| `--artifact=PATH` | Set the target source checkout |
| `--byom=PATH` | Start from a user-provided model file or verification-assets directory and run Phase 2 onward |
| `--guidance=PATH` | Read optional modeling guidance for a single-target run |
| `--ci-init` | Run full single-target CI initialization and register an unverified baseline |
| `--ci-dir=PATH` | Store persistent CI state outside the source checkout |
| `--incremental` | Check source changes against the current CI model; see `specular run --incremental --help` |
| `--findings-from=PATH` | Import unresolved findings from a prior target output into a new single-target run |
| `--keep-original` | Run against a full private source copy and write `changes.patch` |
| `--tlc-memory-limit=SIZE` | Set the run's total TLC memory budget; default is 80% of available memory at the first TLC start |
| `--tlc-worker-limit=N` | Limit the run's total TLC workers; unlimited by default |
| `--max-parallel=N` | Set a hard concurrency limit. If omitted, ordinary steps run 1 target agent at a time and per-finding confirmation runs up to 4 Reproducer agents at a time |
| `--max-turns=N` | Set Copilot's autopilot continuation limit; ignored by other agents |
| `--policy-retries=N` | Set provider-policy recovery retries for each phase agent or confirmation turn (default `40`; `0` disables recovery) |
| `--transient-resumes=N` | Set session resumes after temporary provider or transport failures (default `20`; `0` disables recovery) |
| `--silence-timeout=MIN` | Stop an agent that prints nothing for `MIN` minutes and resume its session, at most 3 times, but not while a TLC task it started is running (default `70`; `0` disables; `--run-id` may change it) |
| `--phase-time-limit=PHASE=MIN,...` | Stop the run when a phase has run for `MIN` minutes, for example `harness=120,validate=600`; phases left out have no limit. The time starts again each time the phase starts, such as for each repair round. It includes model checking and rate-limit waits during the phase, and all targets of the run share it. Phase names are those of the [hybrid agent configuration](#hybrid-agent-configuration), plus `incremental` for incremental CI; `validate` does not cover `repair`. With `--run-id`, a new value replaces all earlier limits |
| `--enable-reviews` | Enable reviews between steps |
| `--legacy-confirm` | Use one confirmation agent instead of per-finding agents |
| `--confirm-first=MODE` | Confirm the code-analysis bug candidates before modeling; see [Confirm bugs during code analysis](#confirm-bugs-during-code-analysis) |
| `--confirm-debate` | Add the adversarial confirmation debate in parallel Phase 4 mode |
| `--orchestration=MODE` | `phased` (default) runs one agent session per step; `single-session` (experimental) runs analysis through validation in one agent session per target and rejects options it does not support |
| `--skip-repair-loop` | Disable the confirmation back-edge repair loop |
| `--max-repair-rounds=N` | Set the global repair-loop round cap (default `10`; `0` means unlimited) |
| `--reconfirm-all` | After each repair, confirm every current violation again instead of only those the repair can have changed |
| `--skip-analysis`, `--skip-specgen`, `--skip-harness` | Reuse early-phase outputs |
| `--skip-validate`, `--skip-confirmation`, `--skip-classification` | Reuse later-phase outputs |
| `--run-id=ID` | Create or attach to an isolated run; attach resumes unfinished agent conversations |
| `--fresh-context` | With `--run-id`, abandon unfinished agent contexts and continue from retained files |
| `--no-isolate` | Use the legacy output layout described above |

The confirmation repair loop is on by default. `--max-repair-rounds=N` caps its rounds across the whole run, including resumes; requests still open at the cap are deferred. After a repair, Specular confirms again only the findings the repair can have changed, and a reproduced bug is never confirmed again.

When an interactive `specular run` has no `--guidance`, Specular asks before continuing. Non-interactive and batch runs print a warning and continue.

Use command-specific help for the authoritative option list:

```bash
specular run --help
specular validate --help
specular confirm --help
```

## Batch Runs

Create a tab-separated queue with one target per line and optional pipeline flags after a literal tab:

```text
alpha|owner/alpha|Go|Raft
beta|owner/beta|Rust|Concurrent queue<TAB>--agent=codex --effort=high
```

Run it with:

```bash
specular batch --queue /path/to/tasks.queue --workers 3
```

The scheduler clones missing repositories under `case-studies/` and gives every task its own isolated run. It sets `--run-id` and the isolation flags itself, so leave them out of the queue. See all options with `specular batch --help`.

## Progress and Logs

Each step prints agent activity as it runs and writes it to its log; set `SPECULAR_PROGRESS=off` to turn the live output off. During or after a run, start with the run-level `index.md` (for a legacy single-target run, `.specular-output/index.md`). `pipeline-summary.md` has the final status, and `pipeline.log` the details for troubleshooting; starting or resuming a run appends to it, and it is never rotated. `confirmed-bugs.md` holds the current confirmation results.

## Switching from Specula

Specular was formerly Specula. If you installed it under the old name, switch once:

1. Let runs in progress finish first. Runs started before the switch cannot be resumed afterwards.
2. Rename environment variables from `SPECULA_*` to `SPECULAR_*`, including GitHub Actions repository variables, and replace `specula ci` with `specular ci` in CI workflows. The updated [workflow template](../examples/ci/specular-ci.yml) runs on runners labeled `specular`. Specular stops and lists any old variable names it finds.
3. If you used the sandbox, move its policy file with `mkdir -p ~/.specular && mv ~/.specula/sandbox.json ~/.specular/` (likewise for a project-level `.specula/sandbox.json`). Sandboxed runs refuse to start until you do.
4. Update the checkout, replace the command, and refresh the agent integration:

   ```bash
   git pull
   uv tool uninstall specula && uv tool install -e .
   specular setup
   ```

   Setup also replaces the old Codex plugin. You can delete any leftover broken `specula-lite` skill link.

Existing CI directories keep working. Helper scripts that agents wrote into a CI model may still refer to `.specula-output` or `SPECULA_*`; the first incremental run after the switch updates them.
