"""Tests for wind-modulated envelope leakage, voltage-normalized observed canister duty-cycle,
timestamped 60-minute OLS structure velocity, and MoistureForecast equilibrium ETA."""

import json
import math
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import hapsic_controller as hp
import pytest


def _make_controller(tmp_path, state_overrides=None, cfg_overrides=None):
    c = hp.HapsicController()
    c.args = {
        "mqtt_namespace": "mqtt",
        "eco_auto_target_enabled": True,
        "adaptive_leakage_enabled": True,
        **(cfg_overrides or {}),
    }
    defaults = {
        "input_number.target_dew_point": 52.0,
        "input_number.humidifier_max_capacity": 4.61,
        "input_text.hapsic_boiler_curve": "",
        "input_text.hapsic_adaptive_leakage": "",
        "sensor.hapsic_room_average_temp": 69.2,
        "sensor.hapsic_room_average_rh": 44.3,
        "sensor.hapsic_cleansed_inside_temp": 69.2,
        "sensor.hapsic_cleansed_inside_rh": 44.3,
        "sensor.hapsic_cleansed_supply_temp": 61.5,
        "sensor.hapsic_cleansed_supply_rh": 40.0,
        "sensor.hapsic_cleansed_post_steam_temp": 64.4,
        "sensor.hapsic_cleansed_post_steam_rh": 74.0,
        "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": 74.0,
        "sensor.hapsic_sampled_duct_rh": 74.0,
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": 32.0,
        "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": 47.0,
        "sensor.hapsic_supply_flow": 356.0,
        "sensor.hapsic_extract_flow": 355.0,
        "sensor.zehnder_comfoair_q_a4cb9c_bypass_state": 0.0,
        "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
        "light.shelly0110dimg3_28372f3e866c": "on",
    }
    if state_overrides:
        defaults.update(state_overrides)

    wind_attrs = defaults.pop("_wind_attrs", None)
    weather_state = defaults.pop("_weather_state", "clear-night")

    def _get_state(entity, attribute=None, **kwargs):
        if entity == "weather.kama":
            if wind_attrs is None:
                return None
            if attribute is None:
                return weather_state
            return wind_attrs.get(attribute)
        val = defaults.get(entity)
        if attribute is not None:
            return None
        return str(val) if val is not None else None

    c.get_state = MagicMock(side_effect=_get_state)
    c.set_state = MagicMock()
    c.call_service = MagicMock()
    c.log = MagicMock()
    c.run_every = MagicMock()
    c.listen_event = MagicMock()
    c.listen_state = MagicMock()
    c.initialize()
    return c


