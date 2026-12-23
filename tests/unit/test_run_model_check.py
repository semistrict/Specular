"""Integration-style unit tests for the TLC shell wrappers.

The fixtures build a minimal temporary Specular root with an empty
``tla2tools.jar`` and a fake ``java`` executable.  This exercises admission and
the background-launch handshake without starting a JVM or a real model check.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from specular import stop_gate as sg

REPO_ROOT = Path(__file__).resolve().parents[2]


class RunModelCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name).resolve()
        self.work = self.root / "work"
        self.bin = self.root / "bin"
        self.tmp = self.root / "tmp"
        for directory in (self.work, self.bin, self.tmp, self.root / "lib", self.root / "src/specular"):
            directory.mkdir(parents=True, exist_ok=True)

        for relative in (
            "scripts/tlc/run_model_check.sh",
            "scripts/tlc/PrintAvailableProcessors.java",
            "scripts/tlc/replay.py",
            "scripts/tlc/Replay.java",
            "scripts/infra/start_background.sh",
        ):
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / relative, destination)
        shutil.copytree(REPO_ROOT / "scripts/tlc/backends", self.root / "scripts/tlc/backends")
        (self.root / "scripts/infra/run_model_check.sh").symlink_to("../tlc/run_model_check.sh")
        shutil.copy2(REPO_ROOT / "src/specular/tlc_resources.py", self.root / "src/specular/tlc_resources.py")

        # The wrapper only checks that the jar exists; fake java never reads it.
        (self.root / "lib/tla2tools.jar").touch()
        self.spec = self.work / "MC.tla"
        self.config = self.work / "MC.cfg"
        self.spec.write_text("---- MODULE MC ----\n====\n")
        self.config.write_text("SPECIFICATION Spec\n")

        self.java_log = self.root / "java.args"
        fake_java = self.bin / "java"
        fake_java.write_text(
            "#!/bin/sh\n"
            ': "${FAKE_JAVA_LOG:?}"\n'
            'if [ "${1##*/}" = PrintAvailableProcessors.java ]; then\n'
            '  [ -f "$1" ] || exit 91\n'
            "  printf '6\\n'\n"
            "  exit 0\n"
            "fi\n"
            'printf \'%s\\n\' "$@" > "$FAKE_JAVA_LOG"\n'
            # Publish the PID atomically: tests read it as soon as the file exists.
            'if [ -n "${FAKE_JAVA_PID:-}" ]; then\n'
            '  printf \'%s\\n\' "$$" > "$FAKE_JAVA_PID.tmp" && mv -f "$FAKE_JAVA_PID.tmp" "$FAKE_JAVA_PID"\n'
            "fi\n"
            'if [ "${FAKE_JAVA_HOLD:-0}" = 1 ]; then\n'
            "  exec sleep 60\n"
            "fi\n"
            'exit "${FAKE_JAVA_EXIT:-0}"\n'
        )
        fake_java.chmod(0o755)

    def env(self, **updates: str) -> dict[str, str]:
        env = os.environ.copy()
        for name in (
            "SPECULAR_RUN_DIR",
            "SPECULAR_WORK_DIR",
            "SPECULAR_STOP_GATE_WORK_DIR",
            "SPECULAR_TLC_ADMISSION_STATUS",
            "SPECULAR_TLC_BACKEND",
            "SPECULAR_TLC_BINARY",
            "SPECULAR_TLC_MEMORY_LIMIT",
            "SPECULAR_TLC_WORKER_LIMIT",
            "SPECULAR_TLC_RESOURCE_DIR",
            "SPECULAR_TLC_SCOPE",
            "TLC_STATE_DIR",
            "FAKE_JAVA_HOLD",
            "FAKE_JAVA_EXIT",
            "FAKE_JAVA_PID",
            "SPECULAR_TLC_AUTO_WORKERS",
            "STATEHOUND_EVERYSTATE",
            "STATEHOUND_HUNTERS",
            "SPECULAR_IRONTLA_BIN",
            "SPECULAR_IRONTLA_GPU",
            "SPECULAR_IRONTLA_FLAGS",
        ):
            env.pop(name, None)
        env.update(
            {
                "PATH": f"{self.bin}{os.pathsep}{env['PATH']}",
                "SPECULAR_ROOT": str(self.root),
                "SPECULAR_TLC_MEMORY_LIMIT": "4G",
                "SPECULAR_TLC_RESOURCE_DIR": str(self.root / "resources"),
                "SPECULAR_TLC_SCOPE": str(self.root / "run"),
                "TMPDIR": str(self.tmp),
                "FAKE_JAVA_LOG": str(self.java_log),
            }
        )
        env.update(updates)
        return env

    def wrapper_args(self, log_name: str) -> list[str]:
        return [
            "-s",
            str(self.spec),
            "-c",
            str(self.config),
            "-m",
            "1G",
            "-M",
            "1G",
            "-t",
            "0",
            "-k",
            "0",
            "-o",
            str(self.work / log_name),
        ]

    def run_wrapper(
        self, env: dict[str, str], log_name: str, *options: str, timeout: int = 10
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.root / "scripts/tlc/run_model_check.sh"), *self.wrapper_args(log_name), *options],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            pass_fds=(int(env["SPECULAR_TLC_TOOL_LIFELINE_FD"]),) if "SPECULAR_TLC_TOOL_LIFELINE_FD" in env else (),
        )

    def test_apalache_uses_bounded_checks_and_native_output(self) -> None:
        self.config.write_text(
            '(* VIEW\nCONSTRAINT *)\nCONSTANT S = "SYMMETRY"\nSPECIFICATION Spec \\* ALIAS PROPERTY\n'
            "INVARIANT MY_VIEW ViewSafe Constraint_OK\n"
        )
        (self.bin / "java").rename(self.bin / "apalache-mc")
        env = self.env(SPECULAR_TLC_BACKEND="apalache-mc", SPECULAR_TLC_WORKER_LIMIT="1")
        result = self.run_wrapper(env, "symbolic check.log", "-d", "7", "-D")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No error found within 7 steps (bounded check)", result.stdout)
        self.assertNotIn("No errors found", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[0], "check")
        self.assertIn(f"--config={self.config}", argv)
        self.assertIn("--length=7", argv)
        self.assertIn("--no-deadlock=false", argv)
        self.assertIn(f"--out-dir={self.work / 'symbolic check.log.apalache'}", argv)
        self.assertEqual(argv[-1], str(self.spec))
        self.assertFalse({"-workers", "-config", "-metadir", "-depth", "-checkpoint"} & set(argv))
        self.assertFalse(list(self.tmp.iterdir()))

        env["FAKE_JAVA_EXIT"] = "12"
        result = self.run_wrapper(env, "counterexample.log", "-w", "1")
        self.assertEqual(result.returncode, 12)
        self.assertIn("Apalache found a counterexample", result.stdout)
        self.assertNotIn("TLC replay:", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertIn("--length=10", argv)
        self.assertIn("--no-deadlock=true", argv)

    def test_apalache_rejects_unsupported_tlc_options_before_launch(self) -> None:
        (self.bin / "apalache-mc").symlink_to(self.bin / "java")
        env = self.env(SPECULAR_TLC_BACKEND="apalache-mc")
        for options in (
            ("-S",),
            ("-n", "1"),
            ("-f", "traces"),
            ("-p", "50"),
            ("-C",),
            ("-A",),
            ("-j", "trace.json"),
            ("-k", "1"),
            ("-w", "2"),
            ("-d", "0"),
        ):
            with self.subTest(options=options):
                result = self.run_wrapper(env, "invalid.log", *options)
                self.assertEqual(result.returncode, 1)
                self.assertIn(options[0], result.stdout)
                self.assertFalse(self.java_log.exists())

    def test_apalache_rejects_ignored_configuration_directives(self) -> None:
        (self.bin / "apalache-mc").symlink_to(self.bin / "java")
        env = self.env(SPECULAR_TLC_BACKEND="apalache-mc")
        for directive in (
            "PROPERTY",
            "PROPERTIES",
            "CONSTRAINT",
            "ACTION_CONSTRAINTS",
            "VIEW",
            "SYMMETRY",
            "ALIAS",
            "POSTCONDITION",
        ):
            with self.subTest(directive=directive):
                self.config.write_text(f"SPECIFICATION Spec {directive} Limit\n")
                result = self.run_wrapper(env, "invalid.log")
                self.assertEqual(result.returncode, 1)
                self.assertIn(directive, result.stderr)
                self.assertIn("This configuration needs TLC", result.stderr)
                self.assertFalse(self.java_log.exists())

        # Apalache's cfg lexer matches keywords as prefixes: VIEW_SAFE becomes VIEW _SAFE.
        for name in (
            "VIEW_SAFE",
            "VIEWSTABLE",
            "ALIAS_FREE",
            "SYMMETRY_OK",
            "POSTCONDITION_OK",
            "CONSTRAINT_OK",
            "ACTION_CONSTRAINTS_OK",
            "PROPERTY_OK",
        ):
            with self.subTest(name=name):
                self.config.write_text(f"SPECIFICATION Spec\nINVARIANT TypeOK {name}\n")
                result = self.run_wrapper(env, "invalid.log")
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"Apalache reads {name}", result.stderr)
                self.assertFalse(self.java_log.exists())

    def test_apalache_keeps_launcher_temp_files_in_control_dir(self) -> None:
        # Like the Apalache launcher: a SANY directory in TMPDIR, or ./tmp without TMPDIR.
        sany_log = self.root / "sany.dir"
        launcher = self.bin / "apalache-mc"
        launcher.write_text(
            "#!/bin/sh\n"
            'if [ -z "${TMPDIR:-}" ]; then TMPDIR="$(pwd)/tmp"; mkdir -p "$TMPDIR"; fi\n'
            'mktemp -d "$TMPDIR/SANYXXXXXXXXXX" > "$FAKE_SANY_LOG" || exit 93\n'
        )
        launcher.chmod(0o755)
        env = self.env(SPECULAR_TLC_BACKEND="apalache-mc", SPECULAR_TLC_WORKER_LIMIT="1", FAKE_SANY_LOG=str(sany_log))
        unset = dict(env)
        unset.pop("TMPDIR")
        # Without a resource dir, the guard keeps its shared state in TMPDIR.
        env.pop("SPECULAR_TLC_RESOURCE_DIR")
        for name, run_env in (("TMPDIR set", env), ("TMPDIR unset", unset)):
            with self.subTest(name):
                result = self.run_wrapper(run_env, "check.log")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                sany = Path(sany_log.read_text().strip())
                self.assertIn("specular-tlc-control-", str(sany))
                self.assertFalse(sany.exists())
                self.assertFalse((self.work / "tmp").exists())
        # The resource guard still keeps its shared state in the caller's TMPDIR.
        self.assertEqual([path.name for path in self.tmp.iterdir()], [f"specular-tlc-resources-{os.getuid()}"])

    def test_warpspec_uses_tlc_flags_without_java(self) -> None:
        (self.root / "lib/tla2tools.jar").unlink()
        (self.bin / "java").rename(self.bin / "warpspec")
        env = self.env(SPECULAR_TLC_BACKEND="warpspec", FAKE_JAVA_EXIT="12")
        result = self.run_wrapper(env, "warp.log", "-j", "my trace.json")
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[:4], ["tlc", "-config", str(self.config), str(self.spec)])
        workers = argv[argv.index("-workers") + 1]
        self.assertIn(f"this request workers: {workers} (auto)", result.stdout)
        self.assertIn("-deadlock", argv)
        self.assertNotIn("-checkpoint", argv)
        self.assertEqual(argv[argv.index("-dumpTrace") + 1 :][:2], ["json", "my trace.json"])
        self.assertFalse(Path(argv[argv.index("-metadir") + 1]).exists())

    def install_trace_checker(self) -> None:
        checker = self.bin / "warpspec"
        checker.write_text(
            """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1] != "tlc":
    assert sys.argv[-4].endswith("/Replay.java") and sys.argv[-3] == "Bound"
    directory = Path(sys.argv[-1]).parent
    assert Path.cwd() != directory
    Path(os.environ["FAKE_JAVA_LOG"]).write_text("replayed")
    (directory / "outcome").write_text(os.environ.get("OUTCOME", "confirmed"))
    if os.environ.get("REPLAY"):
        trace = json.loads(os.environ["REPLAY"])["counterexample"]["state"]
        (directory / "states.json").write_text(json.dumps([row for _, row in trace]))
    sys.exit(int(os.environ.get("REPLAY_EXIT", "0")))
