"""Resolve checkout paths and the writable parts of an installed CLI."""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path


def installed(root: Path) -> bool:
    return root.name == "_runtime" and root.parent.name == "specular_cli"


def data_root(root: Path) -> Path:
    if not installed(root):
        return root
    value = os.environ.get("SPECULAR_HOME", "~/.specular")
    home = Path(os.path.expanduser(value))
    if not home.is_absolute():
        raise SystemExit("SPECULAR_HOME must be an absolute path. Unset it to use ~/.specular.")
    return home.resolve()


def runtime_root(root: Path) -> Path:
    if not installed(root):
        return root
    # Tool processes use their own Python. Key by the bundle, not sys.executable.
    key = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:16]
    return data_root(root) / "runtime" / key


def state_dir(root: Path) -> Path:
    return runtime_root(root) if installed(root) else root / ".specular"


def previous_runtimes(root: Path) -> list[Path]:
    if not installed(root):
        return []
    target = runtime_root(root)
    return sorted(
        (
            p
            for p in target.parent.glob(f"*-{target.name}")
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}.*", p.name)
            and not p.is_symlink()
            and (p / "src").is_symlink()
            and (p / "src").readlink() == root / "src"
        ),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )


def links(root: Path) -> Iterator[tuple[Path, Path]]:
    if not installed(root):
        return
    target = runtime_root(root)
    for name in ("scripts", "skills", "src"):
        yield root / name, target / name
    for tool in (
        "cfa",
        "context_control",
        "inv_checking_tool",
        "spec_analyzer",
        "specular_stateright",
        "tlc_tools",
        "trace_debugger",
    ):
        tool_dir = root / "tools" / tool
        if not tool_dir.is_dir():
            continue
        for item in tool_dir.iterdir():
            if item.name not in {"__pycache__", ".venv", "target"}:
                yield item, target / "tools" / tool / item.name


def _link(source: Path, destination: Path) -> None:
    # Never replace an unrelated file, directory, or symlink during setup.
    try:
        destination.symlink_to(source)
    except FileExistsError:
        if not destination.is_symlink() or destination.readlink() != source:
            raise


def prepare(root: Path) -> Path:
    """Mirror read-only resources alongside writable venvs and Maven output."""
    if not installed(root):
        return root
    target = runtime_root(root)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    for source, destination in links(root):
        if destination.parent.is_symlink() or destination.parent.parent.is_symlink():
            raise FileExistsError(f"Unsafe runtime directory: {destination.parent}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _link(source, destination)
    return target


if __name__ == "__main__":
    bundle = Path(__file__).resolve().parents[2]
    print(data_root(bundle) if sys.argv[1:] == ["--data"] else runtime_root(bundle))
