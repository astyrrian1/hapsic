"""Strict TDD regression, Python/C++ parity, and consumer tests for v2.19.1 codebase audit fixes."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import hapsic_controller as hp
import pytest
import yaml
from jinja2 import Environment

from test_legacy_consumers import HomeAssistantLoader, is_number, rendered

ROOT = Path(__file__).resolve().parent


def make_controller(tmp_path, states_override=None, args_override=None):
    c = hp.HapsicController()
    c.args = {
        "mqtt_namespace": "mqtt",
        "eco_auto_target_enabled": True,
        "recovery_path": str(tmp_path / "recovery.json"),
        "learning_backup_path": str(tmp_path / "backup.json"),
        "leakage_path": str(tmp_path / "leakage.json"),
        **(args_override or {}),
    }
    c.states = {
        "input_number.target_dew_point": "50.0",
        "input_number.humidifier_max_capacity": "4.61",
        "input_number.hapsic_chi_ema": "1.0",
        "input_text.hapsic_boiler_curve": "",
        "sensor.hapsic_room_average_temp": "68.0",
        "sensor.hapsic_room_average_rh": "35.0",
        "sensor.hapsic_cleansed_inside_temp": "68.0",
        "sensor.hapsic_cleansed_inside_rh": "35.0",
        "sensor.hapsic_cleansed_supply_temp": "62.6",
        "sensor.hapsic_cleansed_supply_rh": "32.0",
        "sensor.hapsic_cleansed_post_steam_temp": "64.0",
        "sensor.hapsic_cleansed_post_steam_rh": "55.0",
        "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": "55.0",
        "sensor.hapsic_sampled_duct_rh": "55.0",
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": "32.0",
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": "50.0",
        "sensor.hapsic_supply_flow": "355.0",
        "sensor.hapsic_extract_flow": "355.0",
        "sensor.zehnder_comfoair_q_a4cb9c_bypass_state": "0.0",
        "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
        "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Manual (limited)",
        "sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Balanced",
        "sensor.zehnder_occupancy_policy": "Manual",
        c.SHELLY_LIGHT_ENTITY: "off",
    }
    if states_override:
        c.states.update(states_override)
    wind_attrs = c.states.pop("_wind_attrs", None)
    weather_state = c.states.pop("_weather_state", "clear-night")

    c.calls = []
    c.packets = []

    def _get_state(entity, attribute=None, **kw):
        if entity == "weather.kama":
            if wind_attrs is None:
                return None
            if attribute is None:
                return weather_state
            return wind_attrs.get(attribute)
        if entity == "input_text.hapsic_boiler_curve" and attribute == "max":
            return 255
        if attribute == "all":
            val = c.states.get(entity)
            return {"state": val, "last_updated": 1000.0, "attributes": {"sampled_at": 1000.0}}
        if attribute is not None:
            return None
        return c.states.get(entity)

    def _call_service(svc, **kw):
        c.calls.append((svc, kw))
        if svc == "mqtt/publish" and kw.get("topic") == "hapsic/telemetry/state":
            c.packets.append(json.loads(kw["payload"]))

    c.get_state = _get_state
    c.call_service = _call_service
    c.log = MagicMock()
    c.run_every = MagicMock()
    c.run_in = MagicMock()
    c.initialize()
    return c


def test_item1_duty_factor_piecewise_interpolation_warm_reheat_and_low_capacity(tmp_path):
    """1. Continuous piecewise-linear _expected_steam_at_voltage(), 180s post-0V reheat settle,
    and theo_grains <= 100 skip guard."""
    c = make_controller(tmp_path / "interp")
    c.MAX_CAPACITY = 4.80
    c.boiler_curve = [1.60, 2.50, 3.60, 4.50]
    c.boiler_curve_counts = [100, 100, 100, 100]

    assert c._expected_steam_at_voltage(3.4) == pytest.approx(0.0)
    assert c._expected_steam_at_voltage(3.5) == pytest.approx(1.60)
    assert c._expected_steam_at_voltage(4.0) == pytest.approx(1.90)  # NOT flat 2.50!
    assert c._expected_steam_at_voltage(5.0) == pytest.approx(2.50)
    assert c._expected_steam_at_voltage(6.0) == pytest.approx(3.05)  # NOT flat 3.60!
    assert c._expected_steam_at_voltage(7.0) == pytest.approx(3.60)
    assert c._expected_steam_at_voltage(8.0) == pytest.approx(4.05)  # NOT flat 4.50!
    assert c._expected_steam_at_voltage(9.0) == pytest.approx(4.50)
    assert c._expected_steam_at_voltage(9.5) == pytest.approx(4.75)  # 4.50 * 9.5/9.0 <= 4.80
    c.MAX_CAPACITY = 4.60
    assert c._expected_steam_at_voltage(9.5) == pytest.approx(4.60)  # capped by max_cap

    # Untrained [0, 0, 0, 0] falls back to linear effective max capacity
    cu = make_controller(tmp_path / "untrained")
    cu.MAX_CAPACITY = 4.60
    cu.chi_ema = 1.0
    cu.boiler_curve = [0.0, 0.0, 0.0, 0.0]
    cu.boiler_curve_counts = [0, 0, 0, 0]
    assert cu._expected_steam_at_voltage(5.0) == pytest.approx(2.30)

    # Partially trained [0, 100, 0, 0] (only 5.0V anchor = 2.50 lb/h) & [100, 0, 0, 100] (3.5V=1.60, 9.0V=4.50)
    cu.MAX_CAPACITY = 5.00
    cu.boiler_curve = [0.0, 2.50, 0.0, 0.0]
    cu.boiler_curve_counts = [0, 100, 0, 0]
    assert cu._expected_steam_at_voltage(4.0) == pytest.approx(2.50 * (4.0 / 5.0))
    assert cu._expected_steam_at_voltage(7.0) == pytest.approx(2.50 * (7.0 / 5.0))
    cu.boiler_curve = [1.60, 0.0, 0.0, 4.50]
    cu.boiler_curve_counts = [100, 0, 0, 100]
    assert cu._expected_steam_at_voltage(6.25) == pytest.approx(3.05)

    # run_diagnostics() uses interpolated _expected_steam_at_voltage() when _last_measured_steam <= 0
    c.MAX_CAPACITY = 4.80
    c.supply_flow = 355.0
    c.room_w = 35.0
    c.supply_w = 28.0
    c.outdoor_w = 15.0
    c.boil_achieved = False
    c.steam_voltage = 4.0
    c.run_diagnostics()
    assert c.calc_effective_steam == pytest.approx(1.90)

    # Legitimate 78% duct-RH step-downs (4.0V and 8.0V) stay at 0.90 duty
    c.MAX_CAPACITY = 4.80
    c.fsm_state = "ACTIVE_CRUISE"
    c.boil_achieved = True
    c.stasis_active = False
    c.duct_temp_fallback_active = False
    c.supply_flow = 355.0
    c.room_dp = 45.0
    c.target_room_dp = 50.0
    for i in range(720):
        c.steam_voltage = 4.0 if i < 360 else 8.0
        c._last_measured_steam = 1.90 if i < 360 else 4.05
        c._update_observed_duty_factor()
    assert c.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    # Post-0V 180s ramp-up settle window after >=60s (12 ticks) pause
    cr = make_controller(tmp_path / "reheat")
    cr.fsm_state = "ACTIVE_CRUISE"
    cr.boil_achieved = True
    cr.stasis_active = False
    cr.duct_temp_fallback_active = False
    cr.supply_flow = 355.0
    cr.dt = 5.0
    cr.room_dp = 45.0
    cr.target_room_dp = 50.0
    cr.steam_voltage = 5.0
    cr._last_measured_steam = 2.5
    for _ in range(400):
        cr._update_observed_duty_factor()
    assert cr.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    cr.steam_voltage = 0.0
    cr._last_measured_steam = 0.0
    for i in range(60):
        cr.zero_volt_ticks = i + 1
        cr._update_observed_duty_factor()
    n_before = len(cr._duty_ratios)

    # Warm restart 0V -> 3.5V: first 36 ticks (180s) of 0.0 measured steam MUST NOT push samples
    cr.steam_voltage = 3.5
    cr._last_measured_steam = 0.0
    for _ in range(36):
        cr._update_observed_duty_factor()
    assert len(cr._duty_ratios) == n_before
    assert cr.effective_duty_factor == pytest.approx(0.90, abs=1e-4)
    # Tick 37 (after 180s settle expires) pushes sample
    cr._update_observed_duty_factor()
    assert len(cr._duty_ratios) == n_before + 1

    # Boundary: 11 ticks at 0V (< 12 = 60s) must NOT arm the 180s reheat settle window
    cb11 = make_controller(tmp_path / "reheat_11")
    cb11.fsm_state = "ACTIVE_CRUISE"
    cb11.boil_achieved = True
    cb11.stasis_active = False
    cb11.duct_temp_fallback_active = False
    cb11.supply_flow = 355.0
    cb11.dt = 5.0
    cb11.room_dp = 45.0
    cb11.target_room_dp = 50.0
    cb11.steam_voltage = 5.0
    cb11._last_measured_steam = 2.5
    cb11._update_observed_duty_factor()
    assert len(cb11._duty_ratios) == 1
    cb11.steam_voltage = 0.0
    for i in range(11):
        cb11.zero_volt_ticks = i + 1
        cb11._update_observed_duty_factor()
    cb11.steam_voltage = 3.5
    cb11.zero_volt_ticks = 0
    cb11._last_measured_steam = 1.6
    cb11._update_observed_duty_factor()
    assert len(cb11._duty_ratios) == 2

    # Low-capacity theo_grains <= 100 skip guard
    cl = make_controller(tmp_path / "lowcap")
    cl.MAX_CAPACITY = 2.0  # at 4.0V -> 0.80 lb/h = 93.3 gr/min <= 100
    cl.fsm_state = "ACTIVE_CRUISE"
    cl.boil_achieved = True
    cl.stasis_active = False
    cl.duct_temp_fallback_active = False
    cl.supply_flow = 355.0
    cl.room_dp = 45.0
    cl.target_room_dp = 50.0
    cl.steam_voltage = 4.0
    cl.duct_w = 42.0
    cl.supply_w = 28.0
    cl.room_w = 35.0
    cl.outdoor_w = 15.0
    for _ in range(400):
        cl.run_diagnostics()
        cl._update_observed_duty_factor()
    assert len(cl._duty_ratios) == 0
    assert cl.effective_duty_factor == pytest.approx(0.90, abs=1e-4)


def test_item4_hygienic_purge_to_standby_owned_high_handback_race(tmp_path):
    """4. HYGIENIC_PURGE -> STANDBY while operating_mode is still 'Boost' preserves owned_high
    and completes High -> Medium handback on the next STANDBY tick once 'Boost' clears."""
    c = make_controller(
        tmp_path / "purge_race",
        states_override={
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High",
            "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Boost",
        },
    )
    c.fan_optimizer_owned_high = True
    c.fan_optimizer_pre_high_speed = "Medium"
    c.fsm_state = "HYGIENIC_PURGE"
    c.purge_ticks = 119
    c.room_dp = 50.5
    c.target_room_dp = 50.0
    c.outdoor_dp = 30.0
    c.tick_counter = 300
    c.fan_optimizer_last_switch_ticks = 100

    # Tick 300: Purge expires -> STANDBY presses boost_off, HA still reports operating_mode == "Boost"
    c.calls.clear()
    c.evaluate_fsm()
    c._run_fan_optimizer()
    assert c.fsm_state == "STANDBY"
    assert ("button/press", {"entity_id": "button.zehnder_comfoair_q_a4cb9c_boost_off"}) in c.calls
    # Must NOT have dropped owned_high while operating_mode == "Boost"!
    assert c.fan_optimizer_owned_high is True
    assert not [kw for svc, kw in c.calls if svc == "select/select_option"]

    # Tick 301: Zehnder exits Boost into "Manual (limited)" still at "High" -> STANDBY completes Medium handback
    # BEFORE re-enabling auto_ventilation!
    c.calls.clear()
    c.tick_counter = 301
    c.states["sensor.zehnder_comfoair_q_a4cb9c_operating_mode"] = "Manual (limited)"
    c._run_fan_optimizer()
    assert [kw["option"] for svc, kw in c.calls if svc == "select/select_option"] == ["Medium"]
    assert c.fan_optimizer_owned_high is False
    assert c.fan_optimizer_reason == "HANDBACK"
    svc_names = [svc for svc, _ in c.calls]
    assert "switch/turn_on" in svc_names
    assert svc_names.index("select/select_option") < svc_names.index("switch/turn_on")

    # Permanent external non-manual/non-boost mode ("Auto") clears owned_high immediately without writing Medium
    c2 = make_controller(
        tmp_path / "auto_mode",
        states_override={
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High",
            "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Auto",
        },
    )
    c2.calls.clear()
    c2.fan_optimizer_owned_high = True
    c2.fsm_state = "STANDBY"
    c2._run_fan_optimizer()
    assert c2.fan_optimizer_owned_high is False
    assert not [kw for svc, kw in c2.calls if svc == "select/select_option"]

    # Bounded 12-tick retry cap if Boost stays stuck externally (e.g. user pressed 60-min bathroom boost)
    c3 = make_controller(
        tmp_path / "stuck_boost",
        states_override={
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High",
            "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Boost",
        },
    )
    c3.calls.clear()
    c3.fan_optimizer_owned_high = True
    c3.fsm_state = "STANDBY"
    for i in range(11):
        c3.tick_counter = 400 + i
        c3._run_fan_optimizer()
        assert c3.fan_optimizer_owned_high is True
    c3.tick_counter = 411
    c3._run_fan_optimizer()
    assert c3.fan_optimizer_owned_high is False

    # Swamp Trap guard: ACTIVE_CRUISE overshoot when outdoor_dp > room_dp must enter STANDBY, NOT HYGIENIC_PURGE
    cs = make_controller(tmp_path / "swamp_trap")
    cs.fsm_state = "ACTIVE_CRUISE"
    cs.target_room_dp = 45.0
    cs.effective_target_dp = 45.0
    cs.room_dp = 47.0  # >= target + 1.0
    cs.outdoor_dp = 52.0  # wetter than room!
    cs.calls.clear()
    cs.evaluate_fsm()
    assert cs.fsm_state == "STANDBY"
    assert ("button/press", {"entity_id": "button.zehnder_comfoair_q_a4cb9c_boost_15_min"}) not in cs.calls


def test_item5_clock_step_resilience_backward_and_forward_ntp_jumps(monkeypatch, tmp_path):
    """5. Backward NTP jump preserves adaptive leakage 2h window & clamps dt=5.0;
    forward NTP wall-clock jump does NOT false-trip Deadman Watchdog (monotonic clock does)."""
    clock = {"wall": 1_700_000_000.0, "mono": 10_000.0}
    monkeypatch.setattr(hp.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(hp.time, "monotonic", lambda: clock["mono"])

    leak_path = tmp_path / "leakage.json"
    c = make_controller(tmp_path, args_override={"leakage_path": str(leak_path)})
    # Run 250 normal 5s ticks (~20.8 min -> partial leakage checkpoint saved on disk!)
    for _ in range(250):
        clock["wall"] += 5.0
        clock["mono"] += 5.0
        c.master_tick({})
    assert c.fsm_state == "ACTIVE_CRUISE"
    win_before = c._leak_window_sec
    assert win_before >= 1200.0
    assert "partial" in json.loads(leak_path.read_text())

    # 1. Backward NTP wall-clock step (-30.0s) while monotonic advances +5.0s:
    #    dt clamps to 5.0, NO FAULT, and adaptive leakage window is NOT wiped!
    clock["wall"] -= 30.0
    clock["mono"] += 5.0
    c.master_tick({})
    assert c.fsm_state == "ACTIVE_CRUISE"
    assert c.dt == pytest.approx(5.0)
    assert c._leak_window_sec >= win_before
    assert "partial" in json.loads(leak_path.read_text())

    # Direct _update_adaptive_leakage() call with dt <= 0 also returns cleanly without wiping window
    saved_win = c._leak_window_sec
    c.dt = -2.0
    c._update_adaptive_leakage()
    assert c._leak_window_sec == pytest.approx(saved_win)
    assert "partial" in json.loads(leak_path.read_text())

    # 2. Forward NTP wall-clock step (+3600.0s after boot sync) while monotonic advances +5.0s:
    #    MUST NOT false-trip Deadman Watchdog!
    clock["wall"] += 3600.0
    clock["mono"] += 5.0
    c.master_tick({})
    assert c.fsm_state == "ACTIVE_CRUISE"
    assert c.fault_reason == "NONE"

    # 3. Genuine 130s scheduler stall in monotonic time MUST trip Deadman Watchdog!
    clock["wall"] += 130.0
    clock["mono"] += 130.0
    c.master_tick({})
    assert c.fsm_state == "FAULT"
    assert "Deadman Watchdog" in c.fault_reason


def test_item6_wind_denom_gwf_guard_pinned_wind_telemetry_and_warm_boot_latch(monkeypatch, tmp_path):
    """6. Frontal sign-flip denom_gwf guard, pinned leakage_wind_factor=1.0 telemetry,
    and warm-canister low-deficit boot latch."""
    # 6a. Frontal sign-flip window where mean_grad >= MIN_GRAD but int_gwf / window_h ~ 0
    c = make_controller(tmp_path / "gwf")
    c.fsm_state = "ACTIVE_CRUISE"
    c.boil_achieved = True
    c.stasis_active = False
    c.steam_voltage = 6.0
    c.dt = 60.0
    c.supply_flow = 355.0
    c.bypass_state = 0.0
    c.room_w = 42.0  # 6.0 g/kg
    c.supply_w = 35.0
    c._last_measured_steam = 2.0
    for m in range(120):
        if m < 60:
            c.outdoor_w = 14.0  # +4.0 g/kg * wf 0.60 = +2.40
            c.leakage_wind_factor = 0.60
        else:
            c.outdoor_w = 51.8  # -1.4 g/kg * wf 1.7142 = -2.3999
            c.leakage_wind_factor = 1.7142
        c._update_adaptive_leakage()
    assert c.adaptive_leakage_windows == 0
    assert c.leakage_m3_h == pytest.approx(30.0 / 0.5886, abs=0.2)

    # 6b. When adaptive_leakage_pinned is True, telemetry reports leakage_wind_factor = 1.0 even at 25 mph wind
    cp = make_controller(
        tmp_path / "pinned",
        states_override={"_wind_attrs": {"wind_speed": 25.0, "wind_speed_unit": "mph"}},
        args_override={"natural_infiltration_cfm": 30.0},
    )
    assert cp.read_and_validate_sensors() is True
    assert cp.leakage_wind_factor == pytest.approx(1.0)
    cp.publish_telemetry()
    assert cp.packets[-1]["physics"]["leakage_wind_factor"] == pytest.approx(1.0)

    # 6c. Warm-canister reload on low-deficit Tick 1 (STANDBY) latches boil_achieved=True, ever_fired=True
    #     so 6 minutes later (after duct plume clears) it warm-restarts at 3.5V instead of 9.5V stasis!
    clock = {"wall": 1_700_000_000.0, "mono": 20_000.0}
    monkeypatch.setattr(hp.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(hp.time, "monotonic", lambda: clock["mono"])

    cw = make_controller(
        tmp_path / "warm_low_def",
        states_override={
            "input_number.target_dew_point": "49.5",
            "sensor.hapsic_room_average_temp": "68.0",
            "sensor.hapsic_room_average_rh": "51.5",  # room_dp ~ 49.4F -> deficit 0.1F -> stays STANDBY!
            "sensor.hapsic_cleansed_supply_temp": "62.6",
            "sensor.hapsic_cleansed_supply_rh": "32.0",
            "sensor.hapsic_cleansed_post_steam_temp": "64.0",
            "sensor.hapsic_cleansed_post_steam_rh": "60.6",  # >2 lb/h live steam in duct at boot!
            "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": "60.6",
            "sensor.hapsic_sampled_duct_rh": "60.6",
        },
    )
    clock["wall"] += 5.0
    clock["mono"] += 5.0
    cw.master_tick({})
    assert cw.fsm_state == "STANDBY"
    assert cw.boil_achieved is True
    assert cw.ever_fired is True

    # Duct steam plume dissipates to dry 32% RH while sitting in STANDBY for 65 ticks (5.4 min < 15 min)
    cw.states["sensor.hapsic_cleansed_post_steam_rh"] = "32.0"
    cw.states["sensor.shelly0110dimg3_28372f3e866c_input_100_analog"] = "32.0"
    cw.states["sensor.hapsic_sampled_duct_rh"] = "32.0"
    for _ in range(65):
        clock["wall"] += 5.0
        clock["mono"] += 5.0
        cw.master_tick({})
    assert cw.boil_achieved is True  # Still warm (< 180 ticks = 15 min)!

    # Now user raises setpoint -> enters ACTIVE_CRUISE and warm-restarts at 3.5V (NOT 9.5V stasis!)
    cw.states["input_number.target_dew_point"] = "54.0"
    clock["wall"] += 5.0
    clock["mono"] += 5.0
    cw.master_tick({})
    assert cw.fsm_state == "ACTIVE_CRUISE"
    assert cw.stasis_active is False
    assert cw.steam_voltage == pytest.approx(3.5)

    # 6d. Cold-supply (50F, 290 m3/h Low fan) Tick-1 warm-canister reload in ACTIVE_CRUISE:
    #     _startup_plume_saturates() is True for a cold 4.0 lb/h slug, yet boiler is ALREADY boiling!
    #     Must resume at 3.5V on Tick 1 without triggering startup_screen_blocked or 5-min ASCT_LOCKOUT.
    ccold = make_controller(
        tmp_path / "warm_cold_supply",
        states_override={
            "input_number.target_dew_point": "50.0",
            "sensor.hapsic_room_average_temp": "68.0",
            "sensor.hapsic_room_average_rh": "35.0",
            "sensor.hapsic_cleansed_supply_temp": "50.0",
            "sensor.hapsic_cleansed_supply_rh": "45.0",
            "sensor.hapsic_cleansed_post_steam_temp": "53.0",
            "sensor.hapsic_cleansed_post_steam_rh": "68.0",  # ~1.67 lb/h active steam at 290 m3/h!
            "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": "68.0",
            "sensor.hapsic_sampled_duct_rh": "68.0",
            "sensor.hapsic_supply_flow": "290.0",
            "sensor.hapsic_extract_flow": "290.0",
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low",
            "input_text.hapsic_boiler_curve": (
                '{"v":2,"curve":[2.88,3.42,4.45,4.66],"counts":[1000,1000,1000,1000]}'
            ),
        },
    )
    clock["wall"] += 5.0
    clock["mono"] += 5.0
    ccold.master_tick({})
    assert ccold._startup_plume_saturates() is True
    assert ccold.fsm_state == "ACTIVE_CRUISE"
    assert ccold.startup_screen_blocked is False
    assert ccold.steam_voltage == pytest.approx(3.5)


def test_native_cpp_v2_19_1_audit_suite(tmp_path):
    """2, 3, 4, 5, 6, 7. Compile and run native C++ audit & parity suite."""
    compiler = shutil.which("g++") or shutil.which("clang++")
    assert compiler
    binary = tmp_path / "v2_19_1_audit_native"
    proc = subprocess.run(
        [
            compiler,
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-DHAPSIC_CUSTOM_ESP_TIMER",
            f"-I{ROOT}",
            f"-I{ROOT / 'tests' / 'native' / 'include'}",
            str(ROOT / "tests" / "v2_19_1_audit_native.cpp"),
            str(ROOT / "components" / "hapsic" / "hapsic.cpp"),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"C++ compile failed:\n{proc.stderr}"
    run = subprocess.run([str(binary)], capture_output=True, text=True, check=True)
    assert "AUDIT_V2_19_1_NATIVE_OK" in run.stdout


def test_item7_esphome_configs_version_banners_and_dead_buffer_cleanup():
    """7a. stamplc.yaml & stamplc_desk.yaml filters/bindings/wind, version banners, README, dead room_dp_buffer."""
    prod = yaml.load((ROOT / "stamplc.yaml").read_text(), Loader=HomeAssistantLoader)
    desk = yaml.load((ROOT / "stamplc_desk.yaml").read_text(), Loader=HomeAssistantLoader)

    prod_sensors = {s["id"]: s for s in prod["sensor"] if "id" in s}
    for temp_id in ("room_avg_temp_ha", "extract_air_temp_ha", "supply_air_temp_ha"):
        assert temp_id in prod_sensors, f"Missing {temp_id} in stamplc.yaml"
        filt_str = json.dumps(prod_sensors[temp_id].get("filters", []))
        assert "32.0" in filt_str and "5.0" in filt_str and "9.0" in filt_str

    assert prod["hapsic"]["supply_can_rh_sensor"] == "supply_air_humidity"
    assert prod["hapsic"]["supply_ha_temp_sensor"] == "supply_air_temp_ha"
    assert prod["hapsic"]["wind_speed_sensor"] == "weather_wind_speed_ha"
    assert prod["mqtt"]["topic_prefix"] == "hapsic-plc"
    assert '"hapsic-plc/telemetry/state"' in (ROOT / "components/hapsic/hapsic.cpp").read_text()
    assert prod_sensors["weather_wind_speed_ha"]["entity_id"] == "weather.kama"
    assert prod_sensors["weather_wind_speed_ha"]["attribute"] == "wind_speed"

    desk_sensors = {s["id"]: s for s in desk["sensor"] if "id" in s}
    assert "supply_air_temp_ha" in desk_sensors
    assert desk["hapsic"]["supply_ha_temp_sensor"] == "supply_air_temp_ha"
    assert desk["hapsic"]["wind_speed_sensor"] == "weather_wind_speed_ha"

    # Stale version banners, README hyphen, and dead room_dp_buffer removed
    py_src = (ROOT / "apps/hapsic-controller/hapsic_controller.py").read_text()
    assert "2.11.0" not in py_src
    assert "2.19.1" in py_src
    assert "room_dp_buffer" not in py_src
    assert "2.2 Gold Master" not in (ROOT / "components/hapsic/hapsic.h").read_text()
    assert "2.2 Gold Master" not in (ROOT / "components/hapsic/hapsic.cpp").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "apps/hapsic_controller/" not in readme
    assert "apps/hapsic-controller/hapsic_controller.py" in readme


def test_item7_dashboard_sensors_and_blueprints_contracts():
    """7c. Mission Control dashboard, packages/hapsic_sensors.yaml, and notification blueprints."""
    dash_text = (ROOT / "dashboards/mission-control.yaml").read_text()
    dash = yaml.safe_load(dash_text)

    def walk(node):
        if isinstance(node, dict):
            yield node
            for v in node.values():
                yield from walk(v)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    cards = list(walk(dash))

    # 1. Bypass conditional card matches "Unsafe Economizer Bypass"
    bypass_conds = [
        c
        for c in cards
        if c.get("type") == "conditional"
        and "Economizer Bypass" in json.dumps(c.get("conditions", []))
    ]
    assert len(bypass_conds) == 1
    assert "Unsafe Economizer Bypass" in json.dumps(bypass_conds[0]["conditions"])

    # 2. Zero invalid Jinja templates inside standard `type: tile` color/icon fields
    for card in cards:
        if card.get("type") == "tile":
            for key in ("color", "icon"):
                val = str(card.get(key, ""))
                assert "{%" not in val and "{{" not in val, (
                    f"Invalid Jinja on standard tile {card.get('entity')}: {key}"
                )

    # 3. Header subtitle handles NONE fault, unavailable inputs, and active eco target cleanly
    title_card = next(c for c in cards if c.get("type") == "custom:mushroom-title-card")
    env = Environment()
    env.globals["is_number"] = is_number
    env.globals["is_state"] = lambda e, val: False
    sub_healthy = env.from_string(title_card["subtitle"]).render(
        states=lambda e: {"sensor.hapsic_fsm_state": "ACTIVE_CRUISE",
                          "input_number.target_dew_point": "50.0",
                          "sensor.hapsic_fault_reason": "NONE"}.get(e, "unknown"),
        state_attr=lambda *_: None,
    )
    assert "NONE" not in sub_healthy and "ACTIVE_CRUISE" in sub_healthy and "50.0" in sub_healthy

    sub_unavail = env.from_string(title_card["subtitle"]).render(
        states=lambda _: "unavailable",
        state_attr=lambda *_: None,
    )
    assert "unknown" not in sub_unavail.lower() and "unavailable • unavailable" not in sub_unavail.lower()

    sub_eco = env.from_string(title_card["subtitle"]).render(
        states=lambda e: {"sensor.hapsic_fsm_state": "ACTIVE_CRUISE",
                          "input_number.target_dew_point": "52.0",
                          "sensor.hapsic_fault_reason": "NONE",
                          "sensor.hapsic_diagnostic_qualification": "QUALIFIED"}.get(e, "unknown"),
        state_attr=lambda *_: {"target_mode": "eco", "target_dp_f": 46.4},
    )
    assert "Eco 46.4" in sub_eco

    # Stale forecast attribute when diagnostic entity itself is 'unavailable' must NOT display Eco target
    sub_stale_diag = env.from_string(title_card["subtitle"]).render(
        states=lambda e: {"sensor.hapsic_fsm_state": "ACTIVE_CRUISE",
                          "input_number.target_dew_point": "52.0",
                          "sensor.hapsic_fault_reason": "NONE",
                          "sensor.hapsic_diagnostic_qualification": "unavailable"}.get(e, "unavailable"),
        state_attr=lambda *_: {"target_mode": "eco", "target_dp_f": 46.4},
    )
    assert "Eco 46.4" not in sub_stale_diag and "Target 52.0" in sub_stale_diag

    # 4. Mass Balance Tracker handles is_eco and loss_infil fallback
    mb_card = next(c for c in cards if c.get("title") == "Mass Balance Tracker")
    mb_env = Environment()
    mb_eco = mb_env.from_string(mb_card["content"]).render(
        states=lambda _: "QUALIFIED",
        state_attr=lambda *_: {
            "status": "eta", "seconds": 900, "delivery_kg_h": 1.80, "loss_kg_h": 1.50,
            "required_kg_h": 1.60, "target_mode": "eco", "target_dp_f": 46.4, "goal_dp_f": 52.0,
        },
    )
    assert "eco target" in mb_eco.lower()
    mb_fb = mb_env.from_string(mb_card["content"]).render(
        states=lambda e: {
            "sensor.hapsic_steam_mass": "2.10",
            "sensor.hapsic_ventilation_loss": "1.10",
            "sensor.hapsic_infiltration_loss": "0.45",
            "sensor.hapsic_net_flux": "0.55",
        }.get(e, "unavailable"),
        state_attr=lambda *_: None,
    )
    assert "0.45 lb/h" in mb_fb

    # 5. Structure Velocity has no hardcoded -1..1 clipping
    vel_card = next(
        c for c in cards
        if c.get("type") == "custom:apexcharts-card" and c.get("header", {}).get("title") == "3. STRUCTURE VELOCITY"
    )
    for axis in vel_card.get("yaxis", []):
        assert "min" not in axis and "max" not in axis

    # 6. HAPSIC Physics Engine power-flow-card-plus is balanced (effective_steam, invert_state, override_state)
    pf_card = next(c for c in cards if c.get("type") == "custom:power-flow-card-plus")
    assert pf_card["entities"]["solar"]["entity"] == "sensor.hapsic_effective_steam"
    assert pf_card["entities"]["battery"]["entity"] == "sensor.hapsic_net_flux"
    assert pf_card["entities"]["battery"].get("invert_state") is True
    assert pf_card["entities"]["home"].get("override_state") is True
    assert "hapsic_infiltration_loss" in json.dumps(pf_card["entities"])

    # 7. packages/hapsic_sensors.yaml: default_entity_id, expire_after, null-safe is number guards
    pkg = yaml.load((ROOT / "packages/hapsic_sensors.yaml").read_text(), Loader=HomeAssistantLoader)
    mqtt_sensors = pkg["mqtt"]["sensor"]
    vel_sensor = next(s for s in mqtt_sensors if s["unique_id"] == "hapsic_structure_velocity")
    assert vel_sensor.get("default_entity_id") == "sensor.hapsic_structure_velocity"
    for s in mqtt_sensors + pkg["mqtt"]["binary_sensor"]:
        assert s.get("expire_after", 0) > 0, f"Missing expire_after on {s['unique_id']}"
    for s in mqtt_sensors:
        if s["unique_id"] in ("hapsic_duct_recovery", "hapsic_economy_advisory_reason"):
            continue
        avail, val = rendered(s, {"process": {"structure_velocity": None, "is_infeasible": None},
                                  "advisory": {"negative_net_minutes": None, "severe_negative_minutes": None,
                                               "suggested_target_delta": None, "passive_import_lbs_hr": None,
                                               "passive_export_lbs_hr": None},
                                  "physics": {"effective_steam_lbs_hr": None, "loss_infil": None},
                                  "psychrometrics": {"outdoor_dp": None},
                                  "health": {"math_revision": 2, "chi_eligible": False}})
        if avail:
            assert val == "None", f"Unsafe numeric fallback on {s['unique_id']}: got {val!r}"
        # Missing top-level sections ({}) must never raise UndefinedError
        avail_empty, val_empty = rendered(s, {})
        if avail_empty:
            assert val_empty == "None"

    # 8. Blueprints: hapsic_daily_digest.yaml & hapsic_critical_alerts.yaml
    digest_text = (ROOT / "blueprints/automation/hapsic/hapsic_daily_digest.yaml").read_text()
    assert "_broken" not in digest_text
    digest = yaml.load(digest_text, Loader=HomeAssistantLoader)
    d_vars = list(digest["variables"].keys())
    assert "pre_steam_dp" not in str(digest["variables"]["outdoor_dp"])
    report_idx = d_vars.index("report_msg")
    for needed in (
        "diagnostics_status",
        "delivery_performance",
        "canister_performance",
        "estimated_steam_delivery",
        "evidence_status",
        "measurement_status",
        "delivery_status",
        "evidence_hours",
    ):
        assert d_vars.index(needed) < report_idx, f"{needed} declared after report_msg!"

    crit = yaml.load(
        (ROOT / "blueprints/automation/hapsic/hapsic_critical_alerts.yaml").read_text(),
        Loader=HomeAssistantLoader,
    )
    fsm_trig = next(t for t in crit["triggers"] if t.get("id") == "fsm_fault")
    assert "FAULT" in fsm_trig["to"] and "MAINTENANCE_LOCKOUT" in fsm_trig["to"]
    crit_env = Environment()
    for sample_fault in (
        "Zero Flow (12.0 m3/h)",
        "Unsafe Economizer Bypass",
        "Economizer Bypass Active (100.0%)",
        "Defrost Active (Delta: 55.0)",
        "Defrost Imbalance",
        "CLOGGED FILTER (Requires Reboot)",
        "Clogged Filter",
        "Deadman Watchdog: Telemetry Stale > 120s (135.0s)",
        "Duct RH Sensor Failure",
        "Shelly Offline",
        "Flow or bypass sensor unavailable",
        "Supply flow unavailable or unsafe",
        "Extract flow or bypass unavailable",
        "Relative humidity outside 0..100 percent",
        "Invalid configured control gain",
        "USER_E_STOP",
    ):
        ctx = {"states": lambda _: sample_fault}
        for k, expr in crit["variables"].items():
            if k == "notify_svc":
                continue
            if isinstance(expr, str) and ("{{" in expr or "{%" in expr):
                ctx[k] = crit_env.from_string(expr).render(**ctx).strip()
            else:
                ctx[k] = expr
        assert "Unknown fault" not in ctx["fault_msg"], f"Unmatched fault string: {sample_fault} -> {ctx['fault_msg']}"
