#!/usr/bin/env bash

# Specular setup script (agent skills + MCP tools + TLA+ jars)

set -euo pipefail

# Use the CLI interpreter for setup helpers without changing the agent's PATH.
if [[ -n "${SPECULAR_PYTHON:-}" ]]; then
  python3() { "$SPECULAR_PYTHON" "$@"; }
fi

usage() {
  cat <<'EOF'
Usage:
  specular setup [--check | --tools-only] [--checker=NAME]

Install Specular's tools, Python environments, agent skills, and MCP integrations.

This interactive command may download dependencies, build local tools, and
update agent configuration.

Options:
  --check         Inspect tools and agent configuration without changes
  --tools-only    Install or repair tools without agent configuration
  --checker=NAME  Limit tool setup/check to the selected checker (e.g. stateright)
  -h, --help      Show this help and exit
EOF
}

action=setup
action_set=false
checker_override=""
for arg in "$@"; do
  case "$arg" in
    --check|--tools-only)
      if [[ "$action_set" == true ]]; then
        printf "specular setup: unexpected argument '%s'\n\n" "$arg" >&2
        usage >&2
        exit 2
      fi
      action="$arg"
      action_set=true
      ;;
    --checker=*)
      checker_override="${arg#--checker=}"
      if [[ ! "$checker_override" =~ ^[a-z][a-z0-9_-]*$ ]]; then
        printf "specular setup: invalid checker '%s'\n\n" "$checker_override" >&2
        usage >&2
        exit 2
      fi
      ;;
    -h|--help)
      if (( $# > 1 )); then
        unexpected="$1"
        if [[ "$unexpected" == "-h" || "$unexpected" == "--help" ]]; then
          unexpected="$2"
        fi
        printf "specular setup: unexpected argument '%s'\n\n" "$unexpected" >&2
        usage >&2
        exit 2
      fi
      usage
      exit 0
      ;;
    *)
      printf "specular setup: unexpected argument '%s'\n\n" "$arg" >&2
      usage >&2
      exit 2
      ;;
  esac
done
if [[ -n "$checker_override" ]]; then
  export SPECULAR_TLC_BACKEND="$checker_override"
fi

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'
agent_warning=false
configured=()
incomplete=()

print_status() {
  printf '%b[INFO]%b %s\n' "$BLUE" "$NC" "$1"
}

print_success() {
  printf '%b[SUCCESS]%b %s\n' "$GREEN" "$NC" "$1"
}

print_warning() {
  agent_warning=true
  printf '%b[WARNING]%b %s\n' "$YELLOW" "$NC" "$1"
}

print_error() {
  printf '%b[ERROR]%b %s\n' "$RED" "$NC" "$1"
}

record_agent() {
  if [[ "$agent_warning" == true ]]; then
    incomplete+=("$1")
  else
    configured+=("$1")
  fi
  agent_warning=false
}

command_exists() {
  command -v "$1" >/dev/null 2>&1
}

# Input ended before a question was answered, e.g. a script piped too few
# answers. Stop setup instead of asking again forever. Inside $(...), this ends
# the subshell, and set -e in the caller then ends setup.
input_ended() {
  print_error "Input ended before an answer to: $1" >&2
  exit 1
}

# Prompt user with a yes/no question. Returns 0 for yes, 1 for no.
ask_yn() {
  local prompt="$1"
  local answer
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} ${prompt} (y/n): ")" answer && [[ -z "$answer" ]]; then
      input_ended "$prompt"
    fi
    case "$answer" in
      [Yy]|[Yy][Ee][Ss]) return 0 ;;
      [Nn]|[Nn][Oo]) return 1 ;;
      *) echo "  Please answer y or n." ;;
    esac
  done
}