def test_sherman_grimsrud_wind_factor_and_adversarial_wind_inputs(tmp_path):
    """Wind multiplier must be 1.0 when absent/corrupt/unavailable, scale properly on
    windy nights, preserve pinned leakage, and never overflow on extreme spikes."""
    c_calm = _make_controller(tmp_path / "calm")
    c_calm.natural_infiltration_cfm = 80.7 * 0.5886
    assert c_calm.read_and_validate_sensors() is True
    assert c_calm.leakage_wind_factor == pytest.approx(1.0, abs=1e-4)
    assert c_calm.effective_leakage_m3_h == pytest.approx(80.7, abs=0.2)
    calm_max_dp = c_calm.max_achievable_dp

    # 15 mph Amarillo wind at 32F outdoor / 69.2F indoor (ASHRAE 2-story class 3 Cw=0.0086)
    c_wind = _make_controller(
        tmp_path / "wind",
        state_overrides={"_wind_attrs": {"wind_speed": 15.0, "wind_speed_unit": "mph"}},
    )
    c_wind.natural_infiltration_cfm = 80.7 * 0.5886
    assert c_wind.read_and_validate_sensors() is True
    assert 1.65 <= c_wind.leakage_wind_factor <= 1.95
    assert 130.0 <= c_wind.effective_leakage_m3_h <= 160.0
    assert (c_wind.natural_infiltration_cfm / 0.5886) == pytest.approx(80.7, abs=0.2)
    assert c_wind.max_achievable_dp < calm_max_dp - 1.2

    # Unit conversions (km/h, m/s, knots) match mph
    for val, unit in [
        (15.0 / 0.621371, "km/h"),
        (15.0 / 2.23694, "m/s"),
        (15.0 / 1.15078, "kn"),
    ]:
        c_u = _make_controller(
            tmp_path / f"u_{unit.replace('/', '_')}",
            state_overrides={"_wind_attrs": {"wind_speed": val, "wind_speed_unit": unit}},
        )
        c_u.natural_infiltration_cfm = 80.7 * 0.5886
        assert c_u.read_and_validate_sensors() is True
        assert c_u.effective_leakage_m3_h == pytest.approx(c_wind.effective_leakage_m3_h, abs=0.5)

    # Pinned leakage must NOT be modulated by wind or clamped to [20, 200]
    c_pin = _make_controller(
        tmp_path / "pin",
        state_overrides={"_wind_attrs": {"wind_speed": 20.0, "wind_speed_unit": "mph"}},
        cfg_overrides={"natural_infiltration_cfm": 5.0},
    )
    assert c_pin.read_and_validate_sensors() is True
    assert c_pin.effective_leakage_m3_h == pytest.approx(5.0 / 0.5886, abs=0.1)

    # Adversarial wind inputs: unavailable entity, corrupt 1e200, 200 mph, negative, bool, unknown unit
    for idx, (wst, wattrs) in enumerate([
        ("unavailable", {"wind_speed": 20.0, "wind_speed_unit": "mph"}),
        ("clear-night", {"wind_speed": 1e200, "wind_speed_unit": "mph"}),
        ("clear-night", {"wind_speed": 200.0, "wind_speed_unit": "mph"}),
        ("clear-night", {"wind_speed": -5.0, "wind_speed_unit": "mph"}),
        ("clear-night", {"wind_speed": True, "wind_speed_unit": "mph"}),
        ("clear-night", {"wind_speed": 15.0, "wind_speed_unit": "bft"}),
    ]):
        c_bad = _make_controller(
            tmp_path / f"bad_{idx}",
            state_overrides={"_weather_state": wst, "_wind_attrs": wattrs},
        )
        assert c_bad.read_and_validate_sensors() is True
        assert math.isnan(c_bad.wind_speed_mph)
        assert c_bad.leakage_wind_factor == pytest.approx(1.0, abs=1e-6)


def test_adaptive_leakage_covariance_free_across_frontal_passage(tmp_path):
    """A 2-hour window spanning a frontal passage (hour 1 calm & mild, hour 2 windy & dry)
    must recover true base leakage with zero covariance bias using integral(grad * wf)."""
    c = _make_controller(tmp_path)
    c.fsm_state = "ACTIVE_CRUISE"
    c.boil_achieved = True
    c.stasis_active = False
    c.steam_voltage = 6.0
    c.dt = 60.0
    c.supply_flow = 356.0
    c.bypass_state = 0.0
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI
    true_base_m3h = 80.0
    c.room_w = 48.0  # grains/lb
    c.supply_w = 34.0
    w_room = c.room_w / 7000.0
    w_sup = c.supply_w / 7000.0

    # Hour 1: mild (out_w=28 gr/lb -> small grad) and calm (M=1.0)
    # Hour 2: dry cold front (out_w=12 gr/lb -> large grad) and windy (M=2.0)
    for m in range(120):
        if m < 60:
            c.outdoor_w = 28.0
            c.leakage_wind_factor = 1.0
        else:
            c.outdoor_w = 12.0
            c.leakage_wind_factor = 2.0
        w_out = c.outdoor_w / 7000.0
        vent_kg_h = rho * c.supply_flow * (w_room - w_sup)
        leak_kg_h = rho * (true_base_m3h * c.leakage_wind_factor) * (w_room - w_out)
        c._last_measured_steam = (vent_kg_h + leak_kg_h) / 0.45359237
        c._update_adaptive_leakage()

    assert c.adaptive_leakage_windows == 1
    # Starting from prior 51 m3/h with alpha=1/4, exact q_win=80 m3/h moves base cleanly to ~58..63 m3/h
    # Run 60 more identical frontal windows to confirm unbiased convergence to 80.0 m3/h (NOT +11% biased to 89!)
    for _ in range(60):
        for m in range(120):
            if m < 60:
                c.outdoor_w = 28.0
                c.leakage_wind_factor = 1.0
            else:
                c.outdoor_w = 12.0
                c.leakage_wind_factor = 2.0
            w_out = c.outdoor_w / 7000.0
            vent_kg_h = rho * c.supply_flow * (w_room - w_sup)
            leak_kg_h = rho * (true_base_m3h * c.leakage_wind_factor) * (w_room - w_out)
            c._last_measured_steam = (vent_kg_h + leak_kg_h) / 0.45359237
            c._update_adaptive_leakage()

    base_after = c.natural_infiltration_cfm / 0.5886
    assert 78.5 <= base_after <= 81.5, f"Frontal-passage bias detected: base={base_after:.2f} m3/h"