if os.environ.get("CANDIDATE"):
    Path(sys.argv[sys.argv.index("-dumpTrace") + 2]).write_text(os.environ["CANDIDATE"])
print("Error: Invariant", os.environ.get("VIOLATED", "Bound"), "is violated.")
print(os.environ.get("PRINTED", ""))
sys.exit(12)
"""
        )
        checker.chmod(0o755)

    def test_replay_requires_same_invariant_and_full_state_sequence(self) -> None:
        self.install_trace_checker()
        shutil.copy(self.bin / "warpspec", self.bin / "java")
        trace = '{"counterexample":{"state":[[1,{"x":0,"items":[]}],[2,{"x":1,"items":["a"]}]]}}'
        for options, expected in (
            ({}, ""),
            ({"OUTCOME": "state 2 satisfies Bound"}, "state 2 satisfies Bound"),
            ({"REPLAY": trace.replace('["a"]', '["b"]')}, "JSON trace differs"),
            ({"REPLAY": trace.replace('"x":1', '"x":true')}, "JSON trace differs"),
            ({"REPLAY_EXIT": "1"}, "TLC exited with code 1"),
            ({"REPLAY_EXIT": "124"}, "timed out"),
            ({"REPLAY": ""}, "unconfirmed"),
        ):
            with self.subTest(expected=expected):
                printed = 'State 1: <Init>\nx = 0\nitems = {}\n\nState 2: <Next>\nx = 1\nitems = {"a"}'
                env = self.env(SPECULAR_TLC_BACKEND="warpspec", CANDIDATE=trace, REPLAY=trace, PRINTED=printed)
                env.update(options)
                result = self.run_wrapper(env, "search.log", "-j", "my trace.json")
                self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
                self.assertEqual((self.work / "my trace.json").read_text(), trace)
                log = (self.work / "search.log").read_text()
                self.assertEqual(self.java_log.read_text(), "replayed")
                if expected:
                    self.assertIn(expected, log)
                    self.assertIn("TLC replay: unconfirmed", log)
                else:
                    self.assertNotIn("TLC replay:", log + result.stdout)
                self.assertEqual(log.count("Error: Invariant"), 1)
                self.assertFalse(list(self.tmp.iterdir()))

    def test_native_backends_replay_printed_states_by_default(self) -> None:
        adapter = self.root / "scripts/tlc/backends/example.sh"
        adapter.write_text("prepare_backend() { prepare_native; }\n")
        checker = self.bin / "example"
        checker.write_text('#!/bin/sh\necho "$ORIGINAL"\nexit 12\n')
        checker.chmod(0o755)
        self.install_trace_checker()
        shutil.copy(self.bin / "warpspec", self.bin / "java")
        trace = "Error: Invariant Bound is violated.\nState 1: <Init>\nx = 0\n\nState 2: <Next>\nx = 2\n"
        env = self.env(SPECULAR_TLC_BACKEND="example", ORIGINAL=trace)
        result = self.run_wrapper(env, "check.log")
        self.assertEqual(result.returncode, 12)
        self.assertEqual(self.java_log.read_text(), "replayed")
        self.assertNotIn("TLC replay:", result.stdout)
        self.java_log.unlink()
        env["ORIGINAL"] = trace.replace("State 2", "State 3")
        result = self.run_wrapper(env, "check.log")
        self.assertIn("invalid state 2", result.stdout)
        self.assertFalse(self.java_log.exists())
        adapter.write_text("prepare_backend() { REPLAY_FORMAT=none; prepare_native; }\n")
        result = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND="example", ORIGINAL=trace), "check.log")
        self.assertEqual(result.returncode, 12)
        self.assertNotIn("TLC replay:", result.stdout)
        self.assertFalse(self.java_log.exists())

    def test_replay_skips_stale_or_malformed_trace_and_continue_mode(self) -> None:
        self.install_trace_checker()
        stale = self.work / "search.log.trace.json"
        stale.write_text('{"counterexample":{"state":[[1,{"x":0}]]}}')
        os.utime(stale, (1, 1))
        for trace in ("", "not JSON", '{"counterexample":{"state":[]}}'):
            with self.subTest(trace=trace):
                env = self.env(SPECULAR_TLC_BACKEND="warpspec", CANDIDATE=trace)
                result = self.run_wrapper(env, "search.log")
                self.assertEqual(result.returncode, 12)
                self.assertIn("TLC replay: unconfirmed", result.stdout)
                self.assertFalse(self.java_log.exists())
        result = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND="warpspec"), "search.log", "-C")
        self.assertNotIn("TLC replay:", result.stdout)

    def test_replay_obeys_budget_without_changing_original_exit_code(self) -> None:
        self.install_trace_checker()
        env = self.env(
            SPECULAR_TLC_BACKEND="warpspec",
            SPECULAR_TLC_MEMORY_LIMIT="256M",
            CANDIDATE='{"counterexample":{"state":[[1,{"x":0}]]}}',
        )
        result = self.run_wrapper(env, "budget.log", "-m", "64M", "-M", "64M")
        self.assertEqual(result.returncode, 12)
        self.assertIn("TLC replay: unconfirmed (insufficient resource budget)", result.stdout)
        self.assertFalse(self.java_log.exists())

    def install_real_tlc(self) -> None:
        java = shutil.which("java")
        jar = REPO_ROOT / "lib/tla2tools.jar"
        if not java or not jar.is_file():
            self.skipTest("requires Java and the TLC jar")
        (self.bin / "java").unlink()
        (self.bin / "java").symlink_to(java)
        shutil.copy(jar, self.root / "lib/tla2tools.jar")

    def test_real_tlc_follows_the_reported_set_at_each_step(self) -> None:
        self.install_real_tlc()
        (self.root / "scripts/tlc/backends/example.sh").write_text("prepare_backend() { prepare_native; }\n")
        checker = self.bin / "example"
        checker.write_text('#!/bin/sh\nprintf "%s\\n" "$ORIGINAL"\nexit 12\n')
        checker.chmod(0o755)
        self.spec.write_text(
            "---- MODULE MC ----\nCONSTANT Items\nVARIABLE seen\n"
            "Init == seen = {}\nNext == \\E x \\in Items \\ seen : seen' = seen \\cup {x}\n"
            "Bound == seen /= Items\n====\n"
        )
        self.config.write_text("CONSTANT Items = {A, B}\nINIT Init\nNEXT Next\nINVARIANT Bound\n")
        # Both scan orders reach the same violating state. C is unreachable.
        for first in ("A", "B", "C"):
            with self.subTest(first=first):
                trace = (
                    "Error: Invariant Bound is violated.\nState 1: <Init>\nseen = {}\n\n"
                    f"State 2: <Next>\nseen = {{{first}}}\n\nState 3: <Next>\nseen = {{A, B}}\n"
                )
                env = self.env(SPECULAR_TLC_BACKEND="example", ORIGINAL=trace)
                result = self.run_wrapper(env, "search.log", timeout=30)
                self.assertEqual(result.returncode, 12, result.stdout)
                self.assertEqual("TLC replay: unconfirmed" in result.stdout, first == "C", result.stdout)
                self.assertFalse(list(self.work.glob("SpecularReplay.*")))

    def test_real_tlc_evaluates_constraints_in_order_on_the_final_step(self) -> None:
        self.install_real_tlc()
        self.install_trace_checker()
        self.spec.write_text(
            "---- MODULE MC ----\nEXTENDS Integers\nVARIABLE x\n"
            "Init == x = 0\nNext == x' = 1\nBound == x = 0\n"
            "Keep == x = 0\nKeepStep == x' = 0\n"
            "Broken == 1 \\div (1 - x) > 0\nBrokenStep == 1 \\div (1 - x') > 0\n"
            "BrokenInit == 1 \\div x > 0\n====\n"
        )
        for constraints, warning in (
            ("CONSTRAINT Broken", "state constraint"),
            ("ACTION_CONSTRAINT BrokenStep", "action constraint"),
            ("CONSTRAINT Keep", ""),
            ("ACTION_CONSTRAINT KeepStep", ""),
            ("CONSTRAINT Keep ACTION_CONSTRAINT BrokenStep", ""),
            ("CONSTRAINT BrokenInit", "state constraint"),
        ):
            with self.subTest(constraints=constraints):
                self.config.write_text(f"INIT Init\nNEXT Next\nINVARIANT Bound\n{constraints}\n")
                trace = '{"counterexample":{"state":[[1,{"x":0}],[2,{"x":1}]]}}'
                env = self.env(SPECULAR_TLC_BACKEND="warpspec", CANDIDATE=trace)
                result = self.run_wrapper(env, "search.log", timeout=30)
                self.assertEqual(result.returncode, 12)
                if warning:
                    self.assertIn(f"TLC replay: unconfirmed ({warning}", result.stdout)
                else:
                    self.assertNotIn("TLC replay:", result.stdout)

    def test_real_tlc_replays_printed_integer_intervals(self) -> None:
        self.install_real_tlc()
        self.install_trace_checker()
        self.spec.write_text(
            "---- MODULE MC ----\nEXTENDS Integers, FiniteSets\nVARIABLE x\n"
            "Init == x = 1..5\nNext == x' = 1..2\nBound == Cardinality(x) > 2\n====\n"
        )
        self.config.write_text("INIT Init\nNEXT Next\nINVARIANT Bound\n")
        for last, warning in (("1..2", False), ("0..1", True), ("1..2..3", True)):
            with self.subTest(last=last):
                printed = f"State 1: <Init>\nx = 1..5\n\nState 2: <Next>\nx = {last}\n"
                trace = '{"counterexample":{"state":[[1,{"x":[1,2,3,4,5]}],[2,{"x":[1,2]}]]}}'
                env = self.env(SPECULAR_TLC_BACKEND="warpspec", CANDIDATE=trace, PRINTED=printed)
                result = self.run_wrapper(env, "search.log", timeout=30)
                self.assertEqual(result.returncode, 12)
                self.assertEqual("TLC replay: unconfirmed" in result.stdout, warning, result.stdout)

    def test_real_tlc_checks_the_given_path_and_invariant(self) -> None:
        self.install_real_tlc()
        self.install_trace_checker()
        self.spec.write_text(
            "---- MODULE MC ----\nEXTENDS Naturals\nVARIABLE x\n"
            "Init == x = 0\nNext == IF x = 0 THEN x' = 1 \\/ x' = 2 ELSE x' = x + 2\n"
            "Bound == x = 0\nLater == x < 3\nDisplay == [below |-> x < 3]\n"
            "Limit == x /= 2\nStep == x' /= 2\n====\n"
        )
        original = self.spec.read_bytes()
        for config, path, warning in (
            ("INVARIANT Bound", [0, 2], ""),  # A search stops at 0 -> 1 instead.
            ("INVARIANT Bound", [0, 0], "does not satisfy Next"),
            ("INVARIANT Bound", [1], "does not satisfy Init"),
            ("INVARIANT Bound", [0], "state 1 satisfies Bound"),
            ("INVARIANT Limit", [0, 2], "Bound is not configured"),
            ("INVARIANT Bound CONSTRAINT Limit", [0, 2], ""),  # TLC still checks this successor.
            ("INVARIANT Bound", [0, 2, 4], "already fails at state 2"),
            ("INVARIANT Later ALIAS Display", [True, True, False], "ALIAS"),
            ("INVARIANT Later", [0, 2, 4], ""),
            ("INVARIANT Later", [0, 1, 4], "step 2 -> 3 does not satisfy Next"),
            ("INVARIANT Later CONSTRAINT Limit", [0, 2, 4], "state constraint excludes state 2"),
            ("INVARIANT Later ACTION_CONSTRAINT Step", [0, 2, 4], "action constraint excludes step 1 -> 2"),
        ):
            with self.subTest(config=config, path=path):
                cfg = f"INIT Init\nNEXT Next\n{config}\n"
                self.config.write_text(cfg)
                key = "below" if "ALIAS" in config else "x"
                states = [[i, {key: v}] for i, v in enumerate(path, 1)]
                trace = json.dumps({"counterexample": {"state": states}})
                target = "Later" if "Later" in config else "Bound"
                env = self.env(SPECULAR_TLC_BACKEND="warpspec", CANDIDATE=trace, VIOLATED=target)
                result = self.run_wrapper(env, "search.log", timeout=30)
                self.assertEqual(result.returncode, 12)
                if warning:
                    self.assertIn("TLC replay: unconfirmed", result.stdout)
                    self.assertIn(warning, result.stdout)
                else:
                    self.assertNotIn("TLC replay:", result.stdout)
                self.assertEqual((self.work / "search.log.trace.json").read_text(), trace)
                self.assertEqual(self.config.read_text(), cfg)
                self.assertEqual(self.spec.read_bytes(), original)

    def test_native_backend_defaults_allow_continue_on_a_small_budget(self) -> None:
        (self.root / "scripts/tlc/backends/example.sh").write_text("prepare_backend() { prepare_native; }\n")
        (self.bin / "java").rename(self.root / "lib/example")
        result = subprocess.run(
            [str(self.root / "scripts/tlc/run_model_check.sh"), "-s", "MC.tla", "-c", "MC.cfg", "-w", "1", "-C"],
            cwd=self.work,
            env=self.env(SPECULAR_TLC_BACKEND="example"),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("this request: 2 GiB", result.stdout)
        self.assertNotIn("No errors found", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertIn("-continue", argv)
        self.assertNotIn("-checkpoint", argv)

    def test_warpspec_respects_resource_budget_and_rejects_jvm_options(self) -> None:
        (self.bin / "warpspec").symlink_to(self.bin / "java")
        env = self.env(SPECULAR_TLC_BACKEND="warpspec")
        rejected = self.run_wrapper(env, "budget.log", "-m", "4G")
        self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
        self.assertIn("result: rejected", rejected.stdout)
        for options in (("-A",), ("-C", "-k", "10"), ("-C", "-S"), ("-C", "-j", "out.json")):
            result = self.run_wrapper(env, "options.log", *options)
            self.assertEqual(result.returncode, 1)
            self.assertIn(options[0], result.stdout)
        self.assertFalse(self.java_log.exists())

    def test_native_checker_uses_installed_runtime_before_path(self) -> None:
        runtime = self.root / "installed tools"
        (runtime / "lib").mkdir(parents=True)
        for directory in ("src", "scripts"):
            (runtime / directory).symlink_to(self.root / directory)
        (self.bin / "warpspec").write_text("#!/bin/sh\nexit 99\n")
        (self.bin / "warpspec").chmod(0o755)
        shutil.copy2(self.bin / "java", runtime / "lib/warpspec")
        result = self.run_wrapper(
            self.env(SPECULAR_ROOT=str(runtime), SPECULAR_TLC_BACKEND="warpspec"), "installed.log"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.java_log.read_text().splitlines()[0], "tlc")

    def fake_statehound(self) -> Path:
        """A statehound that records its arguments and the hunter count it was given."""
        seen = self.root / "hunters.seen"
        checker = self.bin / "statehound"
        checker.write_text(
            "#!/bin/sh\n"
            f'printf \'%s\\n\' "$@" > "{self.java_log}"\n'
            f'printf \'%s\\n\' "${{STATEHOUND_HUNTERS-unset}}" > "{seen}"\n'
            f'printf \'%s\\n\' "$STATEHOUND_CACHE" > "{self.root / "cache.seen"}"\n'
            'exit "${FAKE_JAVA_EXIT:-0}"\n'
        )
        checker.chmod(0o755)
        return seen

    def test_statehound_uses_tlc_flags_without_java(self) -> None:
        (self.root / "lib/tla2tools.jar").unlink()
        seen = self.fake_statehound()
        env = self.env(SPECULAR_TLC_BACKEND="statehound", FAKE_JAVA_EXIT="12")
        result = self.run_wrapper(env, "statehound.log", "-w", "4", "-j", "my trace.json")
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        self.assertIn("Statehound Model Checking Mode", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[:3], ["-config", str(self.config), str(self.spec)])
        self.assertEqual(argv[argv.index("-workers") + 1], "4")
        self.assertIn("-deadlock", argv)
        self.assertNotIn("-checkpoint", argv)
        self.assertEqual(argv[argv.index("-dumpTrace") + 1 :][:2], ["json", "my trace.json"])
        # A JSON trace turns the hunters off, so only the search workers are reserved.
        self.assertEqual(seen.read_text().strip(), "0")
        self.assertIn("this request workers: 4 ", result.stdout)

    def test_statehound_reserves_workers_for_its_hunters(self) -> None:
        seen = self.fake_statehound()
        for workers, hunters in (("1", "1"), ("4", "2")):
            result = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND="statehound"), "hunt.log", "-w", workers)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            argv = self.java_log.read_text().splitlines()
            self.assertEqual(argv[argv.index("-workers") + 1], workers)
            self.assertEqual(seen.read_text().strip(), hunters)
            self.assertIn(f"this request workers: {int(workers) + int(hunters)} ", result.stdout)

        # A count set by the user is reserved as given; simulation runs no hunters.
        own = self.env(SPECULAR_TLC_BACKEND="statehound", STATEHOUND_HUNTERS="3")
        result = self.run_wrapper(own, "own.log", "-w", "2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(seen.read_text().strip(), "3")
        self.assertIn("this request workers: 5 ", result.stdout)
        result = self.run_wrapper(own, "sim.log", "-w", "2", "-S")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(seen.read_text().strip(), "0")
        self.assertIn("this request workers: 2 ", result.stdout)

        bad = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND="statehound", STATEHOUND_HUNTERS="two"), "bad.log")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("STATEHOUND_HUNTERS", bad.stdout)

    def test_statehound_auto_leaves_at_least_one_search_worker(self) -> None:
        seen = self.fake_statehound()
        nproc = self.bin / "nproc"
        for cpus, requested, hunters in ((1, "", 0), (2, "", 1), (6, "", 2), (3, "5", 2), (2, "0", 0)):
            with self.subTest(cpus=cpus, requested=requested):
                nproc.write_text(f"#!/bin/sh\necho {cpus}\n")
                nproc.chmod(0o755)
                env = self.env(SPECULAR_TLC_BACKEND="statehound", STATEHOUND_HUNTERS=requested)
                result = self.run_wrapper(env, "auto.log")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                argv = self.java_log.read_text().splitlines()
                self.assertEqual(argv[argv.index("-workers") + 1], str(cpus - hunters))
                self.assertEqual(seen.read_text().strip(), str(hunters))
                self.assertIn(f"this request workers: {cpus} ", result.stdout)

    def test_statehound_counts_hunters_before_admission(self) -> None:
        seen = self.fake_statehound()
        env = self.env(SPECULAR_TLC_BACKEND="statehound", SPECULAR_TLC_WORKER_LIMIT="4")
        denied = self.run_wrapper(env, "denied.log", "-w", "4")
        self.assertEqual(denied.returncode, 2, denied.stdout + denied.stderr)
        self.assertIn("aggregate workers would be 6, above 4", denied.stdout)
        self.assertFalse(seen.exists())
        accepted = self.run_wrapper(env, "accepted.log", "-w", "2")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertEqual(seen.read_text().strip(), "2")

    def test_statehound_disables_local_cache_across_engine_builds(self) -> None:
        self.fake_statehound()
        env = self.env(SPECULAR_TLC_BACKEND="statehound", STATEHOUND_CACHE="shared")
        result = self.run_wrapper(env, "cache.log", "-w", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "cache.seen").read_text().strip(), "off")

    def test_statehound_rejects_continue_checkpoints_and_jvm_options(self) -> None:
        self.fake_statehound()
        self.java_log.unlink(missing_ok=True)
        env = self.env(SPECULAR_TLC_BACKEND="statehound")
        for options in (("-C",), ("-k", "1"), ("-k", "-1"), ("-k", "bad"), ("-A",)):
            result = self.run_wrapper(env, "options.log", *options)
            self.assertEqual(result.returncode, 1)
            self.assertIn(options[0], result.stdout)
        self.assertFalse(self.java_log.exists())

    def test_preflight_selected_binary_cannot_fall_back_to_another_checker(self) -> None:
        pinned = self.root / "selected warpspec"
        shutil.copy2(self.bin / "java", pinned)
        (self.bin / "warpspec").write_text("#!/bin/sh\nexit 99\n")
        (self.bin / "warpspec").chmod(0o755)
        env = self.env(SPECULAR_TLC_BACKEND="warpspec", SPECULAR_TLC_BINARY=str(pinned))
        result = self.run_wrapper(env, "pinned.log")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pinned.unlink()
        missing = self.run_wrapper(env, "missing.log")
        self.assertEqual(missing.returncode, 1)
        self.assertIn(str(pinned), missing.stdout)

    def test_irontla_runs_without_java_and_reserves_the_search_workers(self) -> None:
        (self.root / "lib/tla2tools.jar").unlink()
        (self.bin / "java").rename(self.root / "lib/irontla")
        nproc = self.bin / "nproc"
        nproc.write_text("#!/bin/sh\necho 3\n")
        nproc.chmod(0o755)
        env = self.env(SPECULAR_TLC_BACKEND="irontla", FAKE_JAVA_EXIT="12")
        result = self.run_wrapper(env, "iron.log", "-C")
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        self.assertIn("this request workers: 3 (auto)", result.stdout)
        self.assertIn("this request: 2 GiB", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[:5], ["-config", str(self.config), str(self.spec), "-workers", "3"])
        self.assertIn("-deadlock", argv)
        self.assertIn("-continue", argv)
        self.assertNotIn("-checkpoint", argv)

    def test_irontla_uses_the_pinned_binary_and_forwards_options(self) -> None:
        pinned = self.root / "selected checker"
        (self.bin / "java").rename(pinned)
        env = self.env(
            SPECULAR_TLC_BACKEND="irontla",
            SPECULAR_TLC_BINARY=str(pinned),
            SPECULAR_IRONTLA_BIN="/stale",
            SPECULAR_IRONTLA_GPU="off",
            SPECULAR_IRONTLA_FLAGS="--compact --no-aot",
        )
        result = self.run_wrapper(env, "sim.log", "-w", "2", "-S", "-n", "3", "-p", "5")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[:3], ["--no-gpu", "--compact", "--no-aot"])
        self.assertEqual(argv[argv.index("-simulate") + 1], "num=3")
        self.assertEqual(argv[argv.index("-depth") + 1], "5")

        direct = self.env(
            SPECULAR_TLC_BACKEND="irontla", SPECULAR_IRONTLA_BIN="../selected checker", SPECULAR_IRONTLA_GPU="on"
        )
        result = self.run_wrapper(direct, "gpu.log", "-D")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[0], "--gpu")
        self.assertNotIn("-deadlock", argv)

    def test_irontla_warns_when_constraints_can_hide_invariant_violations(self) -> None:
        (self.bin / "java").rename(self.root / "lib/irontla")
        env = self.env(SPECULAR_TLC_BACKEND="irontla")
        for keyword in ("CONSTRAINT", "ACTION_CONSTRAINTS"):
            self.config.write_text(f"INIT Init NEXT Next {keyword} Limit INVARIANT Safe\n")
            result = self.run_wrapper(env, "bounded.log")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("can miss invariant violations", result.stdout)
            self.assertIn("within the constraints", result.stdout)
        self.config.write_text('\\* CONSTRAINT Limit\nCONSTANT Label = "CONSTRAINT"\nSPECIFICATION Spec\n')
        result = self.run_wrapper(env, "plain.log", "-d", "5")
        self.assertNotIn("can miss invariant violations", result.stdout)
        self.assertIn("up to depth 5", result.stdout)

    def test_irontla_rejects_unsupported_options_before_launch(self) -> None:
        (self.bin / "java").rename(self.root / "lib/irontla")
        for flags, settings, message in (
            (["-j", "trace.json"], {}, "-j"),
            (["-S", "-f", "trace"], {}, "-f"),
            (["-k", "1"], {}, "-k"),
            (["-A"], {}, "-A"),
            ([], {"SPECULAR_IRONTLA_BIN": "/nonexistent/irontla"}, "irontla"),
            ([], {"SPECULAR_IRONTLA_GPU": "bad"}, "SPECULAR_IRONTLA_GPU"),
            (["-S"], {"SPECULAR_IRONTLA_GPU": "on"}, "-S"),
            ([], {"SPECULAR_IRONTLA_FLAGS": "--version"}, "SPECULAR_IRONTLA_FLAGS"),
            ([], {"SPECULAR_IRONTLA_FLAGS": "--gpu-report"}, "SPECULAR_IRONTLA_FLAGS"),
            ([], {"SPECULAR_IRONTLA_FLAGS": "-workers 10"}, "SPECULAR_IRONTLA_FLAGS"),
        ):
            with self.subTest(flags=flags, settings=settings):
                self.java_log.unlink(missing_ok=True)
                result = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND="irontla", **settings), "bad.log", *flags)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)
                self.assertFalse(self.java_log.exists())

    def test_manyan_takes_tlc_flags_and_the_community_modules_jar(self) -> None:
        (self.root / "lib/tla2tools.jar").unlink()
        shutil.copy2(self.bin / "java", self.bin / "manyan")
        modules = self.root / "lib/CommunityModules-deps.jar"
        modules.touch()
        env = self.env(SPECULAR_TLC_BACKEND="manyan")
        result = self.run_wrapper(env, "manyan.log", "-C", "-j", "trace.json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("this request: 2 GiB", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[0], "-allow-io")
        self.assertIn("-continue", argv)
        self.assertNotIn("-checkpoint", argv)
        self.assertEqual(argv[argv.index("-dumpTrace") + 1 :][:2], ["json", "trace.json"])
        self.assertIn(f"-DTLA-Library={modules}", argv)
        rejected = self.run_wrapper(env, "checkpoint.log", "-C", "-k", "10")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("-k 0", rejected.stdout)

    def test_unknown_backend_fails_before_starting_tlc(self) -> None:
        for name in ("invalid", "../run_model_check"):
            result = self.run_wrapper(self.env(SPECULAR_TLC_BACKEND=name), "unknown.log")
            self.assertEqual(result.returncode, 1)
            self.assertIn("checker", result.stdout)
        self.assertFalse(self.java_log.exists())

    def test_explicit_worker_budget_rejects_before_java_starts(self) -> None:
        result = self.run_wrapper(self.env(SPECULAR_TLC_WORKER_LIMIT="4"), "rejected.log")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("worker limit: 4", result.stdout)
        self.assertIn("this request workers: 6 (auto)", result.stdout)
        self.assertIn("result: rejected", result.stdout)
        self.assertIn("aggregate workers would be 6, above 4", result.stdout)
        self.assertFalse(self.java_log.exists(), "Java must not start when admission is rejected")

    def test_success_preserves_jvm_memory_flags_and_workers_auto(self) -> None:
        result = self.run_wrapper(self.env(), "accepted.log")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("worker limit: unbounded (report only)", result.stdout)
        self.assertIn("this request workers: 6 (auto)", result.stdout)
        self.assertIn("result: admitted", result.stdout)
        argv = self.java_log.read_text().splitlines()
        self.assertIn("-XX:MaxDirectMemorySize=1G", argv)
        self.assertIn("-Xmx1G", argv)
        self.assertIn("-Xms1G", argv)
        self.assertEqual(argv[argv.index("-workers") + 1], "auto")
        self.assertEqual(argv[argv.index("-cp") + 1], str(self.root / "lib/tla2tools.jar"))

    def test_specular_root_relocation_uses_one_runtime_root(self) -> None:
        relocated_wrapper = self.root / "relocated/scripts/tlc/run_model_check.sh"
        relocated_wrapper.parent.mkdir(parents=True)
        relocated_wrapper.symlink_to(self.root / "scripts/tlc/run_model_check.sh")

        result = subprocess.run(
            [str(relocated_wrapper), *self.wrapper_args("relocated.log")],
            cwd=self.work,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        argv = self.java_log.read_text().splitlines()
        self.assertEqual(argv[argv.index("-cp") + 1], str(self.root / "lib/tla2tools.jar"))

    def test_tlc_exit_code_is_preserved_and_reservation_released(self) -> None:
        result = self.run_wrapper(self.env(FAKE_JAVA_EXIT="12"), "violation.log")

        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)
        ledger_file = next((self.root / "resources").glob("*/ledger.json"))
        self.assertEqual(json.loads(ledger_file.read_text())["reservations"], {})

    def test_sigkill_wrapper_keeps_surviving_tlc_reserved(self) -> None:
        gate_dir = self.root / "direct-gate"
        gate_dir.mkdir()
        env = self.env(
            FAKE_JAVA_HOLD="1",
            SPECULAR_TLC_MEMORY_LIMIT="3G",
            SPECULAR_WORK_DIR=str(gate_dir),
        )
        wrapper = subprocess.Popen(
            [str(self.root / "scripts/tlc/run_model_check.sh"), *self.wrapper_args("killed-wrapper.log")],
            cwd=self.work,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self._terminate, wrapper.pid)

        deadline = time.monotonic() + 30
        ledger_files: list[Path] = []
        while time.monotonic() < deadline:
            ledger_files = list((self.root / "resources").glob("*/ledger.json"))
            if self.java_log.exists() and ledger_files:
                break
            time.sleep(0.02)
        self.assertTrue(self.java_log.exists(), "first fake TLC did not start")
        self.assertEqual(len(ledger_files), 1)
        ledger = json.loads(ledger_files[0].read_text())
        reservations = list(ledger["reservations"].values())
        self.assertEqual(len(reservations), 1)
        tlc_pid = int(reservations[0]["pid"])
        self.addCleanup(self._terminate, tlc_pid)

        os.kill(wrapper.pid, signal.SIGKILL)
        wrapper.wait(timeout=3)
        assert wrapper.stdout is not None and wrapper.stderr is not None
        wrapper.stdout.close()
        wrapper.stderr.close()
        os.kill(tlc_pid, 0)
        live, incomplete = sg._live_pid_files(gate_dir)
        self.assertFalse(incomplete)
        self.assertIn(tlc_pid, [pid for _path, pid in live])
        self.java_log.unlink()

        rejected = self.run_wrapper(env, "after-kill-rejected.log")
        self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
        self.assertIn("active TLC reserved before request: 2 GiB", rejected.stdout)
        self.assertIn("aggregate memory would be 4 GiB, above 3 GiB", rejected.stdout)
        self.assertFalse(self.java_log.exists(), "second TLC must not start while the orphan is reserved")

    def test_timeout_watchdog_keeps_java_as_the_lease_owner(self) -> None:
        java_pid_file = self.root / "java.pid"
        env = self.env(FAKE_JAVA_HOLD="1", FAKE_JAVA_PID=str(java_pid_file))
        args = self.wrapper_args("timeout-owner.log")
        args[args.index("-t") + 1] = "1"
        wrapper = subprocess.Popen(
            [str(self.root / "scripts/tlc/run_model_check.sh"), *args],
            cwd=self.work,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            ledger_files: list[Path] = []
            while time.monotonic() < deadline:
                ledger_files = list((self.root / "resources").glob("*/ledger.json"))
                if java_pid_file.exists() and ledger_files:
                    break
                time.sleep(0.02)
            self.assertTrue(java_pid_file.exists(), "fake TLC did not start")
            self.assertEqual(len(ledger_files), 1)
            ledger = json.loads(ledger_files[0].read_text())
            reservation = next(iter(ledger["reservations"].values()))
            self.assertEqual(reservation["pid"], int(java_pid_file.read_text()))
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(wrapper.pid, signal.SIGTERM)
            wrapper.wait(timeout=5)

    def test_watchdog_death_stops_tlc_instead_of_disabling_timeout(self) -> None:
        env = self.env(FAKE_JAVA_HOLD="1")
        args = self.wrapper_args("watchdog-killed.log")
        args[args.index("-t") + 1] = "1"
        wrapper = subprocess.Popen(
            [str(self.root / "scripts/tlc/run_model_check.sh"), *args],
            cwd=self.work,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        owner_pid = 0
        try:
            deadline = time.monotonic() + 30
            watchdog_pid = 0
            while time.monotonic() < deadline:
                ledger_files = list((self.root / "resources").glob("*/ledger.json"))
                if ledger_files:
                    ledger = json.loads(ledger_files[0].read_text())
                    reservations = list(ledger["reservations"].values())
                    if reservations:
                        owner_pid = int(reservations[0]["pid"])
                listing = subprocess.run(
                    ["ps", "-A", "-ww", "-o", "pid=,ppid=,command="], capture_output=True, text=True, check=True
                ).stdout
                for line in listing.splitlines():
                    fields = line.split(None, 2)
                    if len(fields) == 3 and int(fields[1]) == wrapper.pid and "tlc_resources.py watchdog" in fields[2]:
                        watchdog_pid = int(fields[0])
                        break
                if owner_pid and watchdog_pid:
                    break
                time.sleep(0.02)
            self.assertGreater(owner_pid, 0, "TLC lease owner was not published")
            self.assertGreater(watchdog_pid, 0, "timeout watchdog was not found")

            os.kill(watchdog_pid, signal.SIGKILL)
            self.assertEqual(wrapper.wait(timeout=5), 2)
            with self.assertRaises(ProcessLookupError):
                os.kill(owner_pid, 0)
            ledger = json.loads(next((self.root / "resources").glob("*/ledger.json")).read_text())
            self.assertEqual(ledger["reservations"], {})
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(wrapper.pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                os.kill(owner_pid, signal.SIGKILL)

    def run_background(self, env: dict[str, str], log_name: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        log = self.work / log_name
        result = subprocess.run(
            [
                str(self.root / "scripts/infra/start_background.sh"),
                "-d",
                str(self.work),
                *self.wrapper_args(log_name),
            ],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result, Path(f"{log}.pid")

    def test_background_rejection_returns_nonzero_without_pid_file(self) -> None:
        result, pid_file = self.run_background(self.env(SPECULAR_TLC_WORKER_LIMIT="4"), "background-rejected.log")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("result: rejected", result.stdout)
        self.assertIn("ERROR: model check was not started.", result.stderr)
        self.assertFalse(pid_file.exists())
        self.assertFalse(self.java_log.exists(), "Java must not start when background admission is rejected")

    def test_background_auto_worker_probe_uses_tlc_script_path(self) -> None:
        result, pid_file = self.run_background(
            self.env(SPECULAR_TLC_AUTO_WORKERS="", SPECULAR_TLC_WORKER_LIMIT="4"),
            "background-probe-rejected.log",
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("this request workers: 6 (auto)", result.stdout)
        self.assertFalse(pid_file.exists())
        self.assertFalse(self.java_log.exists(), "worker probe must not start TLC")

    def test_background_success_returns_pid(self) -> None:
        result, pid_file = self.run_background(self.env(FAKE_JAVA_HOLD="1"), "background-accepted.log")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("result: admitted", result.stdout)
        self.assertIn("Process started! PID:", result.stdout)
        self.assertTrue(pid_file.is_file())
        pid = int(pid_file.read_text().strip())
        self.addCleanup(self._terminate, pid)
        os.kill(pid, 0)
        deadline = time.monotonic() + 30
        while not self.java_log.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.java_log.exists(), "admitted background TLC did not start")

    def test_stop_gate_tracks_java_owner_if_wrapper_is_sigkilled(self) -> None:
        gate_dir = self.root / "gate"
        gate_dir.mkdir()
        result, pid_file = self.run_background(
            self.env(FAKE_JAVA_HOLD="1", SPECULAR_WORK_DIR=str(gate_dir)),
            "background-owner-registry.log",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        wrapper_pid = int(pid_file.read_text())
        ledger = json.loads(next((self.root / "resources").glob("*/ledger.json")).read_text())
        owner_pid = int(next(iter(ledger["reservations"].values()))["pid"])
        self.addCleanup(self._terminate, owner_pid)
        registry = gate_dir / ".stop-gate/background-pids"
        self.assertTrue((registry / f"{wrapper_pid}.pid").is_file())
        self.assertTrue((registry / f"{owner_pid}.pid").is_file())

        os.kill(wrapper_pid, signal.SIGKILL)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            live, incomplete = sg._live_pid_files(gate_dir)
            if any(pid == owner_pid for _path, pid in live):
                break
            time.sleep(0.02)

        self.assertFalse(incomplete)
        self.assertIn(owner_pid, [pid for _path, pid in live])

    def test_background_fast_success_is_not_reported_as_failure(self) -> None:
        result, pid_file = self.run_background(self.env(), "background-fast.log")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        completed_inline = "completed successfully before background PID handoff" in result.stdout
        handed_off = "Process started! PID:" in result.stdout
        self.assertTrue(completed_inline or handed_off, result.stdout)
        if completed_inline:
            self.assertFalse(pid_file.exists())
        else:
            self.assertTrue(pid_file.is_file())
            self.addCleanup(self._terminate, int(pid_file.read_text()))

    def test_background_cancellation_during_admission_stops_unmanaged_wrapper(self) -> None:
        env = self.env(FAKE_JAVA_HOLD="1")
        scope = str(self.root / "run")
        digest = hashlib.sha256(scope.encode()).hexdigest()[:24]
        state = self.root / "resources" / digest
        state.mkdir(parents=True)
        lock = (state / "lock").open("a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        log_name = "background-cancelled.log"
        pid_file = Path(f"{self.work / log_name}.pid")
        launcher = subprocess.Popen(
            [
                str(self.root / "scripts/infra/start_background.sh"),
                "-d",
                str(self.work),
                *self.wrapper_args(log_name),
            ],
            cwd=self.work,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 30
        candidate_locks: list[Path] = []
        while time.monotonic() < deadline:
            candidate_locks = list((state / "leases").glob("*.lock"))
            if len(candidate_locks) == 1:
                break
            time.sleep(0.02)
        self.assertEqual(len(candidate_locks), 1, "owner did not create its lifetime lock before cancellation")
        orphan_lock = candidate_locks[0]
        self.assertFalse(self.java_log.exists())
        os.kill(launcher.pid, signal.SIGTERM)
        try:
            stdout, stderr = launcher.communicate(timeout=5)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        time.sleep(0.2)

        self.assertEqual(launcher.returncode, 143, stdout + stderr)
        self.assertFalse(pid_file.exists())
        self.assertFalse(self.java_log.exists(), "cancelled admission must never start Java")
        ledger_file = state / "ledger.json"
        if ledger_file.exists():
            self.assertEqual(json.loads(ledger_file.read_text())["reservations"], {})
        replacement = self.run_wrapper(self.env(), "background-after-cancel.log")
        self.assertEqual(replacement.returncode, 0, replacement.stdout + replacement.stderr)
        self.assertFalse(orphan_lock.exists())
        self.assertEqual(list((state / "leases").glob("*.lock")), [])

    @staticmethod
    def _terminate(pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