# Prompt user to choose global or local install. Prints "global" or "local".
ask_scope() {
  local question="Install $1 skills globally (all projects) or locally ($LOCAL_ROOT)?"
  local answer
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} ${question} (global/local): ")" answer && [[ -z "$answer" ]]; then
      input_ended "$question"
    fi
    case "$answer" in
      [Gg]|[Gg][Ll][Oo][Bb][Aa][Ll]) echo "global"; return 0 ;;
      [Ll]|[Ll][Oo][Cc][Aa][Ll])
        if [[ "$LOCAL_ROOT" == "$PROJECT_ROOT" ]] || ask_yn "Install local files in $LOCAL_ROOT?" >&2; then
          echo "local"; return 0
        fi
        ;;
      *) echo "  Please answer global or local." >&2 ;;
    esac
  done
}

ask_codex_install() {
  local answer
  echo "  y: install skills and register MCP servers separately." >&2
  echo "  plugin: bundle skills and MCP tools as specular-codex@specular for cleaner namespacing and easier removal." >&2
  echo "          Codex installs plugins for the current profile, making them available across projects." >&2
  echo "          Rerun specular setup and choose plugin again to update it." >&2
  while true; do
    if ! read -rp "$(echo -e "${BLUE}[?]${NC} Install Specular for Codex? (y/n/plugin): ")" answer && [[ -z "$answer" ]]; then
      input_ended "Install Specular for Codex?"
    fi
    case "$answer" in
      [Yy]|[Yy][Ee][Ss]) echo "separate"; return 0 ;;
      [Nn]|[Nn][Oo]) echo "skip"; return 0 ;;
      [Pp]|[Pp][Ll][Uu][Gg][Ii][Nn]) echo "plugin"; return 0 ;;
      *) echo "  Please answer y, n, or plugin." >&2 ;;
    esac
  done
}

setup_skills() {
  local target_dir="$1"
  local skills_source="$2"
  shift 2
  local -a install_args=(
    --source "$skills_source"
    --target "$target_dir"
  )

  install_args+=("$@")

  print_status "Installing Specular skills into $target_dir..."
  # Isolated mode keeps the caller's CWD and PYTHONPATH from shadowing trusted setup code.
  if python3 -I "$PROJECT_ROOT/src/specular/skill_install.py" "${install_args[@]}"; then
    print_success "Skills configured in $target_dir"
  else
    print_warning "Specular skill installation is incomplete in $target_dir"
    # Keep the original scope on record if the migration did not finish.
    set --
  fi
  python3 -I -B "$SCRIPT_DIR/runtime_setup.py" skills "$LOCAL_ROOT" "$target_dir" "$@" ||
    print_warning "Could not record the skills for setup --check."
}

warn_local_skills_scope() {
  print_status "Local skills are discoverable only when the agent starts in $LOCAL_ROOT or one of its subdirectories."
}

# 0: add, 10: reused or migrated, anything else: leave the entry untouched.
needs_registration() {
  local rc=0
  python3 -I -B "$SCRIPT_DIR/runtime_setup.py" registration "$LOCAL_ROOT" "$1" "$2" || rc=$?
  if [[ "$rc" == 3 ]]; then
    print_warning "Incomplete registration: $1 $2"
  elif [[ "$rc" != 0 && "$rc" != 10 ]]; then
    print_warning "Cannot inspect $1 $2. No changes made."
  fi
  return "$rc"
}

setup_claude_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"
  local scope="$5"

  local profile=claude
  if [[ "$scope" == project ]]; then profile=project; fi
  needs_registration "$profile" "$mcp_name" || return 0
  print_status "Configuring $mcp_name MCP for Claude Code (scope: $scope)..."
  set +e
  ( if [[ "$scope" == "project" ]]; then cd "$LOCAL_ROOT" || exit 1; fi
    CLAUDE_CONFIG_DIR="$CLAUDE_USER_CONFIG_DIR" "$CLAUDE_COMMAND" mcp add --transport stdio --scope "$scope" \
    "$mcp_name" \
    --env "SPECULAR_ROOT=$project_root" \
    -- \
    "$python_path" \
    "$server_path" )
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Claude MCP configured: $mcp_name (scope: $scope)"
  else
    print_warning "Claude MCP auto-config failed. Run manually:"
    printf '  CLAUDE_CONFIG_DIR=%q %q mcp add --transport stdio --scope %q %q --env %q -- %q %q\n' \
      "$CLAUDE_USER_CONFIG_DIR" "$CLAUDE_COMMAND" "$scope" "$mcp_name" "SPECULAR_ROOT=$project_root" "$python_path" "$server_path"
  fi
}

