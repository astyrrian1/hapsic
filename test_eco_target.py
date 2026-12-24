"""TDD regression, integration, E2E, and C++ parity tests for HAPSIC v2.18.0
transient economic target adjustment (auto-shed & auto-revert).
"""

import json
import shutil
import subprocess
import time
from pathlib import Path

import hapsic_controller as hapsic
import pytest

import conftest  # noqa: F401

ROOT = Path(__file__).resolve().parent


def _base_states(**overrides):
    states = {
        "input_number.humidifier_max_capacity": 4.61,
        "input_number.target_dew_point": 52.0,
        "light.shelly0110dimg3_28372f3e866c": "off",
        "sensor.shelly0110dimg3_28372f3e866c_temperature_2": 66.0,
        "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": 55.0,
        "sensor.hapsic_cleansed_post_steam_temp": 66.0,
        "sensor.hapsic_cleansed_post_steam_rh": 55.0,
        "sensor.hapsic_supply_flow": 355.0,
        "sensor.hapsic_extract_flow": 355.0,
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": 20.0,
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": 40.0,
        "sensor.zehnder_comfoair_q_a4cb9c_bypass_state": 0.0,
        "sensor.hapsic_cleansed_supply_temp": 58.0,
        "sensor.hapsic_cleansed_supply_rh": 48.0,
        "sensor.hapsic_room_average_temp": 70.0,
        "sensor.hapsic_room_average_rh": 45.0,
        "sensor.hapsic_cleansed_inside_temp": 70.0,
        "sensor.hapsic_cleansed_inside_rh": 45.0,
        "input_number.hapsic_chi_ema": 1.0,
        "input_text.hapsic_boiler_curve": "",
        "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
        "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Manual (limited)",
        "sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Balanced",
        "sensor.zehnder_occupancy_policy": "Manual",
    }
    states.update(overrides)
    return states


def _make_controller(tmp_path, state_overrides=None, arg_overrides=None):
    c = hapsic.HapsicController()
    c.states = _base_states(**(state_overrides or {}))
    c.args = {
        "recovery_path": str(tmp_path / "recovery.json"),
        "leakage_path": str(tmp_path / "leakage.json"),
        "learning_backup_path": str(tmp_path / "legacy-curve.json"),
        "natural_infiltration_cfm": 65.0,  # ~110 m3/h
        "fan_optimizer": False,
    }
    if arg_overrides:
        c.args.update(arg_overrides)
    c.initialize()
    c.calls = []
    orig_call = c.call_service

    def spy_call(service, **kwargs):
        c.calls.append((service, kwargs))
        return orig_call(service, **kwargs)

    c.call_service = spy_call
    return c


def _tick(c, n=1, monkeypatch=None, clock=None):
    for _ in range(n):
        if clock is not None:
            clock[0] += 5.0
        c.last_tick_ts = time.time() - 5.0
        c.master_tick({})


def _last_telemetry(c):
    for service, kwargs in reversed(c.calls):
        if service == "mqtt/publish" and kwargs.get("topic") == "hapsic/telemetry/state":
            return json.loads(kwargs["payload"])
    raise AssertionError("No telemetry published")


