"""Shared runtime discovery, verification and incremental repair.

The checkout and wheel use the same component definitions. Only layout decides
where immutable inputs and writable outputs live.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from specular import jars, layout
from specular.adapters.utils.claude_command import claude_command
from specular.adapters.utils.run_lock import RUNTIME_LOCK_FD_ENV
from specular.cli import VERSION as VERSION

TOOLS = ("trace_debugger", "spec_analyzer", "inv_checking_tool", "context_control", "tlc_tools")
ALL = frozenset((*TOOLS, *jars.RELEASES, "cfa"))
SCHEMA = 1
RUNTIME_VERSION = 1
CFA_CHECK_VERSION = 2  # Version 1 only tested formatting, not variable assignment validation.
ERRORS = (OSError, ValueError, subprocess.SubprocessError)
ROOT = Path(__file__).resolve().parents[2]


@contextlib.contextmanager
def lease(directory: Path, *, exclusive: bool = False) -> Iterator[None]:
    """Lock the runtime directory itself. This also works on a read-only checkout."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    prior = os.environ.get(RUNTIME_LOCK_FD_ENV)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Specular tools are in use. Wait for setup or the active run to finish.") from None
        if not exclusive:
            os.environ[RUNTIME_LOCK_FD_ENV] = str(fd)
        yield
    finally:
        if not exclusive:
            if prior is None:
                os.environ.pop(RUNTIME_LOCK_FD_ENV, None)
            else:
                os.environ[RUNTIME_LOCK_FD_ENV] = prior
        os.close(fd)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 256), b""):
            result.update(chunk)
    return result.hexdigest()


