"""Inspect integrations without starting servers or reading credentials into logs."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from specular import layout, skill_install
from specular.adapters.utils.claude_command import claude_command

ROOT = Path(__file__).resolve().parents[2]
LOCAL_SKILL_DIRS = (".agents/skills", ".claude/skills", ".github/skills")

SERVERS = {
    "tracedebugger": "trace_debugger",
    "spec_analyzer": "spec_analyzer",
    "inv_checking_tool": "inv_checking_tool",
}


def receipt(root: Path, path: Path) -> Path:
    """Record a selected integration without storing profiles or project paths."""
    key = hashlib.sha256(os.fsencode(path.absolute())).hexdigest()
    return layout.state_dir(root) / "integrations" / key


def remember(root: Path, path: Path, *, plugin: bool = False) -> None:
    marker = receipt(root, path)
    if marker.parent.is_symlink() or marker.parent.parent.is_symlink():
        raise ValueError("Unsafe integration metadata directory")
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Existing empty receipts indicate standalone integrations.
    content = b"plugin\n" if plugin else b""
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise ValueError(f"Invalid integration receipt: {marker}")
    if marker.exists() and marker.read_bytes() == content:
        return
    with tempfile.NamedTemporaryFile(dir=marker.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(content)
            output.flush()
            temp.replace(marker)
        finally:
            temp.unlink(missing_ok=True)


def skill_locations(project: Path) -> set[Path]:
    home = Path.home()
    return {
        home / ("." + (os.environ.get("CLAUDE_ALIAS") or "claude")) / "skills",
        home / ".agents/skills",
        home / ".cursor/skills",
        home / ".kiro/skills",
        home / ".gemini/config/skills",
        Path(os.getenv("XDG_CONFIG_HOME") or home / ".config") / "opencode/skills",
        Path(os.getenv("PI_CODING_AGENT_DIR") or home / ".pi/agent") / "skills",
        *(project / directory for directory in LOCAL_SKILL_DIRS),
    }


def project_skill_links(project: Path, candidates: set[Path]) -> set[Path]:
    """Check only skill directories encountered during the source scan."""
    links: set[Path] = set()
    for directory in {path.parent for path in candidates}:
        if not any(directory.match(pattern) for pattern in LOCAL_SKILL_DIRS):
            continue
        target = project / directory
        if target.parent.is_symlink() or target.is_symlink() or not target.is_dir():
            continue
        marker = receipt(ROOT, target)
        if marker.is_symlink() or not marker.is_file():
            continue
        for skill in skill_install.discover_skills(ROOT / "skills"):
            link = target / skill.name
            relative = directory / skill.name
            if (
                relative in candidates
                and link.is_symlink()
                and link.readlink() == skill.path
                and not skill.path.is_symlink()
            ):
                links.add(relative)
    return links


def locations(project: Path, *, root: Path = ROOT) -> dict[str, Path]:
    home = Path.home()
    claude = home / ("." + (os.environ.get("CLAUDE_ALIAS") or "claude"))
    claude_file = claude / ".claude.json"
    if not claude_file.exists() and claude == home / ".claude" and not receipt(root, claude_file).is_file():
        plain = home / ".claude.json"
        if plain.exists() or receipt(root, plain).is_file():
            claude_file = plain
    return {
        "claude": claude_file,
        "project": project / ".mcp.json",
        "codex": Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml",
        "copilot": Path(os.getenv("COPILOT_HOME") or home / ".copilot") / "mcp-config.json",
        "cursor": home / ".cursor/mcp.json",
        "kiro": home / ".kiro/settings/mcp.json",
        "agy": home / ".gemini/config/mcp_config.json",
    }


def show_claude_profile(project: Path, agent: str, *, root: Path = ROOT) -> None:
    home = Path.home()
    profile = home / ("." + (os.environ.get("CLAUDE_ALIAS") or "claude"))
    path = locations(project, root=root)[agent]
    scope = "project" if agent == "project" else "user"
    print(f"Claude Code profile: {profile}\nConfiguration ({scope}): {path}")
    if profile != home / ".claude" or (
        agent == "claude" and path != home / ".claude.json" and (home / ".claude.json").exists()
    ):
        print("Plain 'claude mcp list' can show a different profile.")
        print("You do not need to copy servers to that profile for Specular runs.")
    print("Inspect the same server with:")
    prefix = f"cd {shlex.quote(str(project))} && " if agent == "project" else ""
    command = shlex.quote(claude_command())
    print(f"  {prefix}CLAUDE_CONFIG_DIR={shlex.quote(str(profile))} {command} mcp get tracedebugger")


def parse(path: Path, raw: bytes) -> dict[str, Any]:
    if path.suffix == ".toml":
        for parser in ("tomllib", "tomli", "pip._vendor.tomli"):
            try:
                data = importlib.import_module(parser).loads(raw.decode())
                break
            except ImportError:
                continue
        else:
            raise ValueError("No TOML reader available")
    else:
        data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Unexpected configuration format")
    return data


def read(path: Path) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
    if path.is_symlink():
        raise ValueError("Configuration is a symbolic link")
    if not path.exists():
        return b"", {}, {}
    if not path.is_file():
        raise ValueError("Configuration is not a regular file")
    raw = path.read_bytes()
    data = parse(path, raw)
    servers = data.get("mcp_servers" if path.suffix == ".toml" else "mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Invalid server list")
    return raw, data, servers


def expected(root: Path, name: str) -> dict[str, Any]:
    tool = root / "tools" / SERVERS[name]
    return {
        "command": str(tool / ".venv/bin/python"),
        "args": [str(tool / "mcp_server.py")],
        "env": {"SPECULAR_ROOT": str(root)},
    }


def _matches(entry: object, root: str, python: str, server: str, *, copilot: bool) -> bool:
    if not isinstance(entry, dict) or entry.get("type") not in (None, "stdio", "local"):
        return False
    env = entry.get("env")
    if not isinstance(env, dict) or entry.get("command") != python or entry.get("args") != [server]:
        return False
    if copilot:
        return entry.get("tools") in (None, ["*"]) and (env.get("SPECULAR_ROOT") or env.get("SPECULA_ROOT")) == root
    return env.get("SPECULAR_ROOT") == root


def matches(entry: object, root: Path, name: str, *, copilot: bool = False) -> bool:
    wanted = expected(root, name)
    return _matches(entry, str(root), wanted["command"], wanted["args"][0], copilot=copilot)


def checkout(path: Path) -> bool:
    """A Specular source checkout, or a removed location whose registration no longer works."""
    if layout.installed(path):
        return False
    try:
        # Runtime directories of installed CLIs link src and scripts to their bundle.
        return not path.exists() or (
            not (path / "src").is_symlink()
            and (path / "src/specular/__init__.py").is_file()
            and (path / "scripts/infra/setup.sh").is_file()
        )
    except OSError:
        return False


def previous(root: Path, entry: object, name: str, *, copilot: bool) -> Path | None:
    """Find the earlier runtime or checkout that an entry uses, if setup may update it."""
    candidates = layout.previous_runtimes(root)
    env = entry.get("env") if isinstance(entry, dict) else None
    if layout.installed(root) and isinstance(env, dict):
        value = env.get("SPECULAR_ROOT") or (env.get("SPECULA_ROOT") if copilot else None)
        if isinstance(value, str) and os.path.isabs(value) and checkout(Path(value)):
            candidates = [*candidates, Path(value)]
    return next((p for p in candidates if matches(entry, p, name, copilot=copilot)), None)


def copilot_servers(path: Path) -> dict[str, Any]:
    """Ask Copilot to normalize JSONC and combine its configuration sources outside any project."""
    if path.is_symlink() or (path.exists() and (not path.is_file() or not os.access(path, os.R_OK))):
        raise ValueError("Unsafe Copilot configuration")
    try:
        result = subprocess.run(
            ["copilot", "mcp", "list", "--json"],
            env={**os.environ, "COPILOT_HOME": str(path.parent.absolute())},
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=10,
        )
    except subprocess.SubprocessError:
        raise ValueError("Copilot could not inspect MCP servers") from None
    data = json.loads(result.stdout)
    servers = data.get("mcpServers", {}) if isinstance(data, dict) else None
    if not isinstance(servers, dict) or not all(isinstance(entry, dict) for entry in servers.values()):
        raise ValueError("Invalid Copilot server list")
    return servers


def copilot_status(root: Path, directory: Path, name: str, runtime: str, python: str, server: str) -> str:
    path = directory / "mcp-config.json"
    if path.is_symlink():
        return "symlink"
    try:
        servers = copilot_servers(path)
    except (OSError, ValueError):
        return "invalid"
    if name not in servers:
        return "absent"
    entry = servers[name]
    source = str(entry.get("source") or "unknown").replace(":", "-").replace("\n", "-")
    if _matches(entry, runtime, python, server, copilot=True):
        return f"match:{source}"
    if source == "user" and previous(root, entry, name, copilot=True) is not None:
        return "stale"
    return f"conflict:{source}"


def replace(path: Path, original: bytes, replacement: bytes) -> None:
    if path.is_symlink() or path.read_bytes() != original:
        raise ValueError("Configuration changed during setup")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(replacement)
            output.flush()
            os.fchmod(output.fileno(), path.stat().st_mode & 0o777)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def reuse(root: Path, project: Path, agent: str, name: str) -> int:
    """0: use the native add command, 10: already handled, 3: preserve a conflict."""
    path = locations(project, root=root)[agent]
    current = layout.runtime_root(root)
    try:
        raw, data, servers = read(path)
    except ValueError as exc:
        if agent == "copilot":
            raise ValueError(f"Cannot safely edit {path}. Update the paths for '{name}' manually.") from exc
        raise
    if name not in servers:
        return 0
    entry = servers[name]
    if agent == "codex" and isinstance(entry, dict) and entry.get("enabled") is False:
        raise ValueError(f"Codex server '{name}' is disabled in {path}. Set enabled = true to use it.")
    if matches(entry, current, name, copilot=agent == "copilot"):
        print(f"{agent}: {name} is already configured.")
        return 10
    old = previous(root, entry, name, copilot=agent == "copilot")
    if old is None:
        raise ValueError(f"{path} has a different '{name}' entry. Resolve the conflict manually.")
    print(f"{agent}: {name} uses {old}.\nNew location: {current}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or input("Update this server? [y/N] ").lower().strip() not in {
        "y",
        "yes",
    }:
        raise ValueError("The server was not changed. Run 'specular setup' interactively to update it.")
    wanted = expected(current, name)
    entry["command"] = wanted["command"]
    entry["args"] = wanted["args"]
    entry["env"]["SPECULAR_ROOT"] = str(current)
    if path.suffix == ".toml":
        # Preserve comments, formatting and all unrelated entries. Reject any
        # TOML syntax that cannot be edited and round-tripped unambiguously.
        lines = raw.decode().splitlines(keepends=True)
        active = False
        for index, line in enumerate(lines):
            if line.lstrip().startswith("["):
                active = line.strip() in {f"[mcp_servers.{name}]", f"[mcp_servers.{name}.env]"}
            elif active and line.partition("=")[0].strip() in {"command", "args", "SPECULAR_ROOT"}:
                lines[index] = line.replace(str(old), str(current), 1)
        replacement = "".join(lines).encode()
    else:
        replacement = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
    if parse(path, replacement) != data:
        raise ValueError(f"Cannot safely update {path}. Update the entry manually.")
    replace(path, raw, replacement)
    try:
        if not matches(read(path)[2].get(name), current, name, copilot=agent == "copilot"):
            raise ValueError("Registration verification failed")
    except BaseException:
        replace(path, replacement, raw)
        raise
    print(f"Updated {agent}: {name}.")
    return 10


def inspect_codex_skills(project: Path, *, plugin: bool) -> bool:
    from specular.skill_refs import codex_skill_issues

    try:
        issues = codex_skill_issues(project, plugin=plugin)
    except (OSError, ValueError) as exc:
        print(f"Cannot check Codex skills: {exc}")
        return True
    for issue in issues:
        print(issue)
    return bool(issues)


def inspect_servers(root: Path, project: Path, agent: str, *, selected: bool, plugin: bool = False) -> bool:
    path = locations(project, root=root)[agent]
    broken = False
    if plugin:
        from specular.skill_refs import codex_plugin_status

        status = codex_plugin_status(project)
        print(f"codex: specular-codex plugin: {status}")
        broken = status != "enabled"
        if broken:
            print("Run 'specular setup' and select 'plugin' to configure Codex.")
    if agent == "codex" and selected:
        broken |= inspect_codex_skills(project, plugin=plugin)
    try:
        servers = copilot_servers(path) if agent == "copilot" and selected else read(path)[2]
    except (OSError, ValueError):
        print(f"{agent}: cannot inspect {path}. No changes made.")
        return selected
    if selected and not plugin:
        for name in sorted(SERVERS.keys() - servers.keys()):
            print(f"{agent}: {name} is missing. Run 'specular setup' to register it.")
            broken = True
    current = layout.runtime_root(root)
    for name in sorted(SERVERS.keys() & servers.keys()):
        entry = servers[name]
        if agent == "codex" and isinstance(entry, dict) and entry.get("enabled") is False:
            print(f"codex: {name} is disabled in {path}. Set enabled = true to use it.")
            broken |= selected
            continue
        if matches(entry, current, name, copilot=agent == "copilot"):
            if agent == "agy" and (type(entry.get("timeoutSeconds")) is not int or entry["timeoutSeconds"] == 0):
                print(f"agy: {name} has a missing or invalid timeoutSeconds. Check {path} and rerun 'specular setup'.")
                broken |= selected
                continue
            print(f"{agent}: {name} configured")
        elif (old := previous(root, entry, name, copilot=agent == "copilot")) is not None:
            print(f"{agent}: {name} uses {old}. Run 'specular setup' to update it.")
            broken = True
        else:
            print(f"{agent}: {name} uses a different configuration. Cannot verify it. Check {path}.")
            broken |= selected
    return broken


def diagnose(root: Path, project: Path, *, include_tla_servers: bool = True) -> bool:
    broken = False
    configured = False
    for target in sorted(skill_locations(project)):
        if receipt(root, target).is_file():
            configured = True
            for skill in skill_install.discover_skills(root / "skills"):
                link = target / skill.name
                if not link.is_dir() or link.resolve() != skill.path:
                    print(f"Check the skill link at {link}. Run 'specular setup' for this agent.")
                    broken = True
    for agent, path in locations(project, root=root).items():
        marker = receipt(root, path)
        selected = marker.is_file() and not marker.is_symlink()
        configured |= selected
        if selected and agent in {"claude", "project"}:
            show_claude_profile(project, agent, root=root)
        plugin = selected and agent == "codex" and marker.read_bytes() == b"plugin\n"
        if include_tla_servers:
            broken |= inspect_servers(root, project, agent, selected=selected, plugin=plugin)
    if not configured:
        print("No agent integrations recorded for this profile and project.")
        print("Codex can read bundled skills. Run 'specular setup' to configure agent integrations.")
    return broken