setup_codex_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  needs_registration codex "$mcp_name" || return 0
  print_status "Configuring $mcp_name MCP for Codex..."
  set +e
  codex mcp add "$mcp_name" \
    --env "SPECULAR_ROOT=$project_root" -- \
    "$python_path" \
    "$server_path"
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Codex MCP configured: $mcp_name"
  else
    print_warning "Codex MCP auto-config failed. Run manually:"
    echo "  codex mcp add $mcp_name --env SPECULAR_ROOT=$project_root -- $python_path $server_path"
  fi
}

setup_agy_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  local registration=0
  needs_registration agy "$mcp_name" || registration=$?
  if [[ $registration == 0 ]]; then
    print_status "Configuring $mcp_name MCP for Antigravity CLI (agy)..."
    if ! agy mcp add --env "SPECULAR_ROOT=$project_root" "$mcp_name" "$python_path" "$server_path"; then
      print_warning "agy MCP auto-config failed. Run manually:"
      echo "  agy mcp add --env SPECULAR_ROOT=$project_root $mcp_name $python_path $server_path"
      echo "  Then set \"timeoutSeconds\": $AGY_MCP_TIMEOUT_SECONDS in the \"$mcp_name\" entry in $AGY_MCP_CONFIG"
      return 0
    fi
    print_success "agy MCP configured: $mcp_name"
  elif [[ $registration != 10 ]]; then
    return 0
  fi

  # Setup may have stopped after registration, before setting the timeout.
  local timeout_output
  local timeout_rc
  set +e
  timeout_output="$(python3 -I "$SCRIPT_DIR/setup_agy_mcp_timeout.py" \
    "$AGY_MCP_CONFIG" "$mcp_name" "$project_root" "$python_path" "$server_path" \
    "$AGY_MCP_TIMEOUT_SECONDS" 2>&1)"
  timeout_rc=$?
  set -e
  if [[ $timeout_rc -eq 0 ]]; then
    print_success "$timeout_output"
  else
    print_warning "$timeout_output"
  fi
}

setup_kiro_mcp() {
  local project_root="$1"
  local mcp_name="$2"
  local python_path="$3"
  local server_path="$4"

  needs_registration kiro "$mcp_name" || return 0
  print_status "Configuring $mcp_name MCP for Kiro CLI..."
  set +e
  # No --force: an existing server of this name may belong to another checkout.
  kiro-cli mcp add \
    --name "$mcp_name" \
    --scope global \
    --command "$python_path" \
    --args "$server_path" \
    --env "SPECULAR_ROOT=$project_root"
  local rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    print_success "Kiro CLI MCP configured: $mcp_name"
  else
    print_warning "Kiro CLI MCP auto-config failed (or $mcp_name already exists). To set it manually, run:"
    echo "  kiro-cli mcp add --name $mcp_name --scope global --force --command $python_path --args $server_path --env SPECULAR_ROOT=$project_root"
  fi
}

setup_codex_plugin() {
  local project_root="$1"
  local plugin_root="$2"

  print_status "Generating Specular Codex plugin..."
  if ! python3 -I "$SCRIPT_DIR/setup_codex_plugin.py" \
    --project-root "$project_root" \
    --plugin-root "$plugin_root"; then
    print_warning "Codex plugin installation failed."
  fi
  if ! python3 -I -B "$SCRIPT_DIR/runtime_setup.py" plugin "$LOCAL_ROOT"; then
    print_warning "Cannot verify the Codex plugin or its MCP servers."
    return 0
  fi
  if [[ "$agent_warning" == true ]]; then return 0; fi
  print_success "Codex plugin configured: specular-codex@specular"
  print_status "Rerun specular setup and choose 'plugin' again to update the Codex plugin."
}

