"""Confirm a native checker's invariant violation with TLC's Java API."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def invariant(log: Path) -> str:
    with log.open(errors="replace") as lines:
        for line in lines:
            match = re.fullmatch(r"Error: Invariant (\S+) is violated(?:\.| by the initial state:)", line.strip())
            if match:
                return match[1]
    raise ValueError("missing invariant name")


def tla_value(value: str | int | bool, models: dict[str, str]) -> str:
    """Parse only printed TLA+ literals and bind model values through the temporary config."""
    if not isinstance(value, str):
        return str(value).upper()
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|<<|>>|\.\.|\|->|:>|@@|-?\w+|\S', value)
    tokens.reverse()

    def take(expected: str) -> None:
        if not tokens or tokens.pop() != expected:
            raise ValueError("unsupported TLA+ value")

    def parse() -> str:
        op = tokens.pop()
        if re.fullmatch(r"-?\d+", op) and tokens and tokens[-1] == "..":
            take("..")
            upper = tokens.pop()
            if not re.fullmatch(r"-?\d+", upper):
                raise ValueError("invalid integer interval")
            return f"({op}..{upper})"
        if op not in ("(", "[", "<<", "{"):
            if re.fullmatch(r'"(?:\\.|[^"\\])*"|-?[0-9]+|TRUE|FALSE', op):
                return op
            if re.fullmatch(r"[a-zA-Z_]\w*", op):
                return models.setdefault(op, f"SpecularMV{len(models)}")
            raise ValueError("unsupported TLA+ value")
        end = {"(": ")", "[": "]", "<<": ">>", "{": "}"}[op]
        entries = {}
        while tokens[-1] != end:
            if entries:
                take("@@" if op == "(" else ",")
            if op == "{":
                entries[parse()] = None
                continue
            if op == "(":
                key = parse()
                take(":>")
            elif op == "[":
                key = json.dumps(tokens.pop())
                take("|->")
            else:
                key = str(len(entries) + 1)
            if key in entries:
                raise ValueError("duplicate function key")
            entries[key] = parse()
        take(end)
        if op == "{":
            return "{" + ", ".join(sorted(entries)) + "}"
        if not entries:
            return "<<>>"
        return "(" + " @@ ".join(f"{k} :> {entries[k]}" for k in sorted(entries)) + ")"

    try:
        result = parse()
    except IndexError as exc:
        raise ValueError("incomplete TLA+ value") from exc
    if tokens:
        raise ValueError("unsupported TLA+ value")
    return result


def log_states(log: Path) -> list:
    """Read TLC's numbered states or the unnumbered initial-state violation."""
    trace = []
    values = None
    key = None
    with log.open(errors="strict") as lines:
        for line in lines:
            line = line.strip()
            header = re.fullmatch(r"State (\d+):.*", line)
            if header or re.fullmatch(r"Error: Invariant \S+ is violated by the initial state:", line):
                level = int(header[1]) if header else 1
                values = {}
                trace.append([level, values])
                key = None
            elif not line:
                values = None
            elif values is not None:
                assignment = re.fullmatch(r"(?:/\\\s+)?(\w+)\s*=\s*(.*)", line)
                if assignment:
                    key, value = assignment.groups()
                    if key in values:
                        raise ValueError("duplicate state variable")
                    values[key] = value
                elif key:
                    values[key] += " " + line
                else:
                    raise ValueError("invalid state assignment")
    for _, values in trace:
        for key, value in values.items():
            if re.fullmatch(r"-?\d+", value):
                values[key] = int(value)
            elif value in ("TRUE", "FALSE"):
                values[key] = value == "TRUE"
    return trace


def checked_states(trace: list) -> list:
    if not isinstance(trace, list) or not trace:
        raise ValueError("empty trace")
    for i, (level, values) in enumerate(trace, 1):
        if (
            type(level) is not int
            or level != i
            or not isinstance(values, dict)
            or not values
            or values.keys() != trace[0][1].keys()
        ):
            raise ValueError(f"invalid state {i}")
    return trace


