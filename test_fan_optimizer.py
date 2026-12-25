"""TDD & Python/C++ parity tests for built-in Low(290) <-> Medium(355) mass-balance fan optimizer."""

import subprocess
from pathlib import Path

import hapsic_controller as module
import pytest

ROOT = Path(__file__).resolve().parent


def make_app(tmp_path, states_override=None, args_override=None):
    app = module.HapsicController()
    app.args = {
        "recovery_path": str(tmp_path / "recovery.json"),
        "learning_backup_path": str(tmp_path / "backup.json"),
    }
    if args_override:
        app.args.update(args_override)
    app.states = {
        "input_number.humidifier_max_capacity": "4.61",
        "input_number.hapsic_chi_ema": "1.0",
        "input_text.hapsic_boiler_curve": '{"v":2,"curve":[2.64,3.18,3.70,3.90],"counts":[1000,1000,1000,1000]}',
        app.SHELLY_LIGHT_ENTITY: "off",
        "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
        "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Manual (limited)",
        "sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Balanced",
        "sensor.zehnder_comfoair_q_a4cb9c_bypass_state": "0.0",
        "sensor.zehnder_occupancy_policy": "Manual",
    }
    if states_override:
        app.states.update(states_override)
    app.calls = []
    app.get_state = lambda entity, attribute=None, **kw: app.states.get(entity)
    app.call_service = lambda svc, **kw: app.calls.append((svc, kw))
    app.initialize()
    app.fsm_state = "ACTIVE_CRUISE"
    app.supply_flow = 355.0
    app.duct_ema_t = 63.0
    app.duct_rh = 72.0
    app.room_t = 70.0
    app.room_rh = 46.0
    _, app.room_w = app.calc_psychrometrics(app.room_t, app.room_rh)
    app.outdoor_t = 32.0
    app.outdoor_rh = 60.0
    _, app.outdoor_w = app.calc_psychrometrics(app.outdoor_t, app.outdoor_rh)
    app.supply_t = 62.0
    app.supply_rh = 40.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.fan_optimizer_last_switch_ticks = -1000
    app.tick_counter = 200
    return app


def test_selects_low_when_warm_dry_inlet_absorbs_full_boiler_capacity(tmp_path):
    """When Low(290) already absorbs full boiler capacity (3.9 lb/h), Medium(355) only increases exhaust loss."""
    app = make_app(tmp_path)
    # Warm, dry pre-steam air (66°F, 35% RH) -> Low(290) can absorb >4.5 lb/h at 78% RH!
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    choice, net_lo, net_med = app.evaluate_optimal_fan_speed("Medium")
    assert net_lo > net_med
    assert choice == "Low"

    app._run_fan_optimizer()
    fan_calls = [kw["option"] for svc, kw in app.calls if svc == "select/select_option"]
    assert fan_calls == ["Low"]


def test_selects_medium_when_cool_moist_inlet_chokes_low(tmp_path):
    """When cool/moist inlet chokes Low(290) below boiler capacity, Medium(355) unlocks more net moisture."""
    app = make_app(tmp_path, states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low"})
    app.supply_flow = 290.0
    # Cool, moist pre-steam air (59°F, 58% RH) -> Low(290) is heavily duct-choked at 78% RH!
    app.supply_t = 59.0
    app.supply_rh = 58.0
    app.duct_ema_t = 60.5
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    choice, net_lo, net_med = app.evaluate_optimal_fan_speed("Low")
    assert net_med > net_lo + 0.15
    assert choice == "Medium"

    app._run_fan_optimizer()
    fan_calls = [kw["option"] for svc, kw in app.calls if svc == "select/select_option"]
    assert fan_calls == ["Medium"]


def test_respects_15min_dwell_and_never_chatters(tmp_path):
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    # Only 60 ticks (5 minutes) since last switch -> must NOT switch yet (< 180 ticks = 15 min)
    app.fan_optimizer_last_switch_ticks = 140
    app.tick_counter = 200
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]

    # At 180 ticks (15 minutes) -> switch allowed
    app.tick_counter = 320
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Low"]


