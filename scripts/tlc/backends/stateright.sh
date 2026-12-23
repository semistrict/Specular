# Sourced by run_model_check.sh and validate.sh. Compiles and runs a Rust/Stateright spec crate.

_stateright_find_manifest() {
    local spec="$1"
    if [ -f "$spec" ] && [[ "$(basename "$spec")" == "Cargo.toml" || "$spec" == *.toml ]]; then
        printf '%s\n' "$spec"
        return 0
    fi
    local dir
    if [ -d "$spec" ]; then
        dir="$spec"
    elif [ -e "$spec" ]; then
        dir="$(dirname "$spec")"
    else
        return 1
    fi
    dir="$(cd "$dir" 2>/dev/null && pwd)" || return 1
    local depth=0
    while [ "$depth" -lt 4 ]; do
        if [ -f "$dir/Cargo.toml" ]; then
            printf '%s\n' "$dir/Cargo.toml"
            return 0
        fi
        local parent
        parent="$(dirname "$dir")"
        [ "$parent" != "$dir" ] || break
        dir="$parent"
        depth=$((depth + 1))
    done
    return 1
}

_stateright_build_binary() {
    local cargo_bin="$1"
    local manifest="$2"
    local stage_dir="$3"
    echo "Building Stateright spec crate: $manifest" >&2
    local spec_bin
    spec_bin="$("${SPECULAR_PYTHON:-python3}" - "$cargo_bin" "$manifest" "$stage_dir" <<'PY'
from pathlib import Path
import fcntl
import json
import os
import shutil
import subprocess
import sys

cargo_bin = sys.argv[1]
manifest = os.path.realpath(sys.argv[2])
stage_dir = Path(sys.argv[3])
stage_dir.mkdir(parents=True, exist_ok=True)

# Read package metadata (name, default-run, target_directory) directly from Cargo
# so Python needs no third-party TOML library (even on isolated Python 3.10 venvs).
meta = subprocess.run(
    [cargo_bin, "metadata", "--no-deps", "--format-version", "1", "--manifest-path", manifest],
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    errors="replace",
)
if meta.returncode != 0:
    detail = meta.stderr.strip() or f"exit {meta.returncode}"
    sys.exit(f"Error: cargo metadata failed for {manifest}: {detail}")
try:
    meta_doc = json.loads(meta.stdout)
except ValueError as exc:
    sys.exit(f"Error: invalid JSON from cargo metadata for {manifest}: {exc}")

pkg_name = None
default_run = None
for pkg in meta_doc.get("packages") or []:
    mpath = pkg.get("manifest_path")
    if isinstance(mpath, str) and os.path.realpath(mpath) == manifest:
        if isinstance(pkg.get("name"), str):
            pkg_name = pkg["name"]
        if isinstance(pkg.get("default_run"), str) and pkg["default_run"]:
            default_run = pkg["default_run"]
        break

# Hold a shared build+stage lock in the Cargo target directory (which may be a
# workspace root target/ or CARGO_TARGET_DIR) so concurrent runs cannot overwrite
# the release output between cargo exiting and staging our immutable copy.
if os.environ.get("CARGO_TARGET_DIR"):
    lock_base = Path(os.environ["CARGO_TARGET_DIR"])
elif isinstance(meta_doc.get("target_directory"), str) and meta_doc["target_directory"]:
    lock_base = Path(meta_doc["target_directory"])
else:
    lock_base = Path(manifest).parent / "target"
lock_base.mkdir(parents=True, exist_ok=True)
lock_path = lock_base / ".specular-stateright-build.lock"

build_cmd = [
    cargo_bin,
    "build",
    "--release",
    "--manifest-path",
    manifest,
    "--message-format=json-render-diagnostics",
]
if default_run:
    build_cmd.extend(["--bin", default_run])

with open(lock_path, "a+") as lock_file:
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    proc = subprocess.run(
        build_cmd,
        stdout=subprocess.PIPE,
        stderr=None,  # stream Cargo diagnostics directly to stderr
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        sys.exit(f"Error: cargo build --release failed for {manifest}.")

    matches: list[tuple[str, str]] = []
    for raw in proc.stdout.splitlines():
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if msg.get("reason") != "compiler-artifact":
            continue
        exe = msg.get("executable")
        mpath = msg.get("manifest_path")
        target = msg.get("target") or {}
        kinds = target.get("kind") or []
        if not exe or not mpath or "bin" not in kinds:
            continue
        if os.path.realpath(mpath) == manifest:
            matches.append((str(target.get("name", "")), str(exe)))

    if not matches:
        if default_run:
            sys.exit(f"Cargo did not build configured default-run binary {default_run!r} for {manifest}")
        sys.exit(f"Cargo produced no binary executable for {manifest}")
    if default_run:
        exact = [(n, e) for n, e in matches if n == default_run]
        if len(exact) != 1:
            names = ", ".join(name for name, _ in matches)
            sys.exit(
                f"Configured default-run binary {default_run!r} was not built for {manifest} (built: {names})"
            )
        chosen_name, chosen_exe = exact[0]
    elif len(matches) == 1:
        chosen_name, chosen_exe = matches[0]
    else:
        exact = [(n, e) for n, e in matches if n == pkg_name]
        if len(exact) == 1:
            chosen_name, chosen_exe = exact[0]
        else:
            names = ", ".join(name for name, _ in matches)
            sys.exit(f"Multiple binaries built for {manifest} ({names}); set default-run in Cargo.toml.")

    src = Path(chosen_exe)
    if not src.is_file():
        sys.exit(f"Built Stateright binary missing at {src}")
    staged = stage_dir / f"{chosen_name or src.name}.bin"
    shutil.copy2(src, staged)
    staged.chmod(0o755)
    print(str(staged))
PY
    )" || return 1
    if [ -z "$spec_bin" ] || [ ! -x "$spec_bin" ]; then
        echo "Error: could not stage built Stateright binary for $manifest." >&2
        return 1
    fi
    printf '%s\n' "$spec_bin"
}