def test_observed_duty_factor_tracks_refills_without_stepdown_or_latch_bugs(tmp_path):
    """Voltage-normalized observed duty must discount genuine refill dips while staying at
    0.90 on legitimate 78%-cap voltage step-downs, DUCT_HOLD, eco-target, and FAULT/STANDBY resets."""
    # 1. Genuine 20% refill dips -> duty drops to ~0.80 and lowers max_achievable_dp
    c = _make_controller(tmp_path / "refill")
    c.natural_infiltration_cfm = 80.7 * 0.5886
    c.boiler_curve[3] = 4.8
    c.boiler_curve_counts[3] = 100
    assert c.read_and_validate_sensors() is True
    baseline_max_dp = c.max_achievable_dp
    assert c.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    c.fsm_state = "ACTIVE_CRUISE"
    c.boil_achieved = True
    c.stasis_active = False
    c.duct_temp_fallback_active = False
    c.room_dp = 46.5
    c.target_room_dp = 52.0
    c.steam_voltage = 8.5
    for i in range(720):
        in_refill = (i % 100) >= 80
        c._last_measured_steam = 0.1 if in_refill else 4.8
        c._update_observed_duty_factor()
    assert 0.78 <= c.effective_duty_factor <= 0.83
    assert c.read_and_validate_sensors() is True
    assert c.max_achievable_dp < baseline_max_dp - 0.8

    # 2. Eco target engaging near room_dp must NOT freeze duty at 0.80 when refills stop
    c.eco_target_active = True
    c.effective_target_dp = 46.8  # within 0.3F of room_dp, still < human goal 52.0F
    c._last_measured_steam = 4.8
    for _ in range(720):
        c._update_observed_duty_factor()
    assert c.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    # 3. Legitimate 78%-cap voltage step-down (8.5V -> 4.5V at smooth expected delivery) must stay at 0.90
    c_step = _make_controller(tmp_path / "step")
    c_step.fsm_state = "ACTIVE_CRUISE"
    c_step.boil_achieved = True
    c_step.stasis_active = False
    c_step.duct_temp_fallback_active = False
    c_step.supply_flow = 356.0
    c_step.room_dp = 46.5
    c_step.target_room_dp = 52.0
    c_step.boiler_curve[1] = 2.6
    c_step.boiler_curve_counts[1] = 100
    c_step.boiler_curve[3] = 4.8
    c_step.boiler_curve_counts[3] = 100
    for i in range(720):
        c_step.steam_voltage = 8.5 if i < 200 else 4.5
        c_step._last_measured_steam = 4.8 if i < 200 else 2.6
        c_step._update_observed_duty_factor()
    assert c_step.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    # 4. DUCT_HOLD (recovery != NORMAL) must NOT poison duty with 0.0
    c_step.recovery.state = "DUCT_HOLD"
    c_step._last_measured_steam = 0.0
    for _ in range(400):
        c_step._update_observed_duty_factor()
    assert c_step.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    # 5. Extended STANDBY (180 ticks = 15 min) resets depressed duty back to 0.90
    c.effective_duty_factor = 0.70
    c.fsm_state = "STANDBY"
    for _ in range(180):
        c._update_observed_duty_factor()
    assert c.effective_duty_factor == pytest.approx(0.90, abs=1e-4)


