#!/bin/bash
set -euo pipefail

# ==========================================
# HAPSIC LOCAL PRESUBMIT VALIDATION
# ==========================================
# Run this before pushing to GitHub. It executes all offline tests
# and optionally runs live MQTT tests if both units are online.
#
# Usage:
#     bash run_presubmit.sh                  # Fast local presubmit (parallel + incremental firmware)
#     bash run_presubmit.sh --clean          # Full clean firmware rebuilds (also automatic when CI=true)
#     bash run_presubmit.sh --live           # Offline + live MQTT tests
#     bash run_presubmit.sh --native         # Lint + pytest + native C++ scenarios only
#     bash run_presubmit.sh --firmware       # All 4 firmware targets only
#     bash run_presubmit.sh --desk           # Desk firmware targets only
#     bash run_presubmit.sh --production     # Production firmware targets only
#
# Prerequisites:
#     Follow SETUP.md to install .venv and .venv-firmware and the pre-push hook.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
VENV_DIR="$SCRIPT_DIR/.venv"

if [[ ! -f "$VENV_DIR/bin/activate" ]]; then
  echo "Missing test environment; follow SETUP.md to install both toolchains."
  exit 1
fi
source "$VENV_DIR/bin/activate"

export PATH="$SCRIPT_DIR/scripts:$PATH"

if [[ "$(git config --get core.hooksPath || true)" != ".githooks" ]]; then
  echo "Install the required pre-push gate: git config core.hooksPath .githooks"
  exit 1
fi

mode=""
clean_firmware=0
if [[ -n "${CI:-}" || "${HAPSIC_PRESUBMIT_CLEAN:-0}" == "1" ]]; then
  clean_firmware=1
fi

for arg in "$@"; do
  case "$arg" in
    --live|--native|--firmware|--desk|--production)
      if [[ -n "$mode" ]]; then
        echo "Usage: $0 [--live|--native|--firmware|--desk|--production] [--clean]" >&2
        exit 2
      fi
      mode="$arg"
      ;;
    --clean)
      clean_firmware=1
      ;;
    *)
      echo "Usage: $0 [--live|--native|--firmware|--desk|--production] [--clean]" >&2
      exit 2
      ;;
  esac
done

export HAPSIC_PRESUBMIT_CLEAN="$clean_firmware"

use_parallel=0
if [[ -z "${CI:-}" && -z "${HAPSIC_PRESUBMIT_SERIAL:-}" ]]; then
  use_parallel=1
fi

JOB_TMP=""
CCACHE_LOG_ENABLED=0
cleanup() {
  if [[ "$CCACHE_LOG_ENABLED" -eq 1 ]]; then
    ccache --show-log-stats || true
  fi
  if [[ -n "$JOB_TMP" && -d "$JOB_TMP" ]]; then
    rm -rf "$JOB_TMP"
  fi
}
trap cleanup EXIT

echo "========================================="
echo "  HAPSIC LOCAL PRESUBMIT VALIDATION"
echo "========================================="

discard_firmware_binaries() {
  local build_dir
  for build_dir in "$@"; do
    rm -f \
      "$build_dir"/.pioenvs/*/firmware.bin \
      "$build_dir"/.pioenvs/*/firmware.elf \
      "$build_dir"/.pioenvs/*/firmware.factory.bin \
      "$build_dir"/.pioenvs/*/firmware.ota.bin
  done
}

