#!/bin/bash
set -e # Exit immediately if any command returns a non-zero status

# ==========================================
# HAPSIC ENTERPRISE TEST SUITE (CI RUNNER)
# ==========================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
VENV_DIR="$SCRIPT_DIR/.venv"

if [[ ! -f "$VENV_DIR/bin/activate" ]]; then
  echo "Missing test environment; follow SETUP.md to install both toolchains."
  exit 1
fi
source "$VENV_DIR/bin/activate"
export PATH="$SCRIPT_DIR/scripts:$PATH"

# The full presubmit already runs pytest and owns all four firmware builds.
# Direct invocation still verifies production and discovers every regression.
case "${1:-}" in
  "") bash verify.sh; python3 -m pytest -q ;;
  --scenarios) ;;
  *) exit 2 ;;
esac

echo "=== 2. Generating Deterministic Test CSV Database ==="
python3 scenario_builder.py

echo "=== 3. Executing Python Native PRD Reference Traces ==="
python3 scenario_tester.py > python_scenarios.txt
echo "✓ Python Hapsic PRD state machine validated cleanly."

echo "=== 4. Executing Python Standard Simulation Compare ==="
python3 run_compare.py > python_sim_output.txt
echo "✓ Python Hapsic PID / FSM loops ran without trace exceptions."

echo "=== 5. Building & Executing C++ Physical ESPHome Simulation ==="
bash run_cpp.sh
echo "✓ C++ Simulation Binary Execution Successful."

# Verification check of the output
if grep -q "SCENARIO SIMULATION STARTED" cpp_scenarios.txt; then
  echo "✓ C++ output logs successfully recorded."
else
  echo "❌ C++ Firmware Simulator failed to output properly. Log dump:"
  cat cpp_scenarios.txt
  exit 1
fi

echo "=== 6. Validating Native Telemetry Emplacements ==="
if grep -q "Sim Total CFM Loss" cpp_scenarios.txt; then
  echo "✓ Native ESP32 API Telemetry successfully published to dummy sensor (Sim Total CFM Loss)."
else
  echo "❌ ESP32 telemetry failed to publish. Check mapped sensor or hapsic.cpp mappings."
  cat cpp_scenarios.txt | grep "Sending state" || true
  exit 1
fi

echo "=== 7. Unit Tests — Unit Conversions ==="
python3 test_unit_conversions.py
echo "✓ All unit conversion boundaries validated."

echo "=== 8. Unit Tests — Psychrometrics ==="
python3 test_psychrometrics.py
echo "✓ All psychrometric formulas validated."

echo "=== 9. Unit Tests — Sensor Fallback ==="
python3 test_sensor_fallback.py
echo "✓ All sensor fallback/cache paths validated."

echo "=== 10. Unit Tests — Output Safety ==="
python3 test_output_safety.py
echo "✓ All voltage safety invariants validated."

echo "=== 11. Integration Tests — FSM Transitions ==="
python3 test_fsm_transitions.py
echo "✓ All FSM state transitions validated."

echo "=== 12. Regression Tests — Infeasibility Hysteresis ==="
python3 test_infeasibility_hysteresis.py
echo "✓ All infeasibility hysteresis deadband tests validated."

echo "=== 13. System Tests — Offline Cross-Platform Parity ==="
python3 test_offline_parity.py
echo "✓ Python/C++ offline parity validated."

echo "=== 14. System Tests — Telemetry Integrity ==="
python3 test_telemetry_integrity.py
echo "✓ Telemetry reporting layer validated."

echo "=== 15. Independent diagnostics, native serialized replay, and consumer contracts ==="
python3 verify_diagnostic_control.py
python3 verify_legacy_control.py

echo "========================================="
echo "✅ ALL CI PIPELINE TESTS COMPLETED AND PASSED."
echo "========================================="
exit 0