def test_eco_target_engages_after_debounce_and_auto_reverts(tmp_path):
    """5-minute infeasibility engages eco target; 5-minute feasibility auto-reverts."""
    c = _make_controller(tmp_path)
    # Cold supply (58F, 48% RH) + 110 m3/h infiltration makes 52F target infeasible
    _tick(c, 59)
    assert c.is_target_infeasible is True
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)

    # Tick 60 (full 5 minutes) engages transient eco reduction
    _tick(c, 1)
    assert c.eco_target_active is True
    assert c.target_room_dp == pytest.approx(52.0, abs=0.01)  # Human goal untouched!
    expected_eco = round(max(35.0, min(52.0, c.max_achievable_dp - 1.0)), 1)
    assert c.effective_target_dp == pytest.approx(expected_eco, abs=0.05)
    assert c.effective_target_dp < c.target_room_dp
    assert c.eco_target_last_transition == "REDUCED"
    assert c.eco_target_reason in (
        "COLD_SUPPLY_AND_INFILTRATION",
        "COLD_SUPPLY_DUCT_CAP",
        "HIGH_INFILTRATION",
        "BOILER_CAPACITY",
    )

    tel = _last_telemetry(c)
    assert tel["process"]["user_target"] == pytest.approx(52.0, abs=0.01)
    assert tel["process"]["effective_target"] == pytest.approx(c.effective_target_dp, abs=0.01)
    assert tel["process"]["eco_target_active"] is True
    assert tel["process"]["eco_target_delta_f"] < 0.0
    assert tel["process"]["eco_target_reason"] == c.eco_target_reason
    assert tel["process"]["eco_target_last_transition"] == "REDUCED"

    # Now conditions warm up (70F supply, mild 50F outdoor) -> feasible again
    saved_eco = c.effective_target_dp
    c.states["sensor.hapsic_cleansed_supply_temp"] = 70.0
    c.states["sensor.hapsic_cleansed_supply_rh"] = 48.0
    c.states["sensor.hapsic_cleansed_post_steam_temp"] = 72.0
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature"] = 50.0
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity"] = 60.0

    _tick(c, 59)
    assert c.is_target_infeasible is False
    assert c.eco_target_active is True  # Still waiting out 5-min revert debounce

    _tick(c, 1)
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)
    assert c.eco_target_reason == "NONE"
    assert c.eco_target_last_transition == "REVERTED"
    assert c.eco_target_prev_dp == pytest.approx(saved_eco, abs=0.05)

    tel_rev = _last_telemetry(c)
    assert tel_rev["process"]["effective_target"] == pytest.approx(52.0, abs=0.01)
    assert tel_rev["process"]["eco_target_active"] is False
    assert tel_rev["process"]["eco_target_delta_f"] == pytest.approx(0.0, abs=0.01)
    assert tel_rev["process"]["eco_target_last_transition"] == "REVERTED"
    assert tel_rev["process"]["eco_target_prev_dp"] == pytest.approx(saved_eco, abs=0.05)


def test_eco_target_never_triggers_hygienic_purge_below_human_goal(tmp_path):
    """Critical safety guardrail: dropping eco_target below room_dp must coast to STANDBY,
    NEVER enter HYGIENIC_PURGE and blow away moisture the human actually wants!
    """
    # Room DP ~50.1F (70F, 50% RH), Human goal = 52.0F, cold blast drops max_achievable to ~46F -> eco ~45F
    c = _make_controller(
        tmp_path,
        state_overrides={
            "sensor.hapsic_room_average_temp": 70.0,
            "sensor.hapsic_room_average_rh": 50.0,
            "sensor.hapsic_cleansed_inside_temp": 70.0,
            "sensor.hapsic_cleansed_inside_rh": 50.0,
            "sensor.hapsic_cleansed_supply_temp": 55.0,
            "sensor.hapsic_cleansed_supply_rh": 45.0,
            "sensor.hapsic_cleansed_post_steam_temp": 56.0,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": 15.0,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": 35.0,
        },
        arg_overrides={"natural_infiltration_cfm": 80.0},  # ~136 m3/h windy
    )
    c.fsm_state = "ACTIVE_CRUISE"
    _tick(c, 65)

    assert c.eco_target_active is True
    assert c.room_dp > (c.effective_target_dp + 1.5)  # More than +1.0F above eco target
    assert c.room_dp < c.target_room_dp  # Still below human goal
    assert c.fsm_state == "STANDBY"  # Coasted cleanly to STANDBY, NOT HYGIENIC_PURGE!
    assert c.steam_voltage == 0.0
    # Confirm boost_15_min (purge) was never pressed
    purge_calls = [
        kw for svc, kw in c.calls
        if svc == "button/press" and kw.get("entity_id") == "button.zehnder_comfoair_q_a4cb9c_boost_15_min"
    ]
    assert purge_calls == []