def test_timestamped_60min_ols_velocity_immune_to_ripples_and_outage_gaps(tmp_path):
    """Timestamped OLS velocity returns 0.0 during cold start (<15 samples / <14 min),
    ignores single-minute refill dips, and preserves exact slope across 20-min outage gaps."""
    c = _make_controller(tmp_path / "cold")
    for m in range(10):
        c._record_velocity_sample(46.0 - 0.1 * m, now_sec=1000.0 + m * 60.0)
    assert c.calc_structure_velocity() == pytest.approx(0.0, abs=1e-6)

    # 60-min +0.60 F/hr climb with a sharp -0.35 F dip at minute 59
    c2 = _make_controller(tmp_path / "smooth")
    for m in range(60):
        dp = 46.0 + 0.01 * m
        if m == 59:
            dp -= 0.35
        c2._record_velocity_sample(dp, now_sec=1000.0 + m * 60.0)
    vel = c2.calc_structure_velocity()
    assert 0.45 <= vel <= 0.65

    # 20-minute outage gap in the middle of a +0.60 F/hr climb must NOT distort slope!
    c_gap = _make_controller(tmp_path / "gap")
    for m in range(60):
        if 15 <= m < 35:
            continue
        c_gap._record_velocity_sample(46.0 + 0.01 * m, now_sec=2000.0 + m * 60.0)
    assert c_gap.calc_structure_velocity() == pytest.approx(0.60, abs=1e-4)


def test_moisture_forecast_equilibrium_approach_eta_unbounded_and_bounded():
    """MoistureForecast reports approach_eta_h + target_shortfall_kg_h when net gaining
    below goal (both unbounded above_estimate and bounded unreachable), and None when losing."""
    common = dict(
        room_c=(46.6 - 32.0) / 1.8,
        target_c=(52.0 - 32.0) / 1.8,
        inlet_c=(37.0 - 32.0) / 1.8,
        outside_c=(15.7 - 32.0) / 1.8,
        flow_m3_h=356.0,
        volume_m3=1060.5,
        uptake=12.0,
        leakage_m3_h=80.7,
        duct_temp_c=(64.4 - 32.0) / 1.8,
        exchange_h=3.0,
    )
    res = hp.MoistureForecast.solve(delivery_kg_h=1.80, lower_kg_h=None, upper_kg_h=None, **common)
    assert res["status"] == "above_estimate"
    assert res["eta_h"] is None
    assert res["net_kg_h"] > 0.2
    assert res["target_shortfall_kg_h"] > 0.1
    assert res["approach_eta_h"] is not None and 0.5 <= res["approach_eta_h"] <= 72.0
    assert res["approach_dp_c"] is not None and common["room_c"] < res["approach_dp_c"] < res["limit_c"]

    # Commissioned bounded unreachable also exposes approach_eta_h when net gaining
    res_b = hp.MoistureForecast.solve(delivery_kg_h=1.80, lower_kg_h=1.65, upper_kg_h=1.95, **common)
    assert res_b["status"] == "unreachable"
    assert res_b["approach_eta_h"] == pytest.approx(res["approach_eta_h"], abs=1e-6)

    # Net losing -> approach_eta_h must be None
    res_lose = hp.MoistureForecast.solve(delivery_kg_h=0.50, lower_kg_h=None, upper_kg_h=None, **common)
    assert res_lose["status"] == "above_estimate"
    assert res_lose["net_kg_h"] < 0
    assert res_lose["approach_eta_h"] is None


