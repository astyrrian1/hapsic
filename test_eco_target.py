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


def _make_controller(tmp_path, state_overrides=None, arg_overrides=None, eco_enabled=True):
    c = hapsic.HapsicController()
    c.states = _base_states(**(state_overrides or {}))
    c.args = {
        "recovery_path": str(tmp_path / "recovery.json"),
        "leakage_path": str(tmp_path / "leakage.json"),
        "learning_backup_path": str(tmp_path / "legacy-curve.json"),
        "natural_infiltration_cfm": 65.0,  # ~110 m3/h
        "fan_optimizer": False,
    }
    if eco_enabled is not None:
        c.args["eco_auto_target_enabled"] = eco_enabled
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
    expected_eco = round(max(35.0, min(52.0, c.max_achievable_dp)), 1)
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


def test_eco_target_never_triggers_hygienic_purge_or_standby_dryout_below_human_goal(tmp_path):
    """Critical safety guardrails: when max_achievable_dp drops below room_dp while the human goal
    is still higher, anti-dryout keeps effective_target_dp above room_dp (staying in ACTIVE_CRUISE,
    never trapping STANDBY at 0V) and NEVER enters HYGIENIC_PURGE!
    """
    # Room DP ~50.1F (70F, 50% RH), Human goal = 52.0F, cold blast drops max_achievable below room_dp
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
    assert c.max_achievable_dp < c.room_dp
    assert c.effective_target_dp >= round(c.room_dp + c.ECO_ANTI_DRYOUT_MARGIN_F, 1) - 0.05
    assert c.effective_target_dp < c.target_room_dp  # Still shed below 52.0F human goal
    assert c.fsm_state == "ACTIVE_CRUISE"  # Anti-dryout holds ACTIVE_CRUISE, never STANDBY or HYGIENIC_PURGE!
    # Also verify evaluate_fsm() guardrail directly: even if effective_target were forced well below room_dp,
    # HYGIENIC_PURGE still evaluates against human goal and never presses boost_15_min.
    c.effective_target_dp = 45.0
    c.evaluate_fsm()
    assert c.fsm_state != "HYGIENIC_PURGE"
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

    # Build a 175-tick trace covering:
    # - 65 infeasible ticks (room_dp=44F < max_ach=48F -> normal shed to 48F)
    # - 10 deeper cold ticks (room_dp=44F, max_ach=46.5F -> step down to 46.5F)
    # - 5 anti-dryout lift ticks (room_dp rises to 47.0F -> immediate lift to 48.1F)
    # - 5 small +0.3F bump ticks (room_dp=47.3F -> immediate lift to 48.4F, bypassing 0.5F step hysteresis)
    # - 5 revert-debounce +0.1F bump ticks (is_infeas=0, max_ach=54F, room_dp=47.4F -> lifts to 48.5F, stays active!)
    # - 5 anti-dryout reaches goal ticks (is_infeas=1, room_dp=51.0F -> same-tick revert preserving prev_dp)
    # - 65 infeasible re-engage + 15 non-0.1F target (11.12C = 52.016F) anti-dryout revert parity
    trace = []
    for i in range(175):
        if i < 65:
            trace.append((52.0, 48.0, 44.0, 1, 3.0, 4.61, 110.0))
        elif i < 75:
            trace.append((52.0, 46.5, 44.0, 1, 2.5, 4.61, 130.0))
        elif i < 80:
            trace.append((52.0, 46.5, 47.0, 1, 2.5, 4.61, 130.0))
        elif i < 85:
            trace.append((52.0, 46.5, 47.3, 1, 2.5, 4.61, 130.0))
        elif i < 90:
            # Revert debounce active (infeas=0), room bumps +0.1F: must lift only to 48.5F, NOT jump to 52F!
            trace.append((52.0, 54.0, 47.4, 0, 5.2, 4.61, 60.0))
        elif i < 95:
            # Infeasible again, room rises to 51.0F (within 1.1F of 52F): same-tick revert preserving prev_dp=48.5F
            trace.append((52.0, 46.5, 51.0, 1, 2.5, 4.61, 130.0))
        elif i < 160:
            # Re-engage with non-0.1F C++ target (11.12C = 52.016F)
            trace.append((11.12 * 1.8 + 32.0, 46.5, 44.0, 1, 2.5, 4.61, 130.0))
        else:
            # Room rises to 51.0F under 11.12C target: Python & C++ must revert on the exact same tick
            trace.append((11.12 * 1.8 + 32.0, 46.5, 51.0, 1, 2.5, 4.61, 130.0))

    stdin_lines = "\n".join(
        f"{(t - 32.0) / 1.8:.6f} {(m - 32.0) / 1.8:.6f} {(r - 32.0) / 1.8:.6f} {inf} {dc:.3f} {bm:.3f} {lk:.3f}"
        for (t, m, r, inf, dc, bm, lk) in trace
    ) + "\n"

    run = subprocess.run([str(binary)], input=stdin_lines, capture_output=True, text=True, check=True)
    cpp_rows = [json.loads(line) for line in run.stdout.strip().splitlines()]
    assert len(cpp_rows) == len(trace)

    py = _make_controller(tmp_path / "py")
    for idx, ((t, m, r, inf, dc, bm, lk), cpp_row) in enumerate(zip(trace, cpp_rows)):
        py.target_room_dp = t
        py.max_achievable_dp = m
        py.room_dp = r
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
        if py.eco_target_prev_dp is not None:
            cpp_prev_f = cpp_row["prev_dp_c"] * 1.8 + 32.0
            assert py.eco_target_prev_dp == pytest.approx(cpp_prev_f, abs=0.06), f"tick {idx}: prev_dp mismatch"

    # Also verify exact Python <-> C++ parity on coupled-ERV read_sensors() / max_achievable_dp across 8 regimes
    regimes = [
        # (out_t_f, out_rh, sup_t_f, sup_rh, duct_t_f, room_t_f, room_rh, flow_m3h, leak_m3h, boiler_lb_h)
        (41.7, 25.0, 61.3, 31.0, 63.0, 70.0, 46.2, 353.0, 82.0, 4.61),   # Prod 12:04 boiler-limited
        (32.2, 36.0, 59.4, 40.0, 60.9, 70.0, 46.0, 362.0, 86.4, 4.61),   # Cold winter duct-limited
        (25.0, 55.0, 59.4, 44.0, 62.1, 69.6, 45.8, 355.0, 56.5, 4.77),   # Duct-capped high eta_l
        (20.0, 40.0, 58.0, 20.0, 60.0, 70.0, 45.0, 355.0, 110.0, 4.61),  # Low eta_l clamp (0.35)
        (20.0, 40.0, 62.0, 60.0, 64.0, 70.0, 45.0, 355.0, 110.0, 4.61),  # High eta_l clamp (0.70)
        (60.0, 55.0, 64.0, 50.0, 66.0, 68.0, 45.0, 355.0, 51.0, 4.61),   # Gradient <= 1.5 g/kg fallback (0.55)
        (75.0, 70.0, 68.0, 65.0, 68.0, 70.0, 45.0, 355.0, 51.0, 4.61),   # Humid summer (outdoor_w > w_78)
        (-10.0, 30.0, 50.0, 30.0, 52.0, 70.0, 35.0, 355.0, 0.0, 4.61),   # Arctic + zero infiltration
    ]
    feas_stdin = "\n".join(
        f"{(ot - 32.0) / 1.8:.6f} {orh:.3f} {(st - 32.0) / 1.8:.6f} {srh:.3f} "
        f"{(dt - 32.0) / 1.8:.6f} {(rt - 32.0) / 1.8:.6f} {rrh:.3f} {fl:.3f} {lk:.3f} {bm:.3f}"
        for (ot, orh, st, srh, dt, rt, rrh, fl, lk, bm) in regimes
    ) + "\n"
    feas_run = subprocess.run(
        [str(binary), "--feasibility"], input=feas_stdin, capture_output=True, text=True, check=True
    )
    cpp_feas = [json.loads(line) for line in feas_run.stdout.strip().splitlines()]
    assert len(cpp_feas) == len(regimes)

    for idx, ((ot, orh, st, srh, dt, rt, rrh, fl, lk, bm), cpp_f) in enumerate(zip(regimes, cpp_feas)):
        c_p = _make_controller(
            tmp_path / f"feas_{idx}",
            state_overrides={
                "input_number.humidifier_max_capacity": bm,
                "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": ot,
                "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": orh,
                "sensor.hapsic_cleansed_supply_temp": st,
                "sensor.hapsic_cleansed_supply_rh": srh,
                "sensor.hapsic_cleansed_post_steam_temp": dt,
                "sensor.hapsic_cleansed_post_steam_rh": 55.0,
                "sensor.hapsic_room_average_temp": rt,
                "sensor.hapsic_room_average_rh": rrh,
                "sensor.hapsic_cleansed_inside_temp": rt,
                "sensor.hapsic_cleansed_inside_rh": rrh,
                "sensor.hapsic_supply_flow": fl,
                "sensor.hapsic_extract_flow": fl,
            },
            arg_overrides={"natural_infiltration_cfm": lk * 0.5886},
            eco_enabled=False,
        )
        c_p.boiler_curve[3] = bm
        c_p.boiler_curve_counts[3] = 1000
        assert c_p.read_and_validate_sensors() is True
        cpp_dp_f = cpp_f["max_achievable_c"] * 1.8 + 32.0
        assert c_p.max_achievable_dp == pytest.approx(cpp_dp_f, abs=0.05), f"regime {idx}: max_achievable_dp mismatch"
        assert c_p._last_duct_cap_78_lb_h == pytest.approx(cpp_f["duct_cap_lb_h"], abs=0.02), (
            f"regime {idx}: duct_cap_78 mismatch"
        )