run_lint() {
  # 1. Lint: Python (ruff)
  echo ""
  echo "=== 1. Python Lint (ruff) ==="
  if command -v ruff &> /dev/null; then
    ruff check .
    echo "✓ Python lint clean."
  else
    echo "⚠ ruff not installed. Run: pip install -r requirements-dev.txt"
    exit 1
  fi

  # 2. Lint: C++ (clang-format)
  CLANG_FMT="$(command -v clang-format || true)"
  echo ""
  echo "=== 2. C++ Format Check (clang-format) ==="
  if [[ -x "$CLANG_FMT" ]]; then
    $CLANG_FMT --dry-run --Werror components/hapsic/*.cpp components/hapsic/*.h components/hapsic_diagnostics/*.h tests/diagnostic_native.cpp tests/diagnostic_control_native.cpp tests/legacy_replay_native.cpp tests/duct_recovery_native.cpp tests/anti_cycling_native.cpp tests/fan_optimizer_native.cpp tests/adaptive_leakage_native.cpp
    echo "✓ C++ formatting clean."
  else
    echo "⚠ clang-format not found. Install requirements-dev.txt"
    exit 1
  fi
}

run_pytest_suite() {
  echo "=== Python Regression Suite (pytest) ==="
  python3 -m pytest -q
}

run_scenarios_suite() {
  bash run_all_tests.sh --scenarios
}

enable_ccache() {
  # Cache only C/C++ compilation. Preserve existing extra scripts or explicit opt-outs.
  if command -v ccache >/dev/null && [[ -z ${CCACHE_DISABLE:-} && -z ${PLATFORMIO_EXTRA_SCRIPTS:-} ]]; then
    export PLATFORMIO_EXTRA_SCRIPTS="pre:$PWD/scripts/cache_compile.py"
    export CCACHE_DIR="${CCACHE_DIR:-$HOME/.cache/hapsic/ccache}"
    export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-2G}"
    export CCACHE_COMPILERCHECK=content
    if [[ -n ${RUNNER_TEMP:-} ]]; then
      export CCACHE_STATSLOG="$RUNNER_TEMP/hapsic-ccache.log"
      CCACHE_LOG_ENABLED=1
    fi
  elif [[ -z ${CCACHE_DISABLE:-} && -z ${PLATFORMIO_EXTRA_SCRIPTS:-} ]]; then
    echo "Tip: install ccache to accelerate clean firmware rebuilds."
  fi
}

prepare_firmware_env() {
  # Use the component's exact pin even after ESPHome clears its build tree.
  local dependency
  dependency=$(sed -n 's/.*"\(https:\/\/github.com\/m5stack\/M5GFX.git#[0-9a-f]*\)".*/\1/p' components/hapsic/__init__.py)
  # shellcheck source=scripts/cache_m5gfx.sh
  source scripts/cache_m5gfx.sh "${dependency%#*}" "${dependency#*#}"

  enable_ccache

  if [[ "$clean_firmware" -eq 1 ]]; then
    echo "Firmware build mode: clean (CI / --clean)"
  else
    echo "Firmware build mode: incremental local (stale binaries discarded; pass --clean for full rebuild)"
  fi

  # Validate YAML configs upfront (fast-fail and warms external_components safely before parallel compiles).
  if [[ "$mode" != --production ]]; then
    esphome config stamplc_desk.yaml > /dev/null
    esphome config stamplc_desk_diagnostics.yaml > /dev/null
  fi
  if [[ "$mode" != --desk ]]; then
    esphome config stamplc_diagnostics.yaml > /dev/null
  fi
}

run_two_targets() {
  local name1=$1 fn1=$2 name2=$3 fn2=$4
  local pio_jobs="${PLATFORMIO_RUN_JOBS:-1}"
  if [[ -z "${HAPSIC_PRESUBMIT_SERIAL:-}" && -z "${HAPSIC_INNER_SERIAL:-}" && "$pio_jobs" =~ ^[0-9]+$ && "$pio_jobs" -ge 2 ]]; then
    local half=$(( pio_jobs / 2 ))
    (( half < 1 )) && half=1
    local inner_tmp
    inner_tmp="$(mktemp -d)"
    echo "=== Building $name1 and $name2 in parallel (jobs=$half each) ==="
    (
      export PLATFORMIO_RUN_JOBS="$half"
      export ESPHOME_DEFAULT_COMPILE_PROCESS_LIMIT="$half"
      export PLATFORMIO_CACHE_DIR="$inner_tmp/pio-$name1"
      "$fn1"
    ) >"$inner_tmp/$name1.log" 2>&1 &
    local pid1=$!
    (
      export PLATFORMIO_RUN_JOBS="$half"
      export ESPHOME_DEFAULT_COMPILE_PROCESS_LIMIT="$half"
      export PLATFORMIO_CACHE_DIR="$inner_tmp/pio-$name2"
      "$fn2"
    ) >"$inner_tmp/$name2.log" 2>&1 &
    local pid2=$!
    local rc1=0 rc2=0
    wait "$pid1" || rc1=$?
    wait "$pid2" || rc2=$?
    echo "--- Firmware target: $name1 (exit $rc1) ---"
    cat "$inner_tmp/$name1.log"
    echo "--- Firmware target: $name2 (exit $rc2) ---"
    cat "$inner_tmp/$name2.log"
    rm -rf "$inner_tmp"
    [[ "$rc1" -eq 0 ]] || return "$rc1"
    [[ "$rc2" -eq 0 ]] || return "$rc2"
  else
    "$fn1"
    "$fn2"
  fi
}

build_desk_standard() {
  if [[ "$clean_firmware" -eq 1 ]]; then
    esphome clean stamplc_desk.yaml
  else
    discard_firmware_binaries ".esphome/build/hapsic-desk"
  fi
  esphome compile stamplc_desk.yaml
}

build_desk_diagnostics() {
  if [[ "$clean_firmware" -eq 1 ]]; then
    esphome clean stamplc_desk_diagnostics.yaml
  else
    discard_firmware_binaries ".esphome/.esphome/build/hapsic-desk-diagnostics" ".esphome/build/hapsic-desk-diagnostics"
  fi
  esphome compile stamplc_desk_diagnostics.yaml
}