def test_python_and_cpp_native_wind_duty_velocity_parity(tmp_path):
    """Python and native C++ must match to 1e-4 on wind factor, voltage-normalized duty cycle,
    and timestamped 60-minute OLS structure velocity (including outage gaps)."""
    root = Path(__file__).resolve().parent
    compiler = shutil.which("g++") or shutil.which("clang++")
    assert compiler
    binary = tmp_path / "accuracy_clarity_native"
    cmd = [
        compiler,
        "-std=c++17",
        "-O2",
        f"-I{root}",
        f"-I{root / 'tests' / 'native' / 'include'}",
        str(root / "tests" / "accuracy_clarity_native.cpp"),
        str(root / "components" / "hapsic" / "hapsic.cpp"),
        "-o",
        str(binary),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Compile failed:\n{proc.stderr}"
    run = subprocess.run([str(binary)], capture_output=True, text=True, check=True)
    cpp = json.loads(run.stdout.strip())

    # 1. Wind factors
    winds = [math.nan, 0.0, 5.0, 15.0, 35.0, 200.0]
    py_wf = [hp.HapsicController._calc_wind_leakage_factor(w, 69.2, 32.0) for w in winds]
    for p, q in zip(py_wf, cpp["wind_factors"]):
        assert p == pytest.approx(q, abs=1e-4)

    # 1b. Wind sensor unit normalization parity (km/h, m/s, kn, ft/s, unrecognized unit -> NaN)
    assert cpp["wind_units"]["kmh"] == pytest.approx(15.0, abs=1e-2)
    assert cpp["wind_units"]["ms"] == pytest.approx(15.0, abs=1e-2)
    assert cpp["wind_units"]["kn"] == pytest.approx(15.0, abs=1e-2)
    assert cpp["wind_units"]["fps"] == pytest.approx(15.0, abs=1e-2)
    assert cpp["wind_units"]["bad_is_nan"] is True

    # 2. Observed duty factor (refills & voltage step-down)
    c_duty = _make_controller(tmp_path / "duty")
    c_duty.fsm_state = "ACTIVE_CRUISE"
    c_duty.boil_achieved = True
    c_duty.stasis_active = False
    c_duty.duct_temp_fallback_active = False
    c_duty.supply_flow = 356.0
    c_duty.room_dp = 46.5
    c_duty.target_room_dp = 52.0
    c_duty.boiler_curve[1] = 2.6
    c_duty.boiler_curve_counts[1] = 100
    c_duty.boiler_curve[3] = 4.8
    c_duty.boiler_curve_counts[3] = 100
    c_duty.steam_voltage = 8.5
    for i in range(720):
        in_refill = (i % 100) >= 80
        c_duty._last_measured_steam = 0.1 if in_refill else 4.8
        c_duty._update_observed_duty_factor()
    assert c_duty.effective_duty_factor == pytest.approx(cpp["duty_refill"], abs=1e-4)
    # Interlock fault must immediately reset duty observer in both C++ and Python
    c_duty.trigger_fault("Zero Flow")
    assert c_duty.effective_duty_factor == pytest.approx(0.90, abs=1e-4)
    assert len(c_duty._duty_ratios) == 0
    assert cpp["duty_after_interlock_fault"] == pytest.approx(0.90, abs=1e-4)
    assert cpp["duty_count_after_fault"] == 0

    c_step = _make_controller(tmp_path / "step_par")
    c_step.fsm_state = "ACTIVE_CRUISE"
    c_step.boil_achieved = True
    c_step.stasis_active = False
    c_step.duct_temp_fallback_active = False
    c_step.supply_flow = 356.0
    c_step.room_dp = 46.5
    c_step.target_room_dp = 52.0
    c_step.boiler_curve[1] = 2.6
    c_step.boiler_curve_counts[1] = 100
    c_step.boiler_curve[3] = 4.8
    c_step.boiler_curve_counts[3] = 100
    for i in range(720):
        c_step.steam_voltage = 8.5 if i < 200 else 4.5
        c_step._last_measured_steam = 4.8 if i < 200 else 2.6
        c_step._update_observed_duty_factor()
    assert c_step.effective_duty_factor == pytest.approx(cpp["duty_stepdown"], abs=1e-4)
    assert c_step.effective_duty_factor == pytest.approx(0.90, abs=1e-4)

    # 3. Timestamped 60-min OLS velocity (cold, ripple, outage gap)
    c_vel = _make_controller(tmp_path / "vel1")
    for m in range(10):
        c_vel._record_velocity_sample(46.0 - 0.1 * m, now_sec=1000.0 + m * 60.0)
    assert c_vel.calc_structure_velocity() == pytest.approx(cpp["cold_vel_f"], abs=1e-4)

    c_vel2 = _make_controller(tmp_path / "vel2")
    for m in range(60):
        dp = 46.0 + 0.01 * m
        if m == 59:
            dp -= 0.35
        c_vel2._record_velocity_sample(dp, now_sec=1000.0 + m * 60.0)
    assert c_vel2.calc_structure_velocity() == pytest.approx(cpp["smooth_vel_f"], abs=1e-4)

    c_gap = _make_controller(tmp_path / "vel_gap")
    for m in range(60):
        if 15 <= m < 35:
            continue
        c_gap._record_velocity_sample(46.0 + 0.01 * m, now_sec=2000.0 + m * 60.0)
    assert c_gap.calc_structure_velocity() == pytest.approx(cpp["gap_vel_f"], abs=1e-4)


def test_legacy_v1_leakage_checkpoint_ignored_and_v2_restored(tmp_path):
    """Legacy v1 checkpoints stored unnormalized effective leakage and must NOT be multiplied
    by the Sherman-Grimsrud wind factor on upgrade; v2 weather-normalized checkpoints restore."""
    leak_path = tmp_path / "envelope-leakage.json"
    # Legacy v1 checkpoint learned 144 m³/h during windy conditions with 25 mature windows
    leak_path.write_text(
        json.dumps(
            {
                "v": 1,
                "leakage_m3_h": 144.0,
                "ema_num": 144.0 * 0.004,
                "ema_grad": 0.004,
                "windows": 25,
            }
        )
    )
    wind_state = {"_wind_attrs": {"wind_speed": 18.0, "wind_speed_unit": "mph"}}
    c_legacy = _make_controller(tmp_path, state_overrides=wind_state, cfg_overrides={"leakage_path": str(leak_path)})
    assert c_legacy.read_and_validate_sensors() is True
    # Must ignore v1 and keep clean cold-start prior (50.97 m³/h, 0 windows) — NOT 144 * wind_factor!
    assert c_legacy.adaptive_leakage_windows == 0
    assert c_legacy.leakage_m3_h == pytest.approx(30.0 / 0.5886, abs=0.2)
    assert c_legacy._effective_leakage_m3_h() < 120.0

    # Saving writes v=2; a v=2 checkpoint restores baseline + window count cleanly
    c_legacy.leakage_m3_h = 72.5
    c_legacy.ema_leak_num = 72.5 * 0.004
    c_legacy.ema_leak_grad = 0.004
    c_legacy.adaptive_leakage_windows = 6
    c_legacy._save_adaptive_leakage(include_partial=False)
    saved = json.loads(leak_path.read_text())
    assert saved["v"] == 2
    assert saved["leakage_m3_h"] == pytest.approx(72.5, abs=0.01)

    c_v2 = _make_controller(tmp_path, state_overrides=wind_state, cfg_overrides={"leakage_path": str(leak_path)})
    assert c_v2.read_and_validate_sensors() is True
    assert c_v2.adaptive_leakage_windows == 6
    assert c_v2.leakage_m3_h == pytest.approx(72.5, abs=0.01)
    assert c_v2._effective_leakage_m3_h() > 100.0  # 72.5 * wind_factor at 18 mph