# ─── Main ────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
LOCAL_ROOT="$PROJECT_ROOT"
RUNS_DIR="$PROJECT_ROOT/runs"
source "$SCRIPT_DIR/copilot_mcp.sh"

print_status "Specular setup: prerequisites"
if ! command_exists python3; then
  print_error "Install Python 3.10 or later and run specular setup again."
  exit 1
fi
if ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
  print_error "Python 3.10 or newer is required (python3 on PATH is $(python3 --version 2>&1) at $(command -v python3)). Install Python 3.10 or newer, put it first on PATH, and run specular setup again."
  exit 1
fi
print_success "Python found: $(python3 --version 2>&1)"
if [[ "$action" != setup ]]; then
  python3 -I -B "$SCRIPT_DIR/runtime_setup.py" "$action" "$(pwd -P)"
  exit 0
fi

if [[ "$PROJECT_ROOT" == */specular_cli/_runtime ]]; then
  LOCAL_ROOT="$(pwd -P)"
  layout="$PROJECT_ROOT/src/specular/layout.py"
  RUNS_DIR="$(python3 -I -B "$layout" --data)/runs"
  PROJECT_ROOT="$(python3 -I -B "$layout" --path)"
fi
CLAUDE_COMMAND="${SPECULAR_CLAUDE_COMMAND:-claude}"
detected=()
for cli in "$CLAUDE_COMMAND" codex copilot opencode pi agy cursor-agent kiro-cli; do
  if command_exists "$cli"; then detected+=("$cli"); fi
done
printf 'Detected agent commands: %s\n' "${detected[*]:-none}"
printf 'Tools: %s\nProject for local agent configuration: %s\n' "$PROJECT_ROOT" "$LOCAL_ROOT"
echo "Setup checks existing tools and repairs missing or incompatible components."
echo "Repairs can download dependencies and build the analyzer. You choose which agents to configure."
# Piped input already contains answers to the agent questions.
if [[ -t 0 ]]; then
  while true; do
    read -rp "Continue? [y/N] " answer || input_ended "Continue?"
    case "$answer" in
      [Yy]|[Yy][Ee][Ss]) break ;;
      ""|[Nn]|[Nn][Oo]) print_status "Setup cancelled. No changes made."; exit 0 ;;
      *) echo "Please answer y or n." ;;
    esac
  done
fi
python3 -I -B "$SCRIPT_DIR/runtime_setup.py" setup "$LOCAL_ROOT"
# Run the remaining setup from the trusted checkout rather than the caller's directory.
cd "$PROJECT_ROOT"
TRACE_DEBUGGER_DIR="$PROJECT_ROOT/tools/trace_debugger"
TRACE_DEBUGGER_VENV="$TRACE_DEBUGGER_DIR/.venv"
TRACE_DEBUGGER_PYTHON="$TRACE_DEBUGGER_VENV/bin/python"
TRACE_DEBUGGER_SERVER="$TRACE_DEBUGGER_DIR/mcp_server.py"
SPEC_ANALYZER_DIR="$PROJECT_ROOT/tools/spec_analyzer"
SPEC_ANALYZER_VENV="$SPEC_ANALYZER_DIR/.venv"
SPEC_ANALYZER_PYTHON="$SPEC_ANALYZER_VENV/bin/python"
SPEC_ANALYZER_SERVER="$SPEC_ANALYZER_DIR/mcp_server.py"
INV_CHECKING_TOOL_DIR="$PROJECT_ROOT/tools/inv_checking_tool"
INV_CHECKING_TOOL_VENV="$INV_CHECKING_TOOL_DIR/.venv"
INV_CHECKING_TOOL_PYTHON="$INV_CHECKING_TOOL_VENV/bin/python"
INV_CHECKING_TOOL_SERVER="$INV_CHECKING_TOOL_DIR/mcp_server.py"
SKILLS_SOURCE="$PROJECT_ROOT/skills"
CODEX_PLUGIN_ROOT="$PROJECT_ROOT/.specular-codex"
# Match the launcher's --claude-alias contract exactly: NAME uses ~/.NAME.
CLAUDE_USER_CONFIG_DIR="$HOME/.${CLAUDE_ALIAS:-claude}"
COPILOT_USER_CONFIG_DIR="${COPILOT_HOME:-$HOME/.copilot}"
AGY_MCP_CONFIG="$HOME/.gemini/config/mcp_config.json"
# agy allows an MCP tool call 3 minutes (and a server 5 minutes to connect)
# unless the server's timeoutSeconds replaces both limits. The TLC-backed tools
# stop TLC at their own `timeout` argument: 300 s by default, and the trace
# validation guide suggests up to 1200 s for long traces; run_trace_debugging
# also waits up to 60 s for TLC to start. 30 minutes covers that with margin,
# so the tool's own timeout result reaches the agent first. A negative value
# would also drop the connect limit.
AGY_MCP_TIMEOUT_SECONDS=1800