def test_eco_target_reason_classification(tmp_path):
    """Verify distinct attribution for duct cap, high infiltration, both, and boiler capacity."""
    # 1. Both cold supply duct cap AND high infiltration (>= 90 m3/h)
    c_both = _make_controller(
        tmp_path / "both",
        state_overrides={
            "sensor.hapsic_cleansed_supply_temp": 56.0,
            "sensor.hapsic_cleansed_supply_rh": 45.0,
            "sensor.hapsic_cleansed_post_steam_temp": 57.0,
            "input_number.humidifier_max_capacity": 4.61,
        },
        arg_overrides={"natural_infiltration_cfm": 70.0},  # 119 m3/h
    )
    _tick(c_both, 61)
    assert c_both.eco_target_active is True
    assert c_both.eco_target_reason == "COLD_SUPPLY_AND_INFILTRATION"

    # 2. Cold supply duct cap only (low infiltration < 90 m3/h)
    c_duct = _make_controller(
        tmp_path / "duct",
        state_overrides={
            "sensor.hapsic_cleansed_supply_temp": 55.0,
            "sensor.hapsic_cleansed_supply_rh": 45.0,
            "sensor.hapsic_cleansed_post_steam_temp": 56.0,
            "input_number.target_dew_point": 54.0,
            "input_number.humidifier_max_capacity": 4.61,
        },
        arg_overrides={"natural_infiltration_cfm": 30.0},  # 51 m3/h
    )
    _tick(c_duct, 61)
    assert c_duct.eco_target_active is True
    assert c_duct.eco_target_reason == "COLD_SUPPLY_DUCT_CAP"

    # 3. High infiltration only (warm supply so boiler max < duct cap)
    c_infil = _make_controller(
        tmp_path / "infil",
        state_overrides={
            "sensor.hapsic_cleansed_supply_temp": 74.0,
            "sensor.hapsic_cleansed_supply_rh": 30.0,
            "sensor.hapsic_cleansed_post_steam_temp": 75.0,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": 10.0,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": 30.0,
            "input_number.target_dew_point": 55.0,
            "input_number.humidifier_max_capacity": 3.0,
        },
        arg_overrides={"natural_infiltration_cfm": 90.0},  # 153 m3/h
    )
    _tick(c_infil, 61)
    assert c_infil.eco_target_active is True
    assert c_infil.eco_target_reason == "HIGH_INFILTRATION"

    # 4. Boiler capacity only (warm supply, low infiltration, undersized boiler)
    c_boiler = _make_controller(
        tmp_path / "boiler",
        state_overrides={
            "sensor.hapsic_cleansed_supply_temp": 74.0,
            "sensor.hapsic_cleansed_supply_rh": 30.0,
            "sensor.hapsic_cleansed_post_steam_temp": 75.0,
            "input_number.target_dew_point": 55.0,
            "input_number.humidifier_max_capacity": 2.0,
        },
        arg_overrides={"natural_infiltration_cfm": 30.0},  # 51 m3/h
    )
    _tick(c_boiler, 61)
    assert c_boiler.eco_target_active is True
    assert c_boiler.eco_target_reason == "BOILER_CAPACITY"


def test_eco_target_user_lowering_goal_exits_cleanly_and_floor_holds(tmp_path):
    """Lowering user target below active eco target exits eco mode immediately; floor is 35F."""
    c = _make_controller(tmp_path)
    _tick(c, 61)
    assert c.eco_target_active is True
    active_eco = c.effective_target_dp

    # User lowers human target below active eco target
    c.states["input_number.target_dew_point"] = round(active_eco - 1.5, 1)
    _tick(c, 1)
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(round(active_eco - 1.5, 1), abs=0.01)
    assert c.eco_target_last_transition == "REVERTED"

    # Extreme arctic conditions must never push eco target below 35.0F safety floor
    c.states["input_number.target_dew_point"] = 52.0
    c.states["sensor.hapsic_cleansed_supply_temp"] = 42.0
    c.states["sensor.hapsic_cleansed_supply_rh"] = 30.0
    c.states["sensor.hapsic_cleansed_post_steam_temp"] = 42.0
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature"] = -5.0
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity"] = 20.0
    _tick(c, 61)
    assert c.eco_target_active is True
    assert c.effective_target_dp >= 35.0


def test_eco_target_can_be_disabled_via_config(tmp_path):
    """Setting eco_auto_target_enabled=False leaves effective_target locked to human goal."""
    c = _make_controller(tmp_path, arg_overrides={"eco_auto_target_enabled": False})
    _tick(c, 80)
    assert c.is_target_infeasible is True
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)


