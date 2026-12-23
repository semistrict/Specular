"""Content identities used to reuse a completed CI result, not semantic grading."""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from specular.ci_workflow import CIPipeline

SPECULAR_ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def method_digest() -> str:
    digest = hashlib.sha256()
    suffixes = {".py", ".md", ".sh", ".yaml", ".java", ".rs", ".toml"}
    for folder in ("src/specular", "skills", "scripts/launch", "scripts/tlc", "tools/specular_stateright"):
        root_dir = SPECULAR_ROOT / folder
        if not root_dir.is_dir():
            continue
        for path in sorted(root_dir.rglob("*")):
            if (
                path.suffix in suffixes
                and "__pycache__" not in path.parts
                and "target" not in path.relative_to(root_dir).parts
                and path.is_file()
            ):
                digest.update(path.relative_to(SPECULAR_ROOT).as_posix().encode())
                digest.update(b"\0")
                digest.update(path.read_bytes())
                digest.update(b"\0")
    return digest.hexdigest()


def check_key(pipeline: CIPipeline, guidance: str) -> str | None:
    selection = pipeline._agent_selection()
    model, effort = pipeline._resolved_run_tuning(selection)
    # Unspecified native model defaults can change outside Specular's control,
    # and so can a Codex profile file's provider/model.
    if not model or selection.codex_profile is not None:
        return None
    if pipeline.checker != "tlc" and not pipeline.checker_version:
        return None
    agy_project = pipeline._resolved_agy_project()
    document = {
        "method": method_digest(),
        "agent": selection.agent,
        "model": model,
        "effort": effort,
        "profile": pipeline.claude_alias,
        **({"agy_project": agy_project} if agy_project is not None else {}),
        "max_turns": pipeline.max_turns,
        "guidance": guidance,
        "checker": pipeline.checker,
        "checker_version": pipeline.checker_version,
        "memory": pipeline.tlc_memory_limit or os.environ.get("SPECULAR_TLC_MEMORY_LIMIT") or "auto",
        "workers": pipeline.tlc_worker_limit or os.environ.get("SPECULAR_TLC_WORKER_LIMIT"),
        "environment": os.environ.get("SPECULAR_CI_ENVIRONMENT", ""),
    }
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