@pytest.mark.parametrize(
    "override",
    [
        {"sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Boost"},
        {"sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Bathroom Switch"},
        {"sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Auto"},
        {"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High"},
        {"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Away"},
        {"sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Supply only"},
        {"sensor.zehnder_occupancy_policy": "Arrival Boost"},
        {"sensor.zehnder_occupancy_policy": "Humidity Boost"},
    ],
)
def test_stands_down_during_boost_away_high_or_override(tmp_path, override):
    app = make_app(tmp_path, states_override=override)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]


def test_stands_down_during_bypass_recovery_or_non_cruise(tmp_path):
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)

    app.bypass_state = 25.0
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]

    app.bypass_state = 0.0
    app.fsm_state = "STANDBY"
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]

    app.fsm_state = "ACTIVE_CRUISE"
    app.recovery = module.DuctRecovery("DRYING", 0.0)
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]


def test_downshift_medium_to_low_caps_voltage_if_duct_already_warm_wet(tmp_path):
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.steam_voltage = 7.5
    app.duct_rh = 70.0
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Low"]
    assert app.steam_voltage == pytest.approx(3.5)


def test_escalates_low_to_medium_immediately_on_early_brake_or_startup_block(tmp_path):
    """Prevents live Low(290) deadlock where startup screen blocks steam at 0V while fan stays on Low."""
    app = make_app(tmp_path, states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low"})
    app.supply_flow = 290.0
    app.supply_t = 61.0
    app.supply_rh = 43.0
    app.duct_ema_t = 63.5
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    # Even within the 15-min dwell window, an early brake on Low must immediately step to Medium.
    app.fan_optimizer_last_switch_ticks = 190
    app.tick_counter = 200
    app.anti_cycle_braked = True
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_reason == "LOW_EARLY_BRAKE"

    # Reproduces Dec 23 15:31 live deadlock: Low startup plume (5.0 lb/h) saturates -> must step to Medium.
    app2 = make_app(tmp_path, states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low"})
    app2.supply_flow = 290.0
    app2.supply_t = 61.0
    app2.supply_rh = 43.0
    app2.duct_ema_t = 63.5
    _, app2.supply_w = app2.calc_psychrometrics(app2.supply_t, app2.supply_rh)
    app2.steam_voltage = 0.0
    app2.startup_pulse_lb_h = 5.0
    app2.fan_optimizer_last_switch_ticks = 190
    app2.tick_counter = 200
    app2._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app2.calls if svc == "select/select_option"] == ["Medium"]
    assert app2.fan_optimizer_reason == "LOW_STARTUP_BLOCKED"

    # While OFF on Medium and Low startup would saturate, hold Medium instead of dropping into a block.
    app3 = make_app(tmp_path, states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium"})
    app3.supply_flow = 355.0
    app3.supply_t = 61.0
    app3.supply_rh = 43.0
    app3.duct_ema_t = 63.5
    _, app3.supply_w = app3.calc_psychrometrics(app3.supply_t, app3.supply_rh)
    app3.steam_voltage = 0.0
    app3.startup_pulse_lb_h = 5.0
    app3._run_fan_optimizer()
    assert not [kw for svc, kw in app3.calls if svc == "select/select_option"]
    assert app3.fan_optimizer_reason == "HOLD_MED_FOR_START"


def test_can_be_disabled_via_config(tmp_path):
    app = make_app(tmp_path, args_override={"fan_optimizer": False})
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]


def test_blocks_low_when_min_fire_output_exceeds_low_78_rh_capacity(tmp_path):
    """Reproduces Dec 23 18:44 live bug: 59.4F/44% RH cannot absorb 3.68 lb/h at 3.5 V on Low(290)."""
    curve = '{"v":2,"curve":[3.68,3.63,3.66,3.77],"counts":[11803,87320,89077,226662]}'
    app = make_app(tmp_path, states_override={"input_text.hapsic_boiler_curve": curve})
    app.supply_flow = 360.0
    app.supply_t = 59.4
    app.supply_rh = 44.0
    app.duct_ema_t = 61.5
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    choice, _, _ = app.evaluate_optimal_fan_speed("Medium")
    assert choice == "Medium"
    assert app.fan_optimizer_reason == "LOW_MIN_FIRE_CHOKED"

    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]

    # If a new canister / 0-10V DIP setting drops 3.5V output to 2.0 lb/h, Low becomes feasible again.
    app.boiler_curve[0] = 2.0
    choice_mod, _, _ = app.evaluate_optimal_fan_speed("Medium")
    assert choice_mod == "Low"