def test_eco_target_cpp_native_parity(tmp_path):
    """Python and C++ HapsicController must match on engage, step hysteresis, and auto-revert."""
    compiler = shutil.which("g++") or shutil.which("clang++")
    assert compiler, "C++ compiler required for native parity test"
    binary = tmp_path / "eco_target_native"
    cmd = [
        compiler,
        "-std=c++17",
        "-O2",
        f"-I{ROOT}",
        f"-I{ROOT / 'tests' / 'native' / 'include'}",
        str(ROOT / "tests" / "eco_target_native.cpp"),
        str(ROOT / "components" / "hapsic" / "hapsic.cpp"),
        "-o",
        str(binary),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Compile failed:\n{proc.stderr}"

    # Build a 140-tick trace: 65 infeasible ticks (cold supply + high infil), 10 deeper cold, 65 feasible ticks
    trace = []
    for i in range(140):
        if i < 65:
            trace.append((52.0, 48.0, 1, 3.0, 4.61, 110.0))  # target, max_ach, infeas, duct_cap, boiler, leak
        elif i < 75:
            trace.append((52.0, 46.5, 1, 2.5, 4.61, 130.0))  # deeper cold -> step down
        else:
            trace.append((52.0, 54.0, 0, 5.2, 4.61, 60.0))   # warm -> auto-revert after 60 ticks

    stdin_lines = "\n".join(
        f"{(t - 32.0) / 1.8:.6f} {(m - 32.0) / 1.8:.6f} {inf} {dc:.3f} {bm:.3f} {lk:.3f}"
        for (t, m, inf, dc, bm, lk) in trace
    ) + "\n"

    run = subprocess.run([str(binary)], input=stdin_lines, capture_output=True, text=True, check=True)
    cpp_rows = [json.loads(line) for line in run.stdout.strip().splitlines()]
    assert len(cpp_rows) == len(trace)

    py = _make_controller(tmp_path / "py")
    for idx, ((t, m, inf, dc, bm, lk), cpp_row) in enumerate(zip(trace, cpp_rows)):
        py.target_room_dp = t
        py.max_achievable_dp = m
        py.is_target_infeasible = bool(inf)
        py._last_duct_cap_78_lb_h = dc
        py._last_boiler_max_lb_h = bm
        py.natural_infiltration_cfm = lk * 0.5886
        py._update_eco_target()

        cpp_eff_f = cpp_row["effective_target_c"] * 1.8 + 32.0
        assert py.eco_target_active == cpp_row["active"], f"tick {idx}: active mismatch"
        assert py.effective_target_dp == pytest.approx(cpp_eff_f, abs=0.06), f"tick {idx}: target mismatch"
        assert py.eco_target_reason == cpp_row["reason"], f"tick {idx}: reason mismatch"
        assert py.eco_target_last_transition == cpp_row["last_transition"], f"tick {idx}: transition mismatch"


def test_max_achievable_dp_accounts_for_sustained_canister_duty_cycle(tmp_path):
    """max_achievable_dp must discount peak duct/boiler capacity by SUSTAINED_DUTY_FACTOR
    (~15% canister drain/refill dead-time) so eco_target lands at a genuinely sustainable DP."""
    assert hasattr(hapsic.HapsicController, "SUSTAINED_DUTY_FACTOR")
    assert hapsic.HapsicController.SUSTAINED_DUTY_FACTOR == pytest.approx(0.85, abs=0.01)

    c = _make_controller(
        tmp_path,
        state_overrides={
            "input_number.target_dew_point": 52.0,
            "sensor.hapsic_cleansed_room_temp": 70.0,
            "sensor.hapsic_cleansed_room_rh": 46.0,
            "sensor.hapsic_cleansed_supply_temp": 59.4,
            "sensor.hapsic_cleansed_supply_rh": 40.0,
            "sensor.hapsic_cleansed_post_steam_temp": 60.9,
            "sensor.hapsic_cleansed_post_steam_rh": 65.0,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": 32.2,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": 36.0,
            "sensor.hapsic_supply_flow": 362.0,
            "sensor.hapsic_extract_flow": 362.0,
        },
    )
    c.natural_infiltration_cfm = 86.4 * 0.5886
    _tick(c, 65)

    # Without 0.85 duty discount, 78% duct cap (~4.36 lb/h) gave max_achievable_dp ~49.6F -> eco 48.6F.
    # With 0.85 duty discount (~3.71 lb/h sustained), max_achievable_dp lands ~47.4F -> eco ~46.4F.
    assert 46.5 <= c.max_achievable_dp <= 48.2, f"Unexpected max_achievable_dp={c.max_achievable_dp:.2f}F"
    assert c.eco_target_active is True
    assert 45.5 <= c.effective_target_dp <= 47.2, f"Unexpected effective_target_dp={c.effective_target_dp:.2f}F"