_stateright_config_name() {
    local cfg="$1"
    if [ -f "$cfg" ]; then
        local explicit
        explicit="$("${SPECULAR_PYTHON:-python3}" - "$cfg" <<'PY'
from pathlib import Path
import re
import sys

try:
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
except OSError:
    sys.exit(0)
for raw in text.splitlines():
    line = raw.split("#", 1)[0].strip()
    m = re.match(r'^config\s*=\s*"([^"]+)"', line)
    if m:
        print(m.group(1))
        break
PY
        )"
        if [ -n "$explicit" ]; then
            printf '%s\n' "$explicit"
            return 0
        fi
        local base
        base="$(basename "$cfg")"
        base="${base%.toml}"
        base="${base%.cfg}"
        base="${base%.rs}"
        printf '%s\n' "$base"
        return 0
    fi
    printf '%s\n' "$cfg"
}

prepare_backend() {
    CHECKER_NAME=Stateright
    USE_TLC_FLAGS=false
    REPLAY_FORMAT=none

    if [ "$CDOT_MODE" = true ]; then
        echo "Error: -A requires the TLC JVM. Use --checker=tlc."
        return 1
    fi
    if ! [[ "${CHECKPOINT_MINUTES:-0}" =~ ^0+$ ]]; then
        echo "Error: Stateright does not support TLC checkpoint intervals (-k). Use -k 0."
        return 1
    fi

    local cargo_bin=""
    if [ -n "${SPECULAR_TLC_BINARY:-}" ]; then
        cargo_bin="$SPECULAR_TLC_BINARY"
        if [[ "$cargo_bin" != /* ]] || [ ! -f "$cargo_bin" ] || [ ! -x "$cargo_bin" ]; then
            echo "Error: cannot run the selected stateright cargo executable at $cargo_bin."
            return 1
        fi
    elif [ -n "${SPECULAR_CARGO_BIN:-}" ]; then
        cargo_bin="$SPECULAR_CARGO_BIN"
        if [ ! -f "$cargo_bin" ] || [ ! -x "$cargo_bin" ]; then
            echo "Error: SPECULAR_CARGO_BIN is not executable: $cargo_bin."
            return 1
        fi
    else
        cargo_bin="$(type -P cargo)" || {
            echo "Error: cargo not found on PATH. Install the Rust toolchain for --checker=stateright."
            return 1
        }
    fi

    local manifest
    manifest="$(_stateright_find_manifest "$SPEC_FILE")" || {
        echo "Error: cannot find Cargo.toml for Stateright spec '$SPEC_FILE'."
        return 1
    }
    local manifest_dir
    manifest_dir="$(cd "$(dirname "$manifest")" && pwd)"
    manifest="$manifest_dir/$(basename "$manifest")"

    local config_name
    config_name="$(_stateright_config_name "$CONFIG_FILE")"

    MEMORY=${MEMORY:-1G}
    OFFHEAP_MEMORY=${OFFHEAP_MEMORY:-1G}
    CHECKPOINT_MINUTES=${CHECKPOINT_MINUTES:-0}
    if [ "$WORKERS" = auto ]; then
        RESOLVED_WORKERS="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)"
        CHECKER_WORKERS="$RESOLVED_WORKERS"
    fi
    if ! [[ "$RESOLVED_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
        return 0  # The shared runner reports invalid worker counts.
    fi

    local spec_bin
    spec_bin="$(_stateright_build_binary "$cargo_bin" "$manifest" "$CONTROL_DIR")" || return 1

    local max_depth="${MAX_DEPTH:-0}"
    local sim_num="${SIMULATE_NUM:-1}"
    local sim_depth="${SIMULATE_DEPTH:-0}"

    if [ "$SIMULATE_MODE" = true ]; then
        CHECKER_CMD=("$spec_bin" simulate --config "$config_name" --workers "$CHECKER_WORKERS" --num-traces "$sim_num")
        if [ "$sim_depth" -gt 0 ]; then
            CHECKER_CMD+=(--max-depth "$sim_depth")
        fi
        if [ "$DEADLOCK_CHECK" = true ]; then
            CHECKER_CMD+=(--deadlock)
        fi
        if [ "$CONTINUE_ON_ERROR" = true ]; then
            CHECKER_CMD+=(--continue-on-error)
        fi
        if [ -n "$SIMULATE_FILE" ]; then
            CHECKER_CMD+=(--trace-file "$SIMULATE_FILE")
        fi
        if [ -n "$JSON_DUMPTRACE" ]; then
            CHECKER_CMD+=(--dump-trace-json "$JSON_DUMPTRACE")
        fi
    else
        CHECKER_CMD=("$spec_bin" check --config "$config_name" --workers "$CHECKER_WORKERS")
        if [ "$max_depth" -gt 0 ]; then
            CHECKER_CMD+=(--max-depth "$max_depth")
        fi
        if [ "$DEADLOCK_CHECK" = true ]; then
            CHECKER_CMD+=(--deadlock)
        fi
        if [ "$CONTINUE_ON_ERROR" = true ]; then
            CHECKER_CMD+=(--continue-on-error)
        fi
        if [ -n "$JSON_DUMPTRACE" ]; then
            CHECKER_CMD+=(--dump-trace-json "$JSON_DUMPTRACE")
        fi
        if [ "$max_depth" -gt 0 ]; then
            SUCCESS_MESSAGE="No errors found up to depth $max_depth"
        fi
    fi

    VIOLATION_MESSAGE="Counterexample found!"
}