def atomic_state(path: Path, state: dict[str, Any]) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(f"Cannot write through a symbolic link: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as stream:
        temp = Path(stream.name)
        try:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def command(args: list[str], cwd: Path, timeout: int = 600) -> None:
    result = subprocess.run(
        args,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if result.returncode:
        raise ValueError(f"{' '.join(args[:4])} failed in {cwd}:\n{result.stdout[-1200:]}")


# Evaluate markers in the tool interpreter, not in the CLI's Python. pip is
# already required inside each managed venv. Never import project code here.
PROBE = """
import importlib, importlib.metadata as metadata, sys
try:
    from packaging.requirements import Requirement
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
for line in sys.argv[1].splitlines():
    line = line.partition("#")[0].strip()
    if not line:
        continue
    req = Requirement(line)
    if req.marker is not None and not req.marker.evaluate():
        continue
    if not req.specifier.contains(metadata.version(req.name), prereleases=True):
        sys.exit("Incompatible dependency: " + line)
    module = {"github-copilot-sdk": "copilot"}.get(req.name, req.name.replace("-", "_"))
    importlib.import_module(module)
"""


class Runtime:
    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self.path = layout.runtime_root(root)
        self.state = layout.state_dir(root) / "setup.json"
        self.files = {name: self.path / "lib" / name for name in jars.RELEASES}
        self.records: dict[str, Any] = {}
        self.incompatible = False
        self.reload()

    def reload(self) -> None:
        self.records = {}
        self.incompatible = False
        if self.state.is_symlink() or self.state.parent.is_symlink():
            raise ValueError(f"Unsafe runtime metadata: {self.state}")
        try:
            data = json.loads(self.state.read_text())
        except (FileNotFoundError, ValueError):
            return
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            return
        if data.get("schema_version") != SCHEMA or data.get("runtime_version") != RUNTIME_VERSION:
            self.incompatible = True
            return
        self.records = {name: row for name, row in data["components"].items() if isinstance(row, dict)}

    def save(self) -> None:
        atomic_state(
            self.state,
            {
                "schema_version": SCHEMA,
                "runtime_version": RUNTIME_VERSION,
                "setup_cli_version": VERSION,
                "components": self.records,
            },
        )

    def requirements(self, name: str) -> str:
        if name == "inv_checking_tool":
            return "mcp<2"
        return (self.root / "tools" / name / "requirements.txt").read_text()

    def fingerprint(self, name: str) -> str:
        if name in jars.RELEASES:
            return jars.RELEASES[name]
        if name == "cfa":
            source = self.root / "tools/cfa"
            inputs = [source / "pom.xml", *sorted((source / "src/main").rglob("*"))]
            values = [(str(p.relative_to(source)), digest(p)) for p in inputs if p.suffix in {".xml", ".java", ".g4"}]
            values.append((jars.TLC, self.signature(jars.TLC)))
            return hashlib.sha256(json.dumps(values).encode()).hexdigest()
        return hashlib.sha256(self.requirements(name).encode()).hexdigest()

    def output(self, name: str) -> Path:
        if name in self.files:
            return self.files[name]
        if name == "cfa":
            return self.path / jars.CFA
        return self.path / "tools" / name / ".venv/bin/python"

    def signature(self, name: str, *, deep: bool = False) -> str:
        path = self.output(name)
        if name not in TOOLS:
            row = self.records.get(name, {})
            if not deep and row.get("stamp") == self.stamp(path) and isinstance(row.get("signature"), str):
                return str(row["signature"])
            return digest(path)
        if not (self.path / "tools" / name / "mcp_server.py").is_file():
            raise ValueError(f"Missing {name} server. Restore the Specular installation.")
        if not os.access(path, os.X_OK):
            raise ValueError(f"Missing interpreter: {path}")
        venv = path.parents[1]
        # A tool runs with its venv's own Python, which need not match the CLI's.
        sites = sorted(venv.glob("lib/*/site-packages"))
        if not sites:
            raise ValueError(f"Missing installed packages: {venv}")
        info = path.stat()
        entries = sorted(str(p.relative_to(venv)) for site in sites for p in site.iterdir() if p.name != "__pycache__")
        return hashlib.sha256(
            repr((info.st_ino, info.st_mtime_ns, entries, digest(venv / "pyvenv.cfg"))).encode()
        ).hexdigest()

    @staticmethod
    def stamp(path: Path) -> list[int]:
        info = path.stat()
        return [info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size]

    def record(self, name: str, fingerprint: str, signature: str) -> None:
        self.records[name] = {"fingerprint": fingerprint, "signature": signature}
        if name == "cfa":
            self.records[name]["check_version"] = CFA_CHECK_VERSION
        if name not in TOOLS:
            self.records[name]["stamp"] = self.stamp(self.output(name))
        if name == jars.TLC and (java := shutil.which("java")):
            self.records[name]["java"] = self.stamp(Path(java))

    def verify(self, name: str) -> None:
        path = self.output(name)
        if name in TOOLS:
            command(
                [
                    str(path),
                    "-I",
                    "-B",
                    "-c",
                    PROBE,
                    self.requirements(name),
                ],
                self.path,
                30,
            )
            command([str(path), "-I", "-B", "-m", "pip", "--disable-pip-version-check", "check"], self.path, 45)
        elif name == "cfa":
            jars.smoke(self.files, cfa=path)
        elif not jars.valid(path):
            raise ValueError(f"Missing or damaged JAR: {path}")

    def inspect(self, required: frozenset[str] = ALL, *, deep: bool = False) -> dict[str, str]:
        """Return actual problems. Missing metadata alone is never a reason to reinstall."""
        issues: dict[str, str] = {}
        if not self.path.is_dir():
            return {"runtime": f"Missing runtime: {self.path}"}
        for source, dest in layout.links(self.root):
            if not dest.is_symlink() or dest.readlink() != source:
                issues["links"] = f"Missing or conflicting runtime link: {dest}"
                return issues
        pair = bool(required.intersection(self.files))
        verify_pair = deep
        for name in sorted(required):
            old = self.records.get(name, {})
            try:
                if self.incompatible or old.get("pending"):
                    raise ValueError("Runtime update or interrupted setup")
                if name == jars.TLC and old and (java := shutil.which("java")):
                    if old.get("java") != self.stamp(Path(java)):
                        check_java("java")
                fingerprint = self.fingerprint(name)
                if old.get("fingerprint") not in (None, fingerprint):
                    raise ValueError("Requirements changed")
                signature = self.signature(name, deep=deep)
                outdated_check = name == "cfa" and old.get("check_version") != CFA_CHECK_VERSION
                if deep or outdated_check or old.get("signature") != signature or not old.get("fingerprint"):
                    self.verify(name)
                    if name in self.files:
                        verify_pair = True
                self.record(name, fingerprint, signature)
            except ERRORS as exc:
                issues[name] = str(exc)
        if pair and verify_pair and not issues.keys() & self.files.keys():
            try:
                jars.smoke(self.files)
            except ERRORS as exc:
                issues["jars"] = str(exc)
        return issues

    def _rebuild(self, name: str) -> None:
        directory = self.path / "tools" / name
        build = name == "cfa"
        output = directory / ("target" if build else ".venv")
        if directory.is_symlink() or directory.parent.is_symlink() or output.is_symlink():
            raise ValueError(f"Refusing to replace a linked directory: {output}")
        if output.exists() and not (output / ("classes" if build else "pyvenv.cfg")).exists():
            if not output.is_dir() or any(output.iterdir()):
                raise ValueError(f"Unrecognized directory: {output}. Move it aside before repair.")
        backup = Path(tempfile.mkdtemp(prefix=".specular-repair-", dir=directory))
        previous_record = self.records.get(name, {})
        self.records[name] = {**previous_record, "pending": backup.name}
        try:
            self.save()
        except BaseException:
            backup.rmdir()
            raise
        existed = output.exists()
        try:
            if existed:
                output.rename(backup / "previous")
            if build:
                command(["mvn", "-q", "package", "-DskipTests"], directory)
            else:
                command([sys.executable, "-I", "-m", "venv", str(output)], directory)
                pip = [str(self.output(name)), "-I", "-m", "pip", "install", "--disable-pip-version-check"]
                args = (
                    [self.requirements(name)]
                    if name == "inv_checking_tool"
                    else ["-r", str(directory / "requirements.txt")]
                )
                command([*pip, *args], directory)
            self.verify(name)
            self.record(name, self.fingerprint(name), self.signature(name, deep=True))
            self.save()
        except BaseException:
            if not existed and output.exists():
                output.rename(backup / "incomplete")
            else:
                self._restore(output, backup)
            # A restored analyzer must keep its original source fingerprint.
            self.records[name] = previous_record
            self.save()
            shutil.rmtree(backup)
            raise
        shutil.rmtree(backup)

    @staticmethod
    def _restore(output: Path, backup: Path) -> None:
        # A pending record alone is not permission to delete an existing directory.
        previous = backup / "previous"
        if previous.is_dir() and not previous.is_symlink():
            if output.exists():
                output.rename(backup / "incomplete")
            previous.rename(output)
        elif output.exists() and not (output / "pyvenv.cfg").exists() and not (output / "classes").exists():
            output.rename(backup / "incomplete")

    def repair(self, required: frozenset[str] = ALL) -> None:
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lease(self.path, exclusive=True):
            self.reload()
            layout.prepare(self.root)
            if self.incompatible:
                # A partial repair must not bless the other components on the next launch.
                self.records = {name: {"fingerprint": "incompatible"} for name in ALL}
            recovered: list[Path] = []
            for name in (*TOOLS, "cfa"):
                pending = self.records.get(name, {}).get("pending")
                if (
                    isinstance(pending, str)
                    and pending.startswith(".specular-repair-")
                    and Path(pending).name == pending
                ):
                    directory = self.path / "tools" / name
                    backup = directory / pending
                    if directory.is_symlink() or directory.parent.is_symlink():
                        raise ValueError(f"Refusing to recover tools through a linked directory: {directory}")
                    if backup.is_dir() and not backup.is_symlink():
                        self._restore(directory / ("target" if name == "cfa" else ".venv"), backup)
                        recovered.append(backup)
                    self.records[name].pop("pending", None)
            issues = self.inspect(required, deep=True)
            old = layout.previous_runtimes(self.root)
            if "jars" in issues or issues.keys() & self.files.keys():
                changed = {name for name in self.files if issues.get(name) == "Requirements changed"}
                if "jars" in issues:
                    changed.update(self.files)
                jars.install(self.path / "lib", previous=old, refresh=changed)
                for name in self.files:
                    self.record(name, self.fingerprint(name), self.signature(name, deep=True))
                if "cfa" in required:
                    # Restoring the original JAR can make the existing analyzer usable again.
                    issues.pop("cfa", None)
                    issues.update(self.inspect(frozenset({"cfa"}), deep=True))
            self.incompatible = False
            if "cfa" in issues:
                if not shutil.which("mvn"):
                    raise ValueError("Maven is missing. Install Maven to build the analyzer.")
                check_java("javac")
            for name in (*TOOLS, "cfa"):
                if name in issues:
                    print(f"Repairing {name}: {issues[name].splitlines()[0]}", flush=True)
                    self._rebuild(name)
            remaining = self.inspect(required)
            if remaining:
                raise ValueError(str(remaining))
            self.save()
            for backup in recovered:
                # Never remove saved files, even if they are from a partial install.
                with contextlib.suppress(OSError):
                    backup.rmdir()
            for path in old:
                print(f"Previous runtime retained: {path}")


def check_java(binary: str) -> None:
    version = subprocess.check_output([binary, "-version"], stderr=subprocess.STDOUT, text=True, timeout=10)
    match = re.search(r'^(?:javac |(?:openjdk|java) version ")(\d+)', version, re.MULTILINE)
    if not match or int(match[1]) < 21:
        raise ValueError(f"Cannot use {binary}. Put JDK 21 or later first on PATH.")


def prerequisites(required: frozenset[str]) -> None:
    if not shutil.which("git"):
        raise ValueError("Git is missing. Install Git and try again.")
    if jars.TLC in required and not shutil.which("java"):
        raise ValueError("Java is missing. Install JDK 21 or later and try again.")


def show_issues(issues: dict[str, str]) -> None:
    for name, problem in issues.items():
        print(f"  {name}: {problem}", file=sys.stderr)


def stateright_runtime_digest(root: Path = ROOT) -> str | None:
    """Hash the shared Stateright runtime crate manifest and sources for CI cache invalidation."""
    crate_dir = root / "tools/specular_stateright"
    manifest = crate_dir / "Cargo.toml"
    if not manifest.is_file():
        return None
    hasher = hashlib.sha256()
    inputs = [manifest, *sorted((crate_dir / "src").rglob("*.rs"))]
    for path in inputs:
        if path.is_file():
            hasher.update(path.relative_to(crate_dir).as_posix().encode())
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()


def setup(action: str, project: Path, *, checker: str | None = None) -> int:
    resolved_checker = checker if checker is not None else os.environ.get("SPECULAR_TLC_BACKEND", "tlc")
    stateright = resolved_checker == "stateright"
    required = frozenset({"context_control", "tlc_tools"}) if stateright else ALL
    repair_cmd = "specular setup --tools-only --checker=stateright" if stateright else "specular setup --tools-only"
    try:
        runtime = Runtime()
        print(f"Specular {VERSION}\nTools: {runtime.path}\nRuns: {layout.data_root(runtime.root) / 'runs'}", flush=True)
        prerequisites(required)
        if stateright:
            native_checker("stateright")
        else:
            check_java("java")
        if action == "--check":
            from specular.registrations import diagnose

            if not runtime.path.is_dir():
                raise ValueError("The runtime is missing.")
            with lease(runtime.path):
                runtime.reload()
                issues = runtime.inspect(required, deep=True)
                for name in sorted(required - issues.keys()):
                    if "links" not in issues:
                        print(f"  {name}: ready")
                print(f"Available space: {shutil.disk_usage(runtime.path).free // (1024 * 1024)} MiB")
                broken = diagnose(runtime.root, project, include_tla_servers=not stateright)
                if issues:
                    show_issues(issues)
                    print(f"Run '{repair_cmd}' to repair the tools.", file=sys.stderr)
                    return 1
                return 3 if broken else 0
        runtime.repair(required)
        print("Specular tools are ready.")
        if action == "--tools-only":
            print("Agent setup was skipped. Run 'specular setup' to configure agent integrations.")
        return 0
    except ERRORS as exc:
        print(f"Specular tools: {exc}\nRun '{repair_cmd}' after correcting the problem.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"Setup interrupted. Run '{repair_cmd}' to continue.", file=sys.stderr)
        return 130


MODEL_PHASES = {"spec_generation", "spec_validation", "specgen", "validate", "repair", "main", "incremental"}


def components(phases: set[str], *, checker: str = "tlc") -> frozenset[str]:
    if checker == "stateright":
        if phases & {"validate", "spec_validation", "repair", "main", "incremental"}:
            return frozenset({"context_control", "tlc_tools"})
        return frozenset()
    if phases & {"validate", "spec_validation", "repair", "main", "incremental"}:
        return ALL
    if phases & MODEL_PHASES:
        return frozenset({*jars.RELEASES, "spec_analyzer", "cfa", "inv_checking_tool"})
    return frozenset()


def agent_command(agent: str) -> str | None:
    if agent == "claude-code":
        return claude_command()
    if agent in {"pi", "codex", "opencode", "kiro-cli", "agy"}:
        return agent
    # Custom adapter scripts need not have a same-named executable.
    return {"copilot-cli": "copilot", "cursor-cli": "cursor-agent"}.get(agent)


def check_agents(agents: set[str]) -> None:
    missing = []
    for agent in sorted(agents):
        binary = agent_command(agent)
        if binary and not shutil.which(binary):
            missing.append(binary)
    if missing:
        raise ValueError(
            f"Cannot find {', '.join(missing)} on PATH. Install the selected agent or choose another agent."
        )


def native_checker(name: str) -> Path:
    """Match the runner's search order in a checkout or installed runtime."""
    if name == "stateright":
        override = os.environ.get("SPECULAR_CARGO_BIN")
        if override:
            path = Path(override).absolute()
            if not shutil.which(str(path)):
                raise ValueError(f"SPECULAR_CARGO_BIN is not executable: {path}")
            cargo = str(path)
        else:
            cargo = shutil.which("cargo") or ""
            if not cargo:
                raise ValueError("--checker=stateright requires cargo on PATH (install Rust via rustup)")
        rustc = os.environ.get("RUSTC") or shutil.which("rustc")
        if not rustc or not shutil.which(rustc):
            raise ValueError("--checker=stateright requires rustc on PATH (install Rust via rustup)")
        return Path(cargo).absolute()
    if name == "irontla" and (override := os.environ.get("SPECULAR_IRONTLA_BIN")):
        path = Path(override).absolute()
        if not shutil.which(str(path)):
            raise ValueError(f"SPECULAR_IRONTLA_BIN is not executable: {path}")
        return path
    bundled = layout.runtime_root(ROOT) / "lib" / name
    installed = shutil.which(name, path=sysconfig.get_path("scripts"))
    binary = shutil.which(str(bundled)) or installed or shutil.which(name)
    if not binary:
        raise ValueError(f"--checker={name} requires {name} on PATH or at {bundled}")
    return Path(binary).absolute()


def native_checker_env(name: str, binary: Path) -> dict[str, str]:
    """Pin checker settings and companion executables before phases change directory."""
    if name == "stateright":
        env: dict[str, str] = {}
        rustc_override = os.environ.get("RUSTC")
        if rustc_override and (resolved := shutil.which(rustc_override)):
            env["RUSTC"] = str(Path(resolved).absolute())
        else:
            sibling = binary.resolve().with_name("rustc")
            resolved = shutil.which(str(sibling)) or shutil.which("rustc")
            if resolved:
                env["RUSTC"] = str(Path(resolved).absolute())
        for key in ("CARGO_TARGET_DIR", "CARGO_HOME", "RUSTUP_HOME"):
            if key in os.environ:
                env[key] = os.environ[key]
        return env
    if name == "irontla":
        return {
            "SPECULAR_IRONTLA_GPU": os.environ.get("SPECULAR_IRONTLA_GPU") or "auto",
            "SPECULAR_IRONTLA_FLAGS": os.environ.get("SPECULAR_IRONTLA_FLAGS", ""),
        }
    if name != "statehound":
        return {}
    override = os.environ.get("STATEHOUND_EVERYSTATE")
    if override:
        engine = shutil.which(override)
    else:
        sibling = binary.resolve().with_name("everystate")
        engine = shutil.which(str(sibling)) or shutil.which("everystate")
    if not engine:
        raise ValueError("Cannot find everystate for Statehound. Set STATEHOUND_EVERYSTATE to its executable.")
    return {"STATEHOUND_EVERYSTATE": str(Path(engine).absolute())}


def checker_version(binary: Path | None, *, env: dict[str, str] | None = None) -> str | None:
    """Read the selected build once per run. Metadata must not block a check."""
    if binary is None:
        try:
            with zipfile.ZipFile(layout.runtime_root(ROOT) / "lib" / jars.TLC) as jar:
                manifest = jar.read("META-INF/MANIFEST.MF").decode(errors="replace")
            fields = dict(line.split(": ", 1) for line in manifest.splitlines() if ": " in line)
            return fields.get("X-Git-Revision") or fields.get("Implementation-Version")
        except (OSError, KeyError, zipfile.BadZipFile):
            return None
    merged_env = {**os.environ, **env} if env else None
    try:
        output = subprocess.check_output(
            [str(binary), "--version"],
            env=merged_env,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=5,
        )
        if output.strip():
            version = output.strip().partition("\n")[0][:200]
            if binary.name == "cargo" or (env and "RUSTC" in env):
                rustc_bin = (env or {}).get("RUSTC") or shutil.which("rustc")
                parts = [version]
                if rustc_bin:
                    try:
                        rustc_out = subprocess.check_output(
                            [rustc_bin, "--version"],
                            env=merged_env,
                            cwd=ROOT,
                            stdin=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            text=True,
                            errors="replace",
                            timeout=5,
                        )
                        if rustc_out.strip():
                            parts.append(rustc_out.strip().partition("\n")[0][:200])
                    except ERRORS:
                        pass
                if crate_hash := stateright_runtime_digest(ROOT):
                    parts.append(f"specular_stateright:{crate_hash[:16]}")
                return " / ".join(parts)
            if binary.name != "statehound" or re.search(r"sha256:[0-9a-f]{64}", version):
                return version
    except ERRORS:
        pass
    if binary.name == "statehound":
        # A wrapper-only digest cannot distinguish different everystate builds.
        return None
    # A backend without --version must not share a CI identity with every other build.
    try:
        return "sha256:" + digest(binary)
    except OSError:
        return None


def _preflight_resolved(
    stack: contextlib.ExitStack,
    required: frozenset[str],
    agents: set[str],
    *,
    need_stateright: bool,
    interactive: bool = True,
) -> None:
    try:
        check_agents(agents)
        if need_stateright:
            native_checker("stateright")
        prerequisites(required)
        if not required:
            if need_stateright and layout.installed(ROOT):
                layout.prepare(ROOT)
            path = layout.runtime_root(ROOT)
            if path.is_dir():
                stack.enter_context(lease(path))
            return
        runtime = Runtime()
        repair_cmd = (
            "specular setup --tools-only --checker=stateright"
            if jars.TLC not in required and need_stateright
            else "specular setup --tools-only"
        )
        for attempt in range(2):
            with contextlib.ExitStack() as inspection:
                if runtime.path.is_dir():
                    inspection.enter_context(lease(runtime.path))
                    runtime.reload()
                    before = runtime.records.copy()
                    issues = runtime.inspect(required)
                    if not issues:
                        if before != runtime.records:
                            # Discovery is optional on read-only checkouts. Never mutate tools here.
                            with contextlib.suppress(OSError):
                                runtime.save()
                        stack.enter_context(inspection.pop_all())
                        return
                else:
                    issues = {"runtime": f"Missing runtime: {runtime.path}"}
            print("Specular cannot start the run.", file=sys.stderr)
            show_issues(issues)
            if attempt or not interactive or os.environ.get("CI") or not (sys.stdin.isatty() and sys.stdout.isatty()):
                break
            if input("Repair these tools and continue? [y/N] ").strip().lower() not in {"y", "yes"}:
                break
            if jars.TLC in required:
                check_java("java")
            runtime.repair(required)
        raise ValueError(f"No agent started. Run '{repair_cmd}' to repair the tools.")
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("Run cancelled. No agent started.") from None
    except ERRORS as exc:
        raise SystemExit(f"ERROR: {exc}") from None


def preflight(
    stack: contextlib.ExitStack,
    phases: set[str],
    agents: set[str],
    *,
    interactive: bool = True,
    checker: str | None = None,
    requirements: list[tuple[set[str], set[str], str]] | None = None,
) -> None:
    """Keep a shared lease through the last native process. Never upgrade a shared lock in place."""
    if requirements is not None:
        if not any(task_phases for task_phases, _, _ in requirements):
            return
        required_set: set[str] = set()
        all_agents: set[str] = set()
        need_stateright = False
        for task_phases, task_agents, task_checker in requirements:
            if not task_phases:
                continue
            all_agents.update(task_agents)
            required_set.update(components(task_phases, checker=task_checker))
            if task_checker == "stateright" and (task_phases & MODEL_PHASES):
                need_stateright = True
        _preflight_resolved(
            stack,
            frozenset(required_set),
            all_agents,
            need_stateright=need_stateright,
            interactive=interactive,
        )
        return
    if not phases:
        return
    resolved_checker = checker if checker is not None else os.environ.get("SPECULAR_TLC_BACKEND", "tlc")
    required = components(phases, checker=resolved_checker)
    need_stateright = resolved_checker == "stateright" and bool(phases & MODEL_PHASES)
    _preflight_resolved(stack, required, agents, need_stateright=need_stateright, interactive=interactive)