def test_proactively_rescues_low_when_supply_cools_and_duct_rh_climbs(tmp_path):
    """If already steaming on Low and supply cools below min-fire capacity at >=76% RH, rescue immediately."""
    curve = '{"v":2,"curve":[3.68,3.63,3.66,3.77],"counts":[11803,87320,89077,226662]}'
    app = make_app(
        tmp_path,
        states_override={
            "input_text.hapsic_boiler_curve": curve,
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low",
        },
    )
    app.supply_flow = 290.0
    app.supply_t = 59.4
    app.supply_rh = 44.0
    app.duct_ema_t = 61.5
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.steam_voltage = 3.5
    app.duct_rh = 77.0
    # Inside 15-min dwell window -> still must rescue immediately before hitting 80% early brake!
    app.fan_optimizer_last_switch_ticks = 190
    app.tick_counter = 200
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_reason == "LOW_MIN_FIRE_RESCUE"


def test_low_early_brake_enforces_60min_cooldown_before_retrying_low(tmp_path):
    app = make_app(tmp_path, states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Low"})
    app.supply_flow = 290.0
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.anti_cycle_braked = True
    app.tick_counter = 200
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_reason == "LOW_EARLY_BRAKE"

    # 20 min later (240 ticks > 180 dwell, < 720 cooldown) on warm/dry air -> still held on Medium!
    app.calls.clear()
    app.anti_cycle_braked = False
    app.states["sensor.zehnder_comfoair_q_a4cb9c_fan_level"] = "Medium"
    app.supply_flow = 355.0
    app.tick_counter = 440
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "LOW_BRAKE_COOLDOWN"

    # At 60 min (920 ticks) -> Low downshift permitted again.
    app.tick_counter = 920
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Low"]


def test_blocks_medium_to_low_on_high_rh_or_live_surge_at_min_fire(tmp_path):
    # 1. Medium already at >=78% RH while steaming -> never shrink airflow.
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.steam_voltage = 3.5
    app.duct_rh = 79.0
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "HOLD_MED_HIGH_RH"

    # 2. Live refill surge at 3.5 V exceeds Low's 78%-RH capacity even though boiler_curve[0]=2.64.
    app2 = make_app(tmp_path)
    app2.supply_t = 61.5
    app2.supply_rh = 40.0
    app2.duct_ema_t = 63.0
    _, app2.supply_w = app2.calc_psychrometrics(app2.supply_t, app2.supply_rh)
    app2.steam_voltage = 3.5
    app2.boil_achieved = True
    app2.duct_rh = 74.0
    # Inject live 4.5 lb/h differential at 355 m³/h (> cap_low_78 ~3.4 lb/h)
    app2.duct_w = app2.supply_w + (4.5 / ((1.041 / 0.45359237) * 355.0)) * 7000.0
    app2._run_fan_optimizer()
    assert not [kw for svc, kw in app2.calls if svc == "select/select_option"]
    assert app2.fan_optimizer_reason == "HOLD_MED_LIVE_LOAD"

    # 3. Raw RH spike (80% raw while EMA lags at 73%) must also block Medium -> Low immediately.
    app3 = make_app(tmp_path)
    app3.supply_t = 66.0
    app3.supply_rh = 35.0
    app3.duct_ema_t = 68.0
    _, app3.supply_w = app3.calc_psychrometrics(app3.supply_t, app3.supply_rh)
    app3.steam_voltage = 3.5
    app3.duct_rh = 73.0
    app3.raw_duct_rh = 80.0
    app3._run_fan_optimizer()
    assert not [kw for svc, kw in app3.calls if svc == "select/select_option"]
    assert app3.fan_optimizer_reason == "HOLD_MED_HIGH_RH"


def test_standby_tick_counter_reset_preserves_dwell_and_cooldown(tmp_path):
    """Doubt-review regression: STANDBY -> ACTIVE_CRUISE resets tick_counter=1; must NOT create multi-day lockout."""
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    # Simulate 3 days of uptime (50,000 ticks), expired old lockout, recent switch 200 ticks ago
    app.tick_counter = 50000
    app.fan_optimizer_last_switch_ticks = 49800
    app.fan_low_lockout_until_ticks = 20000  # already expired long ago!
    app.fsm_state = "STANDBY"
    app.dt = 5.0
    app.room_dp = 45.0
    app.target_room_dp = 50.0
    app.evaluate_fsm()
    assert app.fsm_state == "ACTIVE_CRUISE"
    assert app.tick_counter == 1
    assert app.fan_low_lockout_until_ticks == -1
    assert app.tick_counter - app.fan_optimizer_last_switch_ticks == 200

    # Must NOT be stuck in multi-day DWELL_HOLD or LOW_BRAKE_COOLDOWN!
    app.calls.clear()
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Low"]


def test_selects_high_when_deeply_duct_limited_and_hands_back_cleanly(tmp_path):
    """On subfreezing duct-limited nights High(547) maximizes net moisture, then hands back cleanly on exit."""
    curve = '{"v":2,"curve":[2.64,3.60,4.15,4.77],"counts":[1000,1000,1000,1000]}'
    app = make_app(tmp_path, states_override={"input_text.hapsic_boiler_curve": curve})
    # Very cold night (15F outdoor, 54F/50% pre-steam, 57F duct): Medium is severely duct-choked, High(547) wins!
    app.outdoor_t = 15.0
    app.outdoor_rh = 65.0
    _, app.outdoor_w = app.calc_psychrometrics(app.outdoor_t, app.outdoor_rh)
    app.room_t = 68.0
    app.room_rh = 40.0
    _, app.room_w = app.calc_psychrometrics(app.room_t, app.room_rh)
    app.supply_flow = 355.0
    app.supply_t = 54.0
    app.supply_rh = 50.0
    app.duct_ema_t = 57.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)

    choice, net_lo, net_med = app.evaluate_optimal_fan_speed("Medium")
    assert choice == "High"
    assert app.fan_net_high_lb_h > net_med + 0.15

    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["High"]
    assert app.fan_optimizer_owned_high is True

    # Year-round clean handback: when entering STANDBY while still on owned High, restore Medium.
    app.calls.clear()
    app.states["sensor.zehnder_comfoair_q_a4cb9c_fan_level"] = "High"
    app.supply_flow = 547.0
    app.fsm_state = "STANDBY"
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_owned_high is False
    assert app.fan_optimizer_reason == "HANDBACK"

    # Bypass opening (spring/summer economizer) must also hand back owned High to Medium.
    app.calls.clear()
    app.fsm_state = "ACTIVE_CRUISE"
    app.fan_optimizer_owned_high = True
    app.bypass_state = 50.0
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_owned_high is False
    assert app.fan_optimizer_reason == "BYPASS_HANDBACK"

    # Fault must also hand back owned High to Medium.
    app.calls.clear()
    app.bypass_state = 0.0
    app.fan_optimizer_owned_high = True
    app.trigger_fault("Zero Flow")
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.fan_optimizer_owned_high is False
    assert app.fan_optimizer_reason == "FAULT_HANDBACK"


