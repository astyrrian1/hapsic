#!/bin/bash
set -euo pipefail

# ==========================================
# HAPSIC LOCAL PRESUBMIT VALIDATION
# ==========================================
# Run this before pushing to GitHub. It executes all offline tests
# and optionally runs live MQTT tests if both units are online.
#
# Usage:
#     bash run_presubmit.sh          # Offline only
#     bash run_presubmit.sh --live   # Offline + live MQTT tests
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

case "${1:-}" in
  ""|--live|--native|--firmware|--desk|--production) mode="${1:-}" ;;
  *) echo "Usage: $0 [--live|--native|--firmware|--desk|--production]" >&2; exit 2 ;;
esac
[[ $# -le 1 ]] || exit 2

echo "========================================="
echo "  HAPSIC LOCAL PRESUBMIT VALIDATION"
echo "========================================="

run_native() {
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
    $CLANG_FMT --dry-run --Werror components/hapsic/*.cpp components/hapsic/*.h components/hapsic_diagnostics/*.h tests/diagnostic_native.cpp tests/diagnostic_control_native.cpp tests/legacy_replay_native.cpp tests/duct_recovery_native.cpp tests/anti_cycling_native.cpp
    echo "✓ C++ formatting clean."
  else
    echo "⚠ clang-format not found. Install requirements-dev.txt"
    exit 1
  fi

  echo "=== Python Regression Suite (pytest) ==="
  python3 -m pytest -q

  bash run_all_tests.sh --scenarios
}

run_firmware() {
  # Use the component's exact pin even after ESPHome clears its build tree.
  local dependency
  dependency=$(sed -n 's/.*"\(https:\/\/github.com\/m5stack\/M5GFX.git#[0-9a-f]*\)".*/\1/p' components/hapsic/__init__.py)
  # shellcheck source=scripts/cache_m5gfx.sh
  source scripts/cache_m5gfx.sh "${dependency%#*}" "${dependency#*#}"

  # Cache only C/C++ compilation. Preserve existing extra scripts or explicit opt-outs.
  if command -v ccache >/dev/null && [[ -z ${CCACHE_DISABLE:-} && -z ${PLATFORMIO_EXTRA_SCRIPTS:-} ]]; then
    export PLATFORMIO_EXTRA_SCRIPTS="pre:$PWD/scripts/cache_compile.py"
    export CCACHE_DIR="${CCACHE_DIR:-$HOME/.cache/hapsic/ccache}"
    export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-2G}"
    export CCACHE_COMPILERCHECK=content
    if [[ -n ${RUNNER_TEMP:-} ]]; then
      export CCACHE_STATSLOG="$RUNNER_TEMP/hapsic-ccache.log"
      trap 'ccache --show-log-stats || true' EXIT
    fi
  fi
  if [[ "$mode" != --production ]]; then
    esphome config stamplc_desk.yaml > /dev/null
    esphome config stamplc_desk_diagnostics.yaml > /dev/null
    esphome clean stamplc_desk.yaml
    esphome compile stamplc_desk.yaml
    esphome clean stamplc_desk_diagnostics.yaml
    esphome compile stamplc_desk_diagnostics.yaml
  fi
  if [[ "$mode" != --desk ]]; then
    esphome config stamplc_diagnostics.yaml > /dev/null
    esphome clean stamplc_diagnostics.yaml
    esphome compile stamplc_diagnostics.yaml
    bash verify.sh
  fi
}

# CI can run the three groups simultaneously. Local runs and hooks always
# cover all groups. Do not call these functions in an &&/|| list (Bash errexit).
if [[ -z "$mode" || "$mode" == --native || "$mode" == --live ]]; then
  run_native
fi
if [[ "$mode" != --native ]]; then
  run_firmware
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