build_prod_diagnostics() {
  if [[ "$clean_firmware" -eq 1 ]]; then
    esphome clean stamplc_diagnostics.yaml
  else
    discard_firmware_binaries ".esphome/.esphome/build/hapsic-production-diagnostics" ".esphome/build/hapsic-production-diagnostics"
  fi
  esphome compile stamplc_diagnostics.yaml
}

build_prod_standard() {
  bash verify.sh
}

run_desk_firmware() {
  run_two_targets "desk" build_desk_standard "desk-diagnostics" build_desk_diagnostics
}

run_production_firmware() {
  run_two_targets "production-diagnostics" build_prod_diagnostics "production" build_prod_standard
}

# Run fast lint synchronously so syntax/format errors fail immediately.
if [[ -z "$mode" || "$mode" == --native || "$mode" == --live ]]; then
  run_lint
fi

# Prepare shared firmware caches and validate configs before launching builds.
if [[ "$mode" != --native ]]; then
  prepare_firmware_env
else
  enable_ccache
fi

# Build the list of independent jobs to execute for this mode.
jobs=()
if [[ -z "$mode" || "$mode" == --native || "$mode" == --live ]]; then
  jobs+=(pytest scenarios)
fi
if [[ "$mode" != --native ]]; then
  if [[ "$mode" != --production ]]; then
    jobs+=(desk)
  fi
  if [[ "$mode" != --desk ]]; then
    jobs+=(production)
  fi
fi

if [[ "$use_parallel" -eq 1 && ${#jobs[@]} -gt 1 ]]; then
  JOB_TMP="$(mktemp -d)"
  # Cap per-job PlatformIO concurrency when both firmware groups run simultaneously.
  if [[ -z "${PLATFORMIO_RUN_JOBS:-}" && -z "${ESPHOME_DEFAULT_COMPILE_PROCESS_LIMIT:-}" ]]; then
    ncpu="$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)"
    per_job=$(( ncpu / 2 ))
    (( per_job < 2 )) && per_job=2
    export PLATFORMIO_RUN_JOBS="$per_job"
    export ESPHOME_DEFAULT_COMPILE_PROCESS_LIMIT="$per_job"
  fi

  echo ""
  echo "=== Running ${#jobs[@]} independent stages in parallel: ${jobs[*]} ==="
  pids=()
  for job in "${jobs[@]}"; do
    log="$JOB_TMP/$job.log"
    case "$job" in
      pytest)
        ( run_pytest_suite ) >"$log" 2>&1 &
        ;;
      scenarios)
        ( run_scenarios_suite ) >"$log" 2>&1 &
        ;;
      desk)
        (
          export HAPSIC_INNER_SERIAL=1
          if [[ "$clean_firmware" -eq 1 ]]; then
            export PLATFORMIO_CACHE_DIR="$JOB_TMP/pio-cache-desk"
          fi
          run_desk_firmware
        ) >"$log" 2>&1 &
        ;;
      production)
        (
          export HAPSIC_INNER_SERIAL=1
          if [[ "$clean_firmware" -eq 1 ]]; then
            export PLATFORMIO_CACHE_DIR="$JOB_TMP/pio-cache-production"
          fi
          run_production_firmware
        ) >"$log" 2>&1 &
        ;;
    esac
    pids+=($!)
  done

  failed_jobs=()
  first_rc=0
  for i in "${!jobs[@]}"; do
    job="${jobs[$i]}"
    pid="${pids[$i]}"
    rc=0
    wait "$pid" || rc=$?
    echo ""
    echo "--- Stage: $job (exit $rc) ---"
    cat "$JOB_TMP/$job.log"
    if [[ "$rc" -ne 0 ]]; then
      failed_jobs+=("$job")
      if [[ "$first_rc" -eq 0 ]]; then
        first_rc="$rc"
      fi
    fi
  done

  if [[ "$first_rc" -ne 0 ]]; then
    echo ""
    echo "❌ Failed stages: ${failed_jobs[*]}" >&2
    exit "$first_rc"
  fi
else
  for job in "${jobs[@]}"; do
    case "$job" in
      pytest) run_pytest_suite ;;
      scenarios) run_scenarios_suite ;;
      desk) run_desk_firmware ;;
      production) run_production_firmware ;;
    esac
  done
fi

if [[ "$mode" == --live ]]; then
  echo ""
  echo "=== 6. Live Mode D: Component Parity ==="
  python3 test_component_parity.py
  echo "✓ Component parity tests passed."

  echo ""
  echo "=== 7. Live Mode C: Shadow Integrator ==="
  python3 test_shadow_integrator.py
  echo "✓ Shadow integrator tests passed."
fi

echo ""
echo "========================================="
echo "✅ PRESUBMIT VALIDATION COMPLETE"
echo "========================================="
exit 0