def test_respects_external_high_and_purge_and_high_downshift_guards(tmp_path):
    """Never override external manual High or Purge boost; guard owned High downshifts."""
    curve = '{"v":2,"curve":[2.64,3.60,4.15,4.77],"counts":[1000,1000,1000,1000]}'
    # 1. External manual High (owned_high=False) -> stand down completely even on warm air.
    app = make_app(
        tmp_path,
        states_override={
            "input_text.hapsic_boiler_curve": curve,
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High",
        },
    )
    app.supply_flow = 547.0
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "OVERRIDE_ACTIVE"

    # 2. Owned High at >=78% RH while steaming -> HOLD_HIGH_RH blocks downshift.
    app.fan_optimizer_owned_high = True
    app.steam_voltage = 5.0
    app.duct_rh = 79.0
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "HOLD_HIGH_RH"

    # 3. Owned High with Low on cooldown -> safely steps down to Medium (not Low) and caps voltage to 3.5V.
    app.duct_rh = 70.0
    app.steam_voltage = 8.0
    app.fan_low_lockout_until_ticks = 900
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Medium"]
    assert app.steam_voltage == pytest.approx(3.5)
    assert app.fan_optimizer_owned_high is False

    # 4. Owned High entering HYGIENIC_PURGE preserves ownership without overriding Purge's 15m boost,
    #    then hands back BEFORE auto_ventilation when transitioning to STANDBY.
    app.calls.clear()
    app.fan_optimizer_owned_high = True
    app.fsm_state = "HYGIENIC_PURGE"
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_owned_high is True

    # Target-met transition in evaluate_fsm must hand back High -> Medium BEFORE turning on auto_ventilation!
    app.calls.clear()
    app.fsm_state = "ACTIVE_CRUISE"
    app.room_dp = 50.0
    app.target_room_dp = 50.0
    app.evaluate_fsm()
    svc_order = [svc for svc, _ in app.calls]
    assert svc_order.index("select/select_option") < svc_order.index("switch/turn_on")
    assert app.fan_optimizer_owned_high is False

    # 4b. Ramp/poll grace window: stale "Medium" sensor 5s after escalating to High must NOT wipe owned_high!
    app_ramp = make_app(tmp_path, states_override={"input_text.hapsic_boiler_curve": curve})
    app_ramp.outdoor_t = 15.0
    app_ramp.outdoor_rh = 65.0
    _, app_ramp.outdoor_w = app_ramp.calc_psychrometrics(app_ramp.outdoor_t, app_ramp.outdoor_rh)
    app_ramp.room_t = 68.0
    app_ramp.room_rh = 40.0
    _, app_ramp.room_w = app_ramp.calc_psychrometrics(app_ramp.room_t, app_ramp.room_rh)
    app_ramp.supply_flow = 355.0
    app_ramp.supply_t = 54.0
    app_ramp.supply_rh = 50.0
    app_ramp.duct_ema_t = 57.0
    _, app_ramp.supply_w = app_ramp.calc_psychrometrics(app_ramp.supply_t, app_ramp.supply_rh)
    app_ramp.tick_counter = 200
    app_ramp._run_fan_optimizer()
    assert app_ramp.fan_optimizer_owned_high is True
    # 5s later (tick 201), HA still reports Medium -> owned_high MUST stay True during 60s ramp grace!
    app_ramp.tick_counter = 201
    app_ramp._run_fan_optimizer()
    assert app_ramp.fan_optimizer_owned_high is True
    # 65s later (tick 213), still reading Medium -> user lowered it -> owned_high clears cleanly.
    app_ramp.tick_counter = 213
    app_ramp._run_fan_optimizer()
    assert app_ramp.fan_optimizer_owned_high is False

    # 4c. Doubt-review regression: STANDBY/BYPASS during the 60s ramp grace (while HA still reports Medium)
    #     must STILL send Medium handback so Zehnder isn't left stranded on High once ramp completes!
    app_ramp.calls.clear()
    app_ramp.fan_optimizer_owned_high = True
    app_ramp.fan_optimizer_last_switch_ticks = 200
    app_ramp.tick_counter = 202  # 10s later, HA sensor still reports Medium
    app_ramp.states["sensor.zehnder_comfoair_q_a4cb9c_fan_level"] = "Medium"
    app_ramp.fsm_state = "STANDBY"
    app_ramp._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app_ramp.calls if svc == "select/select_option"] == ["Medium"]
    assert app_ramp.fan_optimizer_owned_high is False
    assert app_ramp.fan_optimizer_reason == "HANDBACK"

    # 5. Medium early brake rescues immediately to High even inside 15-min dwell.
    app2 = make_app(tmp_path, states_override={"input_text.hapsic_boiler_curve": curve})
    app2.fan_optimizer_last_switch_ticks = 190
    app2.tick_counter = 200
    app2.anti_cycle_braked = True
    app2._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app2.calls if svc == "select/select_option"] == ["High"]
    assert app2.fan_optimizer_owned_high is True
    assert app2.fan_optimizer_reason == "MED_EARLY_BRAKE"

    # 6. fan_high_enabled=False disables High escalation even in subfreezing duct-limited air.
    app3 = make_app(
        tmp_path,
        states_override={"input_text.hapsic_boiler_curve": curve},
        args_override={"fan_high_enabled": False},
    )
    app3.outdoor_t = 15.0
    app3.outdoor_rh = 65.0
    _, app3.outdoor_w = app3.calc_psychrometrics(app3.outdoor_t, app3.outdoor_rh)
    app3.room_t = 68.0
    app3.room_rh = 40.0
    _, app3.room_w = app3.calc_psychrometrics(app3.room_t, app3.room_rh)
    app3.supply_flow = 355.0
    app3.supply_t = 54.0
    app3.supply_rh = 50.0
    app3.duct_ema_t = 57.0
    _, app3.supply_w = app3.calc_psychrometrics(app3.supply_t, app3.supply_rh)
    choice3, _, _ = app3.evaluate_optimal_fan_speed("Medium")
    assert choice3 == "Medium"