if [[ ! -d "$SKILLS_SOURCE" ]]; then
  print_error "Skills directory not found: $SKILLS_SOURCE"
  exit 1
fi

# ─── Agent setup (interactive) ───────────────────────────────────────────────

echo ""
print_status "Agent configuration"
echo ""

# MCP server list (name, python path, server path).
# Under --checker=stateright, skip TLA+-only MCP servers whose venvs were not installed.
MCP_SERVERS=()
for entry in \
  "tracedebugger|$TRACE_DEBUGGER_PYTHON|$TRACE_DEBUGGER_SERVER" \
  "spec_analyzer|$SPEC_ANALYZER_PYTHON|$SPEC_ANALYZER_SERVER" \
  "inv_checking_tool|$INV_CHECKING_TOOL_PYTHON|$INV_CHECKING_TOOL_SERVER"
do
  IFS='|' read -r _mcp_name _mcp_python _mcp_server <<< "$entry"
  if [[ "${SPECULAR_TLC_BACKEND:-}" == "stateright" && ! -x "$_mcp_python" ]]; then
    continue
  fi
  MCP_SERVERS+=("$entry")
done

# --- Claude Code ---
print_status "Claude Code"
if ! command_exists "$CLAUDE_COMMAND"; then
  print_status "Claude Code CLI not found on PATH; skipping."
