<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="pics/logo.png">
    <img alt="specular" src="pics/logo.png" width=40%>
  </picture>
</p>

<h2 align="center">
Scaling formal specs for autonomous bug finding
</h2>

<p align="center">
  <a href="https://arxiv.org/abs/2607.25333">
    <img src="https://img.shields.io/badge/arXiv-2607.25333-b31b1b.svg" alt="arXiv: 2607.25333">
  </a>
  <a href="https://github.com/specular-org/Specular/actions/workflows/ci.yml">
    <img src="https://github.com/specular-org/Specular/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI">
  </a>
  <a href="https://github.com/specular-org/Specular/blob/main/LICENSE">
    <img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License: Apache 2.0">
  </a>
</p>

> **Cyberattack clearance.** Model providers may block bug replay as a cybersecurity risk. We recommend running bug replay (the `confirm` phase) on a model that does not block it, such as GLM-5.4, through a [hybrid configuration](docs/Usage.md#hybrid-agent-configuration). To replay bugs with the latest OpenAI or Anthropic models instead, apply for Trusted Access ([OpenAI](https://chatgpt.com/cyber), [Anthropic](https://portal.anthropic.com/programs/cvp)), or let Specular retry blocked agents with [`--policy-retries`](docs/Usage.md#agents-and-authentication).

> **Specula is now Specular.** To update an existing install, follow [Switching from Specula](docs/Usage.md#switching-from-specula).

Specular (formerly Specula) finds deep bugs in concurrent and distributed system code. 
It uses coding agents to write TLA+ specs of the target system, including invariants that capture the system's correctness properties and formal models that describe the system implementation. It then model-checks the specs and reproduces violations at the code level. Specular has been used to find deep bugs in many open-source projects.

We maintain [a list of bugs found by Specular](https://docs.google.com/spreadsheets/d/1AVXdKjNfD4952hZqyB-_wTdrzeTw0SD73f3F0zWJ0as). We would love to hear about your experience using Specular and the bugs you found. Contact us!

Browse the [case-study archive](https://github.com/specular-org/specular-case-studies) for reports, models, and reproduction evidence. The `case-studies` submodule pins the archive and its [system and run indexes](https://github.com/specular-org/specular-case-studies/blob/09be4e4a8dafc93cf18f8399073070ed66470fe8/catalog/README.md) for this checkout.

## Prerequisites

- Python 3.10+ with pip, and [pipx](https://pipx.pypa.io/) to install Specular
- Git and Bash
- Java 21+ with Maven
- GitHub CLI `gh`
- A [supported coding agent](./docs/agents/README.md) (Claude Code, Codex, GitHub Copilot CLI, Cursor CLI, Kiro CLI, OpenCode, Pi, or Antigravity CLI `agy`). Specular uses coding agents to read code, infer invariants, and reason about counterexamples. Please contribute [adapters](./scripts/launch/adapters) for new agents.
- **Machine:** We recommend at least 32 GB of RAM and 100 GB of free disk space; more RAM is preferable. See the [Usage Guide](./docs/Usage.md).

> **Windows:** run Specular inside [WSL2](https://learn.microsoft.com/windows/wsl/install). Native Windows (outside WSL2) is not supported yet.

## Recommended Coding Agents

> [!WARNING]
> **Use a strong model with high reasoning effort.** Weaker models can miss bugs or report false positives.
> See [how the models performed in our tests](docs/Usage.md#models-tested-by-the-specular-team).

We recommend using the following coding agents, which we actively test:
* Claude Code with Claude Opus 5.5 or Fable 5.2
* Codex with GPT-6-Astra or GPT-6.1-Sol

We have also tested Cursor CLI and GitHub Copilot CLI. Other strong coding agents may work, but we do not test them regularly during our development. We recently tested Claude Code with the latest GLM, Kimi, and DeepSeek models (see [Usage Guide](./docs/Usage.md)).

**For the latest OpenAI and Anthropic models**, apply for Trusted Access through [OpenAI](https://chatgpt.com/cyber) and [Anthropic](https://portal.anthropic.com/programs/cvp), respectively. Without the required access, providers may block bug-reproduction requests during confirmation. If you cannot obtain access, use [hybrid configuration](./docs/Usage.md#hybrid-agent-configuration) to select another agent or model for that phase.

## Setup

```bash
pipx install specular-cli
specular setup
```

If your shell cannot find `specular`, run `pipx ensurepath` and open a new terminal.
In a terminal, setup asks before it downloads and builds tools under `~/.specular/`.
For project-local skills, run setup from the project directory.
After an upgrade, use `specular setup --check` to check your tools and agent configuration.
To repair only the tools, run `specular setup --tools-only`. This does not configure your agent.
If setup returns status `3`, check the [agent configuration](docs/Usage.md#upgrades-and-repairs).
To use unreleased changes, clone the repository and run `pipx install ./Specular` instead.
See [installation and upgrades](docs/Usage.md#install) for pip, uv, and editable installs.

<details>
<summary>Manual Setup</summary>

You need to set up the Specular Agent Skills and MCP with your coding agent.

- Symlink [the Specular `skills` directory](https://github.com/specular-org/Specular/tree/main/skills) to the one read by your coding agent, e.g., `~/.claude/skills` or `.claude/skills` for Claude Code, `~/.agents/skills` or `.agents/skills` for Codex, `~/.agents/skills` or `.github/skills` for Copilot CLI, and `~/.cursor/skills` for Cursor CLI; each [agent's page](./docs/agents/README.md) says where `specular setup` puts them.
- Add the `trace_debugger`, `spec_analyzer`, and `inv_checking_tool` [MCP tools](https://github.com/specular-org/Specular/tree/main/tools/) to your agent config. Please [build the CFA tool](./tools/cfa) with Maven before adding `spec_analyzer`.

```bash
# for trace debugger MCP
cd tools/trace_debugger
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cd ../..  # return to the Specular repository root

# for Claude Code
claude mcp add --transport stdio --scope project \
    tracedebugger \
    --env "SPECULAR_ROOT=$PWD" -- \
    "$PWD/tools/trace_debugger/.venv/bin/python" \
    "$PWD/tools/trace_debugger/mcp_server.py"

# for Codex
codex mcp add tracedebugger \
	--env "SPECULAR_ROOT=$PWD" -- \
	"$PWD/tools/trace_debugger/.venv/bin/python" \
	"$PWD/tools/trace_debugger/mcp_server.py"

# for GitHub Copilot CLI 1.0.21+
copilot mcp add tracedebugger \
    --env "SPECULAR_ROOT=$PWD" -- \
    "$PWD/tools/trace_debugger/.venv/bin/python" \
    "$PWD/tools/trace_debugger/mcp_server.py"
```

Automatic MCP configuration is skipped for older Copilot CLI versions; upgrade to the latest version to enable it.

</details>

## Auto Mode

```bash
specular run mysys \
  --artifact=/path/to/repo \
  --guidance=/absolute/path/to/mysys-guidance.md
```

The `mysys-guidance.md` is optional but recommended.
It is a configuration file that guides Specular to focus on target modules and scenarios,
	with consistent modeling scope across runs.
We provide a [template](./docs/modeling-guidance-template.md) and an
[example](./docs/modeling-guidance-example.md).

Outputs are stored in `runs/<run-id>`. 
After a run, start with `runs/latest/pipeline-summary.md`.

Add `--keep-original` to leave the source checkout untouched. Specular runs the
same agents against a full private copy and writes a reviewable source diff to
`runs/<run-id>/mysys/changes.patch`. Ignored build output is omitted, while
binary and trace contents remain in the private source instead of being
inlined. Specular does not apply the diff to the original checkout.

The detailed usage and configurations can be found in the [Usage Guide](./docs/Usage.md).

## Continuous Verification

Initialize a persistent model and harness, then check later source changes incrementally:

```bash
specular run --ci-init --ci-dir=/work/mysys-ci \
  --artifact=/path/to/repo --guidance=/path/to/mysys-guidance.md mysys
specular run --incremental --ci-dir=/work/mysys-ci
```

Keep the CI directory outside the source checkout. See [Add Specular to CI](docs/Usage.md#add-specular-to-ci) for setup, results, and the GitHub Actions workflow. Existing TLA+ models and verification assets can be imported with [Bring Your Own Model](docs/Usage.md#bring-your-own-model-byom).

## Interactive Mode

Open your coding agent in the Specular directory. The workflow is a sequence of skills, each producing input for the next:

`code-analysis` → `spec-generation` → `harness-generation` → `validation-workflow` → `bug-confirmation`

(Codex uses `$code-analysis`, `$spec-generation`, etc. after choosing `y` in `specular setup`, or `$specular-codex:code-analysis`, `$specular-codex:spec-generation`, etc. in plugin mode.)

To start, tell the agent your target and invoke the first skill:

```
This project is a Go implementation of Tendermint BFT consensus (cometbft/cometbft).
The reference algorithm is the Tendermint paper (arXiv:1807.04938). Run /code-analysis.
```

Each skill produces output files (e.g., `modeling-brief.md`, `base.tla`, traces) in `.specular-output` that the next skill will consume. 
When one skill completes, invoke the next. You can also run any skill independently, e.g., `validation-workflow` on an existing spec.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release history and notable changes.

## Who uses Specular?

Specular is used by researchers and engineers at organizations including:

<p align="center">
  <a href="https://www.google.com"><img src="docs/logos/google.png" width="118" align="middle" hspace="4" alt="Google"></a>
  <a href="https://www.microsoft.com"><img src="docs/logos/microsoft.png" width="130" align="middle" hspace="11" alt="Microsoft"></a>
  <a href="https://www.amazon.com#gh-light-mode-only"><img src="docs/logos/amazon.png" width="122" align="middle" hspace="3" alt="Amazon"></a><a href="https://www.amazon.com#gh-dark-mode-only"><img src="docs/logos/amazon-dark.png" width="122" align="middle" hspace="3" alt="Amazon"></a>
  <a href="https://www.nvidia.com#gh-light-mode-only"><img src="docs/logos/nvidia.png" width="134" align="middle" hspace="9" alt="NVIDIA"></a><a href="https://www.nvidia.com#gh-dark-mode-only"><img src="docs/logos/nvidia-dark.png" width="134" align="middle" hspace="9" alt="NVIDIA"></a>
  <a href="https://www.oracle.com"><img src="docs/logos/oracle.png" width="124" align="middle" hspace="1" alt="Oracle"></a>
</p>

<p align="center">
  <a href="https://www.huawei.com#gh-light-mode-only"><img src="docs/logos/huawei.png" width="56" align="middle" hspace="35" alt="Huawei"></a><a href="https://www.huawei.com#gh-dark-mode-only"><img src="docs/logos/huawei-dark.png" width="56" align="middle" hspace="35" alt="Huawei"></a>
  <a href="https://www.alibabagroup.com#gh-light-mode-only"><img src="docs/logos/alibaba.png" width="134" align="middle" hspace="9" alt="Alibaba Group"></a><a href="https://www.alibabagroup.com#gh-dark-mode-only"><img src="docs/logos/alibaba-dark.png" width="134" align="middle" hspace="9" alt="Alibaba Group"></a>
  <a href="https://www.uber.com#gh-light-mode-only"><img src="docs/logos/uber.png" width="80" align="middle" hspace="24" alt="Uber"></a><a href="https://www.uber.com#gh-dark-mode-only"><img src="docs/logos/uber-dark.png" width="80" align="middle" hspace="24" alt="Uber"></a>
  <a href="https://www.antgroup.com#gh-light-mode-only"><img src="docs/logos/ant-group.png" width="104" align="middle" hspace="24" alt="Ant Group"></a><a href="https://www.antgroup.com#gh-dark-mode-only"><img src="docs/logos/ant-group-dark.png" width="104" align="middle" hspace="24" alt="Ant Group"></a>
  <a href="https://www.mongodb.com#gh-light-mode-only"><img src="docs/logos/mongodb.png" width="126" align="middle" hspace="0" alt="MongoDB"></a><a href="https://www.mongodb.com#gh-dark-mode-only"><img src="docs/logos/mongodb-dark.png" width="126" align="middle" hspace="0" alt="MongoDB"></a>
</p>

<p align="center">
  <a href="https://www.datadoghq.com#gh-light-mode-only"><img src="docs/logos/datadog.png" width="122" align="middle" hspace="2" alt="Datadog"></a><a href="https://www.datadoghq.com#gh-dark-mode-only"><img src="docs/logos/datadog-dark.png" width="122" align="middle" hspace="2" alt="Datadog"></a>
  <a href="https://www.cloudera.com"><img src="docs/logos/cloudera.png" width="132" align="middle" hspace="10" alt="Cloudera"></a>
  <a href="https://www.confluent.io#gh-light-mode-only"><img src="docs/logos/confluent.png" width="128" align="middle" hspace="0" alt="Confluent"></a><a href="https://www.confluent.io#gh-dark-mode-only"><img src="docs/logos/confluent-dark.png" width="128" align="middle" hspace="0" alt="Confluent"></a>
  <a href="https://www.workday.com#gh-light-mode-only"><img src="docs/logos/workday.png" width="106" align="middle" hspace="23" alt="Workday"></a><a href="https://www.workday.com#gh-dark-mode-only"><img src="docs/logos/workday-dark.png" width="106" align="middle" hspace="23" alt="Workday"></a>
  <a href="https://shopee.com"><img src="docs/logos/shopee.png" width="42" align="middle" hspace="42" alt="Shopee"></a>
</p>

<p align="center">
  <a href="https://milvus.io"><img src="docs/logos/milvus.png" width="90" align="middle" hspace="2" alt="Milvus"></a>
  <a href="https://ozone.apache.org#gh-light-mode-only"><img src="docs/logos/ozone.png" width="92" align="middle" hspace="1" alt="Apache Ozone"></a><a href="https://ozone.apache.org#gh-dark-mode-only"><img src="docs/logos/ozone-dark.png" width="92" align="middle" hspace="1" alt="Apache Ozone"></a>
  <a href="https://ratis.apache.org#gh-light-mode-only"><img src="docs/logos/ratis.png" width="92" align="middle" hspace="1" alt="Apache Ratis"></a><a href="https://ratis.apache.org#gh-dark-mode-only"><img src="docs/logos/ratis-dark.png" width="92" align="middle" hspace="1" alt="Apache Ratis"></a>
  <a href="https://kafka.apache.org#gh-light-mode-only"><img src="docs/logos/kafka.png" width="86" align="middle" hspace="4" alt="Apache Kafka"></a><a href="https://kafka.apache.org#gh-dark-mode-only"><img src="docs/logos/kafka-dark.png" width="86" align="middle" hspace="4" alt="Apache Kafka"></a>
  <a href="https://manyan.julin.ai#gh-light-mode-only"><img src="docs/logos/manyan.png" width="92" align="middle" hspace="1" alt="Manyan"></a><a href="https://manyan.julin.ai#gh-dark-mode-only"><img src="docs/logos/manyan-dark.png" width="92" align="middle" hspace="1" alt="Manyan"></a>
  <a href="https://asterinas.github.io"><img src="docs/logos/asterinas.png" width="92" align="middle" hspace="1" alt="Asterinas"></a>
  <a href="https://sregym.com"><img src="docs/logos/sregym.png" width="90" align="middle" hspace="2" alt="SREGym"></a>
</p>

<p align="center">
  <a href="https://foundation.tlapl.us#gh-light-mode-only"><img src="docs/logos/tlaplus.png" width="78" align="middle" hspace="8" alt="TLA+ Foundation"></a><a href="https://foundation.tlapl.us#gh-dark-mode-only"><img src="docs/logos/tlaplus-dark.png" width="78" align="middle" hspace="8" alt="TLA+ Foundation"></a>
  <a href="https://illinois.edu#gh-light-mode-only"><img src="docs/logos/uiuc.png" width="92" align="middle" hspace="1" alt="University of Illinois Urbana-Champaign"></a><a href="https://illinois.edu#gh-dark-mode-only"><img src="docs/logos/uiuc-dark.png" width="92" align="middle" hspace="1" alt="University of Illinois Urbana-Champaign"></a>
  <a href="https://www.berkeley.edu#gh-light-mode-only"><img src="docs/logos/berkeley.png" width="90" align="middle" hspace="2" alt="UC Berkeley"></a><a href="https://www.berkeley.edu#gh-dark-mode-only"><img src="docs/logos/berkeley-dark.png" width="90" align="middle" hspace="2" alt="UC Berkeley"></a>
  <a href="https://www.purdue.edu#gh-light-mode-only"><img src="docs/logos/purdue.png" width="90" align="middle" hspace="2" alt="Purdue University"></a><a href="https://www.purdue.edu#gh-dark-mode-only"><img src="docs/logos/purdue-dark.png" width="90" align="middle" hspace="2" alt="Purdue University"></a>
  <a href="https://www.nyu.edu#gh-light-mode-only"><img src="docs/logos/nyu.png" width="90" align="middle" hspace="2" alt="New York University"></a><a href="https://www.nyu.edu#gh-dark-mode-only"><img src="docs/logos/nyu-dark.png" width="90" align="middle" hspace="2" alt="New York University"></a>
  <a href="https://www.virginia.edu#gh-light-mode-only"><img src="docs/logos/uva.png" width="90" align="middle" hspace="2" alt="University of Virginia"></a><a href="https://www.virginia.edu#gh-dark-mode-only"><img src="docs/logos/uva-dark.png" width="90" align="middle" hspace="2" alt="University of Virginia"></a>
  <a href="https://ucsd.edu#gh-light-mode-only"><img src="docs/logos/ucsd.png" width="92" align="middle" hspace="1" alt="UC San Diego"></a><a href="https://ucsd.edu#gh-dark-mode-only"><img src="docs/logos/ucsd-dark.png" width="92" align="middle" hspace="1" alt="UC San Diego"></a>
</p>

## Acknowledgement

We are grateful to the generous support from:
* TLA+ Foundation
* ACE Center for Evolvable Computing
* OpenAI
* Anthropic (AI for Science Program)
* Qingrong Chen

## License

[Apache License 2.0](LICENSE).