def test_blocks_medium_to_low_during_ignition_stasis_and_rising_plume(tmp_path):
    """Reproduces Dec 24 16:05 HA restart bounce: never downshift Medium -> Low during ignition or surging plume."""
    # 1. Active preheat/stasis (e.g. 9.5 V cold ignition): hold Medium until boil settles.
    app = make_app(tmp_path)
    app.supply_t = 66.0
    app.supply_rh = 35.0
    app.duct_ema_t = 68.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.stasis_active = True
    app.boil_achieved = False
    app.steam_voltage = 9.5
    app.duct_rh = 60.0
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "HOLD_MED_FOR_IGNITION"

    # 2. Rising plume (dDP/dt >= 1.0 F/min) at ANY active firing voltage (>= 3.5 V) -> hold Medium!
    app.stasis_active = False
    app.boil_achieved = True
    app.steam_voltage = 3.5
    app.duct_derivative = 1.5
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "HOLD_MED_RISING_PLUME"

    # 2b. Post-ignition settle window holds Medium even if derivative momentarily dips < 1.0 F/min.
    app.duct_derivative = 0.3
    app.fan_ignition_settle_until_ticks = app.tick_counter + 10
    app._run_fan_optimizer()
    assert not [kw for svc, kw in app.calls if svc == "select/select_option"]
    assert app.fan_optimizer_reason == "HOLD_MED_FOR_IGNITION"

    # 3. Once ignition settle expires and plume settles (dDP/dt < 1.0 F/min) -> Low downshift is permitted.
    app.fan_ignition_settle_until_ticks = -1
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app.calls if svc == "select/select_option"] == ["Low"]

    # 4. Owned High stepping down during stasis_active must stop at Medium, never plunge straight to Low.
    app_hi = make_app(
        tmp_path,
        states_override={"sensor.zehnder_comfoair_q_a4cb9c_fan_level": "High"},
    )
    app_hi.fan_optimizer_owned_high = True
    app_hi.supply_flow = 547.0
    app_hi.supply_t = 66.0
    app_hi.supply_rh = 35.0
    app_hi.duct_ema_t = 68.0
    _, app_hi.supply_w = app_hi.calc_psychrometrics(app_hi.supply_t, app_hi.supply_rh)
    app_hi.stasis_active = True
    app_hi.steam_voltage = 9.5
    app_hi.duct_rh = 55.0
    app_hi._run_fan_optimizer()
    assert [kw["option"] for svc, kw in app_hi.calls if svc == "select/select_option"] == ["Medium"]


def test_python_and_native_cpp_fan_optimizer_parity(tmp_path):
    binary = tmp_path / "fan-optimizer-native"
    subprocess.run(
        [
            "c++",
            "-std=c++17",
            "-I",
            str(ROOT),
            "-I",
            str(ROOT / "tests/native/include"),
            str(ROOT / "tests/fan_optimizer_native.cpp"),
            str(ROOT / "components/hapsic/hapsic.cpp"),
            "-o",
            str(binary),
        ],
        check=True,
    )
    out = subprocess.check_output([str(binary)], text=True).strip().splitlines()
    assert out[-1] == "FAN_OPTIMIZER_PARITY_OK"