elif ask_yn "Install Specular for Claude Code?"; then
  scope="$(ask_scope "Claude Code")"
  if [[ "$scope" == "global" ]]; then
    setup_skills "$CLAUDE_USER_CONFIG_DIR/skills" "$SKILLS_SOURCE"
    if (( ${#MCP_SERVERS[@]} > 0 )); then
      for entry in "${MCP_SERVERS[@]}"; do
        IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
        setup_claude_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server" "user"
      done
    fi
  else
    setup_skills \
      "$LOCAL_ROOT/.claude/skills" \
      "$SKILLS_SOURCE" \
      --shadow-root "$CLAUDE_USER_CONFIG_DIR/skills"
    warn_local_skills_scope
    if (( ${#MCP_SERVERS[@]} > 0 )); then
      for entry in "${MCP_SERVERS[@]}"; do
        IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
        setup_claude_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server" "project"
      done
    fi
  fi
  profile=claude
  if [[ "$scope" == local ]]; then profile=project; fi
  python3 -I -B "$SCRIPT_DIR/runtime_setup.py" claude-profile "$LOCAL_ROOT" "$profile" ||
    print_warning "Cannot inspect the Claude Code profile."
  record_agent claude-code
else
  print_status "Skipped Claude Code."
fi
echo ""

# --- Codex ---
print_status "Codex"
if command_exists codex; then
  codex_install="$(ask_codex_install)"
else
  codex_install="missing"
fi
case "$codex_install" in
  separate)
    scope="$(ask_scope "Codex")"
    if [[ "$scope" == "global" ]]; then
      setup_skills "$HOME/.agents/skills" "$SKILLS_SOURCE" --legacy-root "$HOME/.codex/skills"
    else
      setup_skills "$LOCAL_ROOT/.agents/skills" "$SKILLS_SOURCE"
      warn_local_skills_scope
    fi
    if (( ${#MCP_SERVERS[@]} > 0 )); then
      for entry in "${MCP_SERVERS[@]}"; do
        IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
        setup_codex_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
      done
    fi
    python3 -I -B "$SCRIPT_DIR/runtime_setup.py" codex-skills "$LOCAL_ROOT" ||
      print_warning "Check the Codex skill settings above."
    record_agent codex
    ;;
  plugin)
    if [[ "${SPECULAR_TLC_BACKEND:-}" == "stateright" && ${#MCP_SERVERS[@]} -lt 3 ]]; then
      print_warning "Codex plugin bundles TLA+ MCP servers; installing standalone skills instead for --checker=stateright."
      scope="$(ask_scope "Codex")"
      if [[ "$scope" == "global" ]]; then
        setup_skills "$HOME/.agents/skills" "$SKILLS_SOURCE" --legacy-root "$HOME/.codex/skills"
      else
        setup_skills "$LOCAL_ROOT/.agents/skills" "$SKILLS_SOURCE"
        warn_local_skills_scope
      fi
      python3 -I -B "$SCRIPT_DIR/runtime_setup.py" codex-skills "$LOCAL_ROOT" ||
        print_warning "Check the Codex skill settings above."
      record_agent codex
    else
      print_status "Codex does not currently support project-scoped plugin installation."
      if ask_yn "Continue with profile-wide Codex plugin installation?"; then
        setup_codex_plugin "$PROJECT_ROOT" "$CODEX_PLUGIN_ROOT"
        record_agent codex
      else
        print_status "Skipped Codex plugin installation."
        print_status "For project-local skills, rerun specular setup, choose 'y', then choose 'local'."
      fi
    fi
    ;;
  skip)
    print_status "Skipped Codex."
    ;;
  missing)
    print_status "Codex CLI not found on PATH; skipping."
    ;;
esac
echo ""

# --- Copilot CLI ---
print_status "GitHub Copilot CLI"
if ! command_exists copilot; then
  print_status "GitHub Copilot CLI not found on PATH; skipping."
elif ask_yn "Install Specular for GitHub Copilot CLI?"; then
  scope="$(ask_scope "Copilot CLI")"
  if [[ "$scope" == "global" ]]; then
    setup_skills \
      "$HOME/.agents/skills" \
      "$SKILLS_SOURCE" \
      --legacy-root "$HOME/.github/skills" \
      --shadow-root "$COPILOT_USER_CONFIG_DIR/skills"
  else
    setup_skills "$LOCAL_ROOT/.github/skills" "$SKILLS_SOURCE"
    warn_local_skills_scope
  fi
  python3 -I -B "$SCRIPT_DIR/runtime_setup.py" select "$LOCAL_ROOT" copilot ||
    print_warning "Could not record Copilot for setup --check."
  if (( ${#MCP_SERVERS[@]} > 0 )); then
    setup_copilot_mcp_servers \
      "$COPILOT_USER_CONFIG_DIR" \
      "$PROJECT_ROOT" \
      "${MCP_SERVERS[@]}"
  fi
  record_agent copilot-cli
else
  print_status "Skipped Copilot CLI."
fi
echo ""

for agent in opencode pi agy; do
  if command_exists "$agent" && ask_yn "Install Specular skills for $agent?"; then
    case "$agent" in
      opencode) setup_skills "${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills" "$SKILLS_SOURCE" ;;
      pi) setup_skills "${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/skills" "$SKILLS_SOURCE" ;;
      agy)
        scope="$(ask_scope "Antigravity CLI")"
        if [[ "$scope" == "global" ]]; then
          # Read by both the Antigravity app and agy. Newer agy versions also
          # read ~/.agents/skills, where Codex or Copilot setup may have put
          # another checkout's skills; a skill here takes precedence over those.
          setup_skills "$HOME/.gemini/config/skills" "$SKILLS_SOURCE"
        else
          # Workspace skills take precedence over global ones, so no global
          # copy needs removing (unlike Claude Code's --shadow-root).
          setup_skills "$LOCAL_ROOT/.agents/skills" "$SKILLS_SOURCE"
          warn_local_skills_scope
        fi
        if (( ${#MCP_SERVERS[@]} > 0 )); then
          for entry in "${MCP_SERVERS[@]}"; do
            IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
            setup_agy_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
          done
        fi
        ;;
    esac
    record_agent "$agent"
  fi
done
# Pipeline prompts give Cursor the skill paths in this checkout. Installing the
# skills also serves interactive use, and ~/.cursor/skills takes precedence over
# same-named skills Cursor finds in ~/.claude/skills or ~/.agents/skills, which
# may belong to another checkout. Cursor has no `mcp add`; merge into its config.
if command_exists cursor-agent && ask_yn "Install Specular skills and MCP servers for Cursor CLI (~/.cursor)?"; then
  setup_skills "$HOME/.cursor/skills" "$SKILLS_SOURCE"
  if (( ${#MCP_SERVERS[@]} > 0 )); then
    for entry in "${MCP_SERVERS[@]}"; do
      IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
      needs_registration cursor "$mcp_name" || continue
      set +e
      cursor_output="$(python3 -I "$SCRIPT_DIR/setup_cursor_mcp.py" \
        "$HOME/.cursor/mcp.json" "$mcp_name" "$PROJECT_ROOT" "$mcp_python" "$mcp_server" 2>&1)"
      cursor_rc=$?
      set -e
      if [[ $cursor_rc -eq 0 ]]; then
        print_success "$cursor_output"
      else
        print_warning "$cursor_output"
      fi
    done
  fi
  record_agent cursor-cli
fi
# Pipeline prompts give Kiro CLI the skill paths in this checkout. Installing the
# skills also serves interactive use. Kiro reads global skills from ~/.kiro/skills.
if command_exists kiro-cli && ask_yn "Install Specular skills and MCP servers for Kiro CLI (~/.kiro)?"; then
  setup_skills "$HOME/.kiro/skills" "$SKILLS_SOURCE"
  if (( ${#MCP_SERVERS[@]} > 0 )); then
    for entry in "${MCP_SERVERS[@]}"; do
      IFS='|' read -r mcp_name mcp_python mcp_server <<< "$entry"
      setup_kiro_mcp "$PROJECT_ROOT" "$mcp_name" "$mcp_python" "$mcp_server"
    done
  fi
  record_agent kiro-cli
fi
print_status "CI context tools are registered automatically for incremental runs."
print_status "TLC task tools are registered automatically for Specular runs."
if command_exists copilot && ! "$PROJECT_ROOT/tools/context_control/.venv/bin/python" -c 'import copilot' >/dev/null 2>&1; then
  print_warning "Copilot context compaction needs Python 3.11+; other CI functionality remains available."
fi

echo
if (( ${#incomplete[@]} )) || [[ "$agent_warning" == true ]]; then
  print_warning "Setup completed with warnings."
else
  print_success "Setup completed."
fi
echo "Installed: TLA+ tools, analyzer, trace debugger, invariant checker, CI and TLC tools."
printf 'Tools: %s\nRuns: %s\n' "$PROJECT_ROOT" "$RUNS_DIR"
if (( ${#incomplete[@]} )); then
  printf 'Incomplete agent configuration: %s\n' "${incomplete[*]}"
  echo "Correct the problems above and run specular setup again."
fi
if (( ${#configured[@]} )); then
  printf 'Configured agents: %s\n' "${configured[*]}"
  echo "After you sign in, run this command from a trusted project directory:"
  printf '  specular run --agent=%s --artifact=.\n' "${configured[0]}"
elif (( ! ${#incomplete[@]} )); then
  echo "No agents configured. Install a supported agent CLI or select one when you run specular setup again."
fi
if (( ${#incomplete[@]} )); then exit 3; fi