def write_module(spec: Path, config: Path, trace: list, directory: Path) -> None:
    """Let TLC construct typed values from the printed states in an isolated module."""
    if not re.fullmatch(r"\w+", spec.stem):
        raise ValueError("invalid module name")
    for key in trace[0][1]:
        if not re.fullmatch(r"[A-Za-z_]\w*", key):
            raise ValueError("invalid variable name")
    models: dict[str, str] = {}
    rows = []
    for _, state in trace:
        fields = [f"{key} |-> {tla_value(value, models)}" for key, value in state.items()]
        rows.append("[" + ", ".join(fields) + "]")
    definition = ["---- MODULE SpecularReplay ----", f"EXTENDS {spec.stem}, TLC, Integers"]
    settings = [config.read_text()]
    if models:
        definition.append("CONSTANTS " + ", ".join(models.values()))
        settings.extend(f"CONSTANT {alias} = {value}" for value, alias in models.items())
    definition.append("SpecularReplayStates == <<\n" + ",\n".join(rows) + "\n>>")
    with (directory / "SpecularReplay.tla").open("x") as output:
        output.write("\n".join([*definition, "====\n"]))
    (directory / "SpecularReplay.cfg").write_text("\n".join(settings) + "\n")


def replay(spec: str, config: str, log: Path, candidate: Path | None, directory: Path, seconds: int) -> None:
    if seconds <= 0:
        raise ValueError("time budget exhausted")
    # A previous run may have used the same -j or log path.
    if candidate and (
        not candidate.is_file() or candidate.stat().st_mtime_ns < (directory / "start").stat().st_mtime_ns
    ):
        raise ValueError("no fresh JSON trace")
    if not shutil.which("java") or not (Path(__file__).parents[2] / "lib/tla2tools.jar").is_file():
        raise ValueError("TLC unavailable")
    expected = invariant(log)
    # JSON conflates sets with tuples and model values with strings. Take types
    # from the printed trace and check any JSON dump against those same values.
    dumped = checked_states(json.loads(candidate.read_bytes())["counterexample"]["state"]) if candidate else None
    trace = log_states(log)
    if dumped and not trace:
        if not all(type(v) in (bool, int) for _, row in dumped for v in row.values()):
            raise ValueError("missing typed state values")
        trace = dumped
    else:
        checked_states(trace)
    write_module(Path(spec), Path(config), trace, directory)
    if dumped:
        (directory / "compare-json").touch()

    # Reuse the normal resource guard, cancellation and watchdog. Keep the
    # replay's admission handshake and logs separate from the original run.
    env = dict(os.environ, SPECULAR_TLC_BACKEND="tlc")
    env.pop("SPECULAR_TLC_ADMISSION_STATUS", None)
    env.pop("SPECULAR_TLC_BINARY", None)
    fd = env.get("SPECULAR_TLC_TOOL_LIFELINE_FD")
    runner = Path(__file__).resolve().with_name("run_model_check.sh")
    cmd = [str(runner), "--replay", expected, str(min(seconds, 60))]
    # Keep the original cwd for the runner's resource scope and managed task paths.
    cmd += ["-s", spec, "-c", str(directory / "SpecularReplay.cfg")]
    cmd += ["-w", "1", "-k", "0", "-m", "256M", "-M", "128M", "-o", str(directory / "tlc.log")]
    launcher = directory / "launcher.log"
    with launcher.open("w") as output:
        rc = subprocess.run(
            cmd, env=env, stdout=output, stderr=subprocess.STDOUT, pass_fds=(int(fd),) if fd else ()
        ).returncode
    if rc == 124:
        raise ValueError("replay timed out")
    if rc == 2 and "result: rejected" in launcher.read_text(errors="replace"):
        raise ValueError("insufficient resource budget")
    if rc != 0:
        raise ValueError(f"TLC exited with code {rc}")
    outcome = (directory / "outcome").read_text()
    if outcome != "confirmed":
        raise ValueError(outcome)
    if dumped:
        checked = json.loads((directory / "states.json").read_bytes())
        if json.dumps(checked, sort_keys=True) != json.dumps([row for _, row in dumped], sort_keys=True):
            raise ValueError("JSON trace differs from the printed states")


if __name__ == "__main__":
    _, spec, config, log, candidate, control, seconds = sys.argv
    try:
        replay(spec, config, Path(log), Path(candidate) if candidate else None, Path(control).resolve(), int(seconds))
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(f"TLC replay: unconfirmed ({exc})")