def test_max_achievable_dp_accounts_for_sustained_canister_duty_cycle(tmp_path):
    """max_achievable_dp must discount peak duct/boiler capacity by SUSTAINED_DUTY_FACTOR (0.90)
    with ECO_TARGET_MARGIN_F=0.0 (no double-discounting) and closed-form coupled ERV physics."""
    assert hasattr(hapsic.HapsicController, "SUSTAINED_DUTY_FACTOR")
    assert hapsic.HapsicController.SUSTAINED_DUTY_FACTOR == pytest.approx(0.90, abs=0.01)
    assert hapsic.HapsicController.ECO_TARGET_MARGIN_F == pytest.approx(0.0, abs=0.01)

    c = _make_controller(
        tmp_path,
        state_overrides={
            "input_number.target_dew_point": 52.0,
            "sensor.hapsic_room_average_temp": 70.0,
            "sensor.hapsic_room_average_rh": 40.0,  # ~44.6F DP (< max_achievable_dp so base eco applies)
            "sensor.hapsic_cleansed_inside_temp": 70.0,
            "sensor.hapsic_cleansed_inside_rh": 40.0,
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

    # Closed-form coupled ERV duct-capped equilibrium at D=0.90 lands ~47.9F -> eco ~47.9F (no 1.0F double haircut)
    assert 47.4 <= c.max_achievable_dp <= 48.6, f"Unexpected max_achievable_dp={c.max_achievable_dp:.2f}F"
    assert c.eco_target_active is True
    assert c.effective_target_dp == pytest.approx(round(c.max_achievable_dp, 1), abs=0.05)


SITE_P_ATM = 88.6


def _calc_w_gr(temp_f, rh_pct):
    import math
    t_c = (temp_f - 32.0) * 5.0 / 9.0
    es = 0.61121 * math.exp((17.625 * t_c) / (t_c + 243.04))
    e = (rh_pct / 100.0) * es
    return (0.62198 * e / (SITE_P_ATM - e)) * 7000.0


def _rh_from_t_w(temp_f, w_gr):
    import math
    t_c = (temp_f - 32.0) * 5.0 / 9.0
    es = 0.61121 * math.exp((17.625 * t_c) / (t_c + 243.04))
    w_kg = max(1e-7, w_gr / 7000.0)
    e = (w_kg * SITE_P_ATM) / (0.62198 + w_kg)
    return max(1.0, min(100.0, 100.0 * e / es))


def _dp_from_w_gr(w_gr):
    import math
    w_kg = max(1e-7, w_gr / 7000.0)
    e = (w_kg * SITE_P_ATM) / (0.62198 + w_kg)
    ln_r = math.log(e / 0.61121)
    return (243.04 * ln_r) / (17.625 - ln_r) * 1.8 + 32.0


def test_eco_auto_target_defaults_disabled_advisory_only(tmp_path):
    """v2.18.2: eco_auto_target_enabled defaults to False (advisory-only unless opted in)
    so infeasible conditions never silently override the human's setpoint."""
    c = _make_controller(tmp_path, eco_enabled=None)
    assert c.eco_auto_target_enabled is False
    _tick(c, 80)
    assert c.is_target_infeasible is True
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)


def test_max_achievable_dp_is_invariant_to_room_dryout_with_coupled_erv(tmp_path):
    """Eliminating circular supply_w feedback: when supply_w = outdoor_w + eta_l * (room_w - outdoor_w),
    max_achievable_dp must remain invariant even if room_dp drops 4F during STANDBY."""
    out_t, out_rh = 41.7, 25.0
    sup_t, room_t = 61.3, 70.0
    out_w = _calc_w_gr(out_t, out_rh)

    for eta_l in (0.55, 0.42):
        room_w_hi = _calc_w_gr(room_t, 46.2)
        sup_rh_hi = _rh_from_t_w(sup_t, out_w + eta_l * (room_w_hi - out_w))
        c = _make_controller(
            tmp_path / f"eta_{int(eta_l * 100)}",
            state_overrides={
                "input_number.humidifier_max_capacity": 4.61,
                "input_number.target_dew_point": 52.0,
                "sensor.hapsic_supply_flow": 353.0,
                "sensor.hapsic_extract_flow": 353.0,
                "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": out_t,
                "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": out_rh,
                "sensor.hapsic_cleansed_supply_temp": sup_t,
                "sensor.hapsic_cleansed_supply_rh": sup_rh_hi,
                "sensor.hapsic_cleansed_post_steam_temp": sup_t + 1.5,
                "sensor.hapsic_cleansed_post_steam_rh": 55.0,
                "sensor.hapsic_room_average_temp": room_t,
                "sensor.hapsic_room_average_rh": 46.2,
                "sensor.hapsic_cleansed_inside_temp": room_t,
                "sensor.hapsic_cleansed_inside_rh": 46.2,
            },
            arg_overrides={"natural_infiltration_cfm": 82.0 * 0.5886},
            eco_enabled=True,
        )
        _tick(c, 5)
        dp_at_46 = c.max_achievable_dp

        # Simulate room drying from 46.2% RH down to 39.0% RH (~-4.5F DP) with coupled ERV
        room_w_lo = _calc_w_gr(room_t, 39.0)
        sup_rh_lo = _rh_from_t_w(sup_t, out_w + eta_l * (room_w_lo - out_w))
        c.states["sensor.hapsic_room_average_rh"] = 39.0
        c.states["sensor.hapsic_cleansed_inside_rh"] = 39.0
        c.states["sensor.hapsic_cleansed_supply_rh"] = sup_rh_lo
        _tick(c, 5)
        dp_at_39 = c.max_achievable_dp

        assert abs(dp_at_46 - dp_at_39) < 0.02, (
            f"Positive-feedback drift detected at eta_l={eta_l}: "
            f"46.2%->{dp_at_46:.2f}F vs 39.0%->{dp_at_39:.2f}F"
        )


@pytest.mark.parametrize("eta_l_true", [0.55, 0.45])
@pytest.mark.parametrize("init_state", ["ACTIVE_CRUISE", "STANDBY"])
def test_four_hour_coupled_erv_closed_loop_no_death_spiral(tmp_path, monkeypatch, eta_l_true, init_state):
    """REGRESSION (12:04-14:00 production plunge): 4-hour closed-loop simulation with coupled ERV
    latent recovery (supply_w = outdoor_w + eta_l * (room_w - outdoor_w)) and opt-in eco_auto_target_enabled=True.
    Must NEVER enter a STANDBY dryout death spiral or drop room RH from 46.2% -> 40.9%."""
    clock = [1700000000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    out_t, out_rh = 41.7, 25.0
    sup_t, room_t = 61.3, 70.0
    flow_m3h, leak_m3h, boiler_true = 353.0, 82.0, 4.61
    out_w = _calc_w_gr(out_t, out_rh)
    room_w = _calc_w_gr(room_t, 46.2)
    sup_rh_0 = _rh_from_t_w(sup_t, out_w + eta_l_true * (room_w - out_w))

    c = _make_controller(
        tmp_path,
        state_overrides={
            "input_number.humidifier_max_capacity": boiler_true,
            "input_number.target_dew_point": 52.0,
            "sensor.hapsic_supply_flow": flow_m3h,
            "sensor.hapsic_extract_flow": flow_m3h,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": out_t,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": out_rh,
            "sensor.hapsic_cleansed_supply_temp": sup_t,
            "sensor.hapsic_cleansed_supply_rh": sup_rh_0,
            "sensor.hapsic_cleansed_post_steam_temp": sup_t + 2.0,
            "sensor.hapsic_cleansed_post_steam_rh": sup_rh_0 + 20.0,
            "sensor.shelly0110dimg3_28372f3e866c_temperature_2": sup_t + 2.0,
            "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": sup_rh_0 + 20.0,
            "sensor.hapsic_room_average_temp": room_t,
            "sensor.hapsic_room_average_rh": 46.2,
            "sensor.hapsic_cleansed_inside_temp": room_t,
            "sensor.hapsic_cleansed_inside_rh": 46.2,
        },
        arg_overrides={"natural_infiltration_cfm": leak_m3h * 0.5886},
        eco_enabled=True,
    )
    c.fsm_state = init_state
    c.boil_achieved = init_state == "ACTIVE_CRUISE"
    c.steam_voltage = 8.0 if init_state == "ACTIVE_CRUISE" else 0.0
    c.boiler_curve = [1.8, 2.8, 3.8, boiler_true]
    c.boiler_curve_counts = [100, 100, 100, 100]

    vent_lb_h = flow_m3h * 0.5886 * 60.0 * c.RHO
    infil_lb_h = leak_m3h * 0.5886 * 60.0 * c.RHO
    air_mass_lb = 7300.0
    dt_h = 5.0 / 3600.0

    min_dp = _dp_from_w_gr(room_w)
    standby_ticks = 0
    int_a_hour2 = None
    for tick in range(2880):  # 4 hours at 5s/tick
        sup_w = out_w + eta_l_true * (room_w - out_w)
        sup_rh = _rh_from_t_w(sup_t, sup_w)
        room_rh = _rh_from_t_w(room_t, room_w)
        refill_pause = (tick % 180) < 18  # 10% realistic canister refill dead-time
        if c.steam_voltage <= 0.1 or refill_pause:
            steam_lb_h = 0.0
        else:
            steam_lb_h = boiler_true * max(0.0, min(1.0, c.steam_voltage / 10.0))
        duct_t = sup_t + (2.0 if steam_lb_h > 0 else 0.5)
        duct_rh = _rh_from_t_w(duct_t, sup_w + (steam_lb_h * 7000.0) / vent_lb_h)

        c.states["sensor.hapsic_cleansed_supply_rh"] = sup_rh
        c.states["sensor.hapsic_room_average_rh"] = room_rh
        c.states["sensor.hapsic_cleansed_inside_rh"] = room_rh
        c.states["sensor.hapsic_cleansed_post_steam_temp"] = duct_t
        c.states["sensor.hapsic_cleansed_post_steam_rh"] = duct_rh
        c.states["sensor.shelly0110dimg3_28372f3e866c_temperature_2"] = duct_t
        c.states["sensor.shelly0110dimg3_28372f3e866c_input_100_analog"] = duct_rh

        clock[0] += 5.0
        c.last_tick_ts = clock[0] - 5.0
        c.master_tick({})

        if tick == 1440:
            int_a_hour2 = c.integrator_a

        loss_lb_h = (vent_lb_h * (room_w - sup_w) + infil_lb_h * (room_w - out_w)) / 7000.0
        room_w = max(out_w, room_w + ((steam_lb_h - loss_lb_h) * dt_h * 7000.0) / air_mass_lb)
        min_dp = min(min_dp, _dp_from_w_gr(room_w))
        if c.fsm_state == "STANDBY":
            standby_ticks += 1

    end_dp = _dp_from_w_gr(room_w)
    assert standby_ticks == 0, f"Controller trapped in STANDBY for {standby_ticks * 5 / 60:.1f} min!"
    expected_floor = 48.0 if eta_l_true >= 0.55 else 47.0
    assert min_dp >= expected_floor, f"Room DP dried out to {min_dp:.2f}F (end={end_dp:.2f}F)"
    assert end_dp >= expected_floor, f"Room DP ended too low at {end_dp:.2f}F"
    if eta_l_true < 0.50:
        # Physical anti-windup must bound target_duct_dp and halt integrator_a drift once saturated
        cap_78 = c.calc_psychrometrics(c.duct_ema_t, 78.0)[0]
        assert c.target_duct_dp <= min(c.MAX_DUCT_DP, cap_78) + 0.5
        assert int_a_hour2 is not None
        assert abs(c.integrator_a - int_a_hour2) < 5.0, (
            f"Runaway integrator_a drift after saturation: hour2={int_a_hour2:.2f} -> hour4={c.integrator_a:.2f}"
        )
    assert c.target_duct_dp <= c.MAX_DUCT_DP


def test_anti_dryout_floor_bypasses_step_hysteresis_and_humid_summer_fallback(tmp_path):
    """Adversarial edge cases:
    1. A small +0.3F room_dp jump (< 0.5F step hysteresis) must immediately lift effective_target_dp
       so room_deficit stays >= 1.1F and never trips C++ 0.5F STANDBY exit.
    2. Humid summer reversed gradient (outdoor_w >= room_w) falls back cleanly to eta_l=0.55 with zero NaNs.
    """
    c = _make_controller(tmp_path, eco_enabled=True)
    c.target_room_dp = 52.0
    c.max_achievable_dp = 46.5
    c.room_dp = 47.0
    c.is_target_infeasible = True
    for _ in range(60):
        c._update_eco_target()
    assert c.eco_target_active is True
    assert c.effective_target_dp == pytest.approx(48.1, abs=0.05)

    # Small +0.3F bump (smaller than 0.5F step hysteresis) must lift immediately to 48.4F
    c.room_dp = 47.3
    c._update_eco_target()
    assert c.effective_target_dp == pytest.approx(48.4, abs=0.05)
    assert (c.effective_target_dp - c.room_dp) >= 1.05

    # During 5-min revert debounce (is_target_infeasible=False), a +0.1F room_dp bump must lift only
    # to anti_dryout_floor (48.5F), NOT jump to target_room_dp (52.0F) and bypass the revert debounce.
    c.is_target_infeasible = False
    c.max_achievable_dp = 53.0
    c.room_dp = 47.4
    c._update_eco_target()
    assert c.eco_target_active is True
    assert c.effective_target_dp == pytest.approx(48.5, abs=0.05)
    assert c.eco_feasible_ticks == 1

    # When room_dp rises within 1.1F of target_room_dp (51.0F -> floor 52.0F), eco reverts cleanly on
    # the SAME tick while preserving the real eco_target_prev_dp (48.5F, not 52.0F).
    c.is_target_infeasible = True
    c.max_achievable_dp = 46.5
    c.room_dp = 51.0
    c._update_eco_target()
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)
    assert c.eco_target_prev_dp == pytest.approx(48.5, abs=0.05)
    assert c.eco_target_last_transition == "REVERTED"

    # When room_dp >= target_room_dp (52.1F >= 52.0F), eco must NOT engage or cliff-drop to 46.5F.
    c.room_dp = 52.1
    for _ in range(65):
        c._update_eco_target()
    assert c.eco_target_active is False
    assert c.effective_target_dp == pytest.approx(52.0, abs=0.01)

    # Humid summer reversed gradient: outdoor 75F/70% RH > room 70F/45% RH
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature"] = 75.0
    c.states["sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity"] = 70.0
    c.states["sensor.hapsic_cleansed_supply_temp"] = 68.0
    c.states["sensor.hapsic_cleansed_supply_rh"] = 65.0
    c.states["sensor.hapsic_cleansed_post_steam_temp"] = 68.0
    _tick(c, 5)
    assert c.max_achievable_dp > 60.0
    assert c.is_target_infeasible is False



