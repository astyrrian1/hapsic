"""TDD regression & Python/C++ parity suite for v2.12.0 adaptive anti-cycling."""

import subprocess
from pathlib import Path

import hapsic_controller as module
import pytest

ROOT = Path(__file__).resolve().parent


def make_controller(tmp_path):
    app = module.HapsicController()
    app.args = {
        "recovery_path": str(tmp_path / "recovery.json"),
        "learning_backup_path": str(tmp_path / "backup.json"),
    }
    app.states = {
        "input_number.humidifier_max_capacity": "4.61",
        "input_number.hapsic_chi_ema": "1.0",
        "input_text.hapsic_boiler_curve": '{"v":2,"curve":[2.64,3.18,3.70,3.90],"counts":[1000,1000,1000,1000]}',
        app.SHELLY_LIGHT_ENTITY: "off",
    }
    app.get_state = lambda entity, attribute=None, **kw: app.states.get(entity)
    app.call_service = lambda *a, **kw: None
    app.initialize()
    app.fsm_state = "ACTIVE_CRUISE"
    app.dt = 5.0
    app.supply_flow = 320.0
    app.supply_t = 62.0
    app.supply_rh = 48.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 64.0
    app.duct_rh = 65.0
    app.raw_duct_rh = 65.0
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
    app.target_duct_dp = 60.0
    app.duct_derivative = 0.0
    return app


def test_boiler_curve_bin0_anchored_at_3_5v(tmp_path):
    app = make_controller(tmp_path)
    assert app._boiler_curve_bin_idx(3.49) == -1
    assert app._boiler_curve_bin_idx(3.5) == 0
    assert app._boiler_curve_bin_idx(3.99) == 0
    assert app._boiler_curve_bin_idx(4.0) == 1
    assert app._boiler_curve_bin_idx(6.0) == 2
    assert app._boiler_curve_bin_idx(8.0) == 3
    # At exact bin-0 rate (2.64 lb/h), feed-forward must anchor at 3.5 V (not 3.0 V).
    assert app.voltage_for_steam_rate(2.64) == pytest.approx(3.5)
    # Halfway to bin 0 scales linearly from 0 V to 3.5 V.
    assert app.voltage_for_steam_rate(1.32) == pytest.approx(1.75)


def test_phase1_asct_prevents_live_10s_short_cycle_when_boil_unconfirmed(tmp_path):
    """Reproduces the live 10s bug: ceiling cuts stasis leaving boil_achieved=False, then re-strikes."""
    app = make_controller(tmp_path)
    app.boil_achieved = False
    app.ever_fired = True
    app.steam_voltage = 0.0
    app.zero_volt_ticks = 2  # Only 10 seconds OFF!
    app.integrator_b = 5.0
    app.duct_rh = 84.5  # ceiling_volts = 5.5 V
    app.raw_duct_rh = 84.5
    app.execute_loop_b()
    assert app.steam_voltage == 0.0
    assert app.stasis_active is False
    assert app.integrator_b == pytest.approx(5.0)  # Frozen during ASCT!

    # After 60 ticks (5 minutes OFF), restart is allowed.
    app.zero_volt_ticks = 60
    app.duct_rh = 70.0
    app.raw_duct_rh = 70.0
    app.duct_dp, _ = app.calc_psychrometrics(app.duct_ema_t, 70.0)
    app.execute_loop_b()
    assert app.steam_voltage >= 3.5


def test_ceiling_curtailing_stasis_marks_boil_achieved(tmp_path):
    app = make_controller(tmp_path)
    app.boil_achieved = False
    app.ever_fired = False
    app.steam_voltage = 0.0
    app.duct_w = app.supply_w  # Cold duct (no pre-existing steam) -> enters stasis, then ceiling clips to 6.3 V
    app.duct_rh = 84.0  # ceiling_volts = 9.5 - 2*1.6 = 6.3 V (clips 9.5 V strike to 6.3 V)
    app.raw_duct_rh = 84.0
    app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(6.3)
    assert app.stasis_active is False
    assert app.boil_achieved is True


def test_warmed_duct_78_rh_target_cap_without_mutating_target(tmp_path):
    app = make_controller(tmp_path)
    app.boil_achieved = True
    app.ever_fired = True
    app.steam_voltage = 6.0
    app.duct_ema_t = 63.0
    app.duct_rh = 75.0
    app.raw_duct_rh = 75.0
    app.duct_dp, _ = app.calc_psychrometrics(63.0, 78.0)  # ~56.1°F (at 78% cap)
    app.target_duct_dp = 60.0  # Would demand ~89% RH (~9.5V) if uncapped!
    app.integrator_b = 0.0
    app.execute_loop_b()
    # Published target_duct_dp must remain untouched.
    assert app.target_duct_dp == 60.0
    # Capped target (~56.1°F) yields v_ff < 6.0V so downward slew starts instead of climbing!
    assert app.upward_rate_ticks == 0
    assert app.downward_rate_ticks == 1
    assert app.integrator_b == pytest.approx(0.0)


def test_predictive_taper_early_brake_and_integrator_rebase(tmp_path):
    app = make_controller(tmp_path)
    app.boil_achieved = True
    app.ever_fired = True
    app.steam_voltage = 7.0
    app.integrator_b = 200.0
    # Tick 1 establishes last_raw_duct_rh = 75.0
    app.raw_duct_rh = 75.0
    app.duct_rh = 75.0
    app.execute_loop_b()
    # Tick 2: raw RH rises +2.0 in 5s -> 15s projected = 77 + 6 = 83% -> taper limit = max(3.5, 9.5 - 7) = 3.5V!
    app.raw_duct_rh = 77.0
    app.duct_rh = 76.0
    pre_i = app.integrator_b
    app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(3.5)
    assert app.integrator_b <= pre_i

    # Tick 3: at 3.5 V, raw RH jumps to 81.0% (+4 in 5s -> projected = 93% >= 88%) -> 80% early brake -> 0.0 V!
    app.raw_duct_rh = 81.0
    app.duct_rh = 78.0
    app.execute_loop_b()
    assert app.steam_voltage == 0.0
    assert app.anti_cycle_braked is True


def test_adaptive_startup_pulse_screen_replaces_hardcoded_525(tmp_path):
    app = make_controller(tmp_path)
    # Learned bin 0 = 2.64 -> baseline = 2.64 * 1.15 = 3.036 lb/h (calibrated to real min-fire, NOT 4.0/5.25!).
    expected_base = 2.64 * 1.15
    assert app.baseline_startup_pulse() == pytest.approx(expected_base)
    assert app.startup_pulse_lb_h == pytest.approx(0.0)

    # Real Dec 22 house condition (321 m3/h, 61.7F, 53% RH): calibrated baseline 3.036 lb/h admits restart!
    app.supply_flow = 321.0
    app.supply_t = 61.7
    app.supply_rh = 53.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    assert app._startup_plume_saturates() is False

    # Simulate 3 early-brake aborts -> pulse adapts upward +0.35 lb/h capped at min(hw_cap, baseline + 1.0).
    hw_cap = app._startup_pulse_hardware_cap()
    max_pulse = min(hw_cap, expected_base + 1.00)
    for expected in (expected_base + 0.35, expected_base + 0.70, max_pulse):
        app.anti_cycle_braked = True
        app._update_anti_cycle_state(was_firing=True)
        assert app.startup_pulse_lb_h == pytest.approx(expected)

    # On a colder/wetter duct (58.0F/55% RH at 290 m3/h), adapted max_pulse screens out hot restart!
    app.supply_flow = 290.0
    app.supply_t = 58.0
    app.supply_rh = 55.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    assert app._startup_plume_saturates() is True
    app.ever_fired = True
    app.boil_achieved = True
    app.steam_voltage = 0.0
    app.zero_volt_ticks = 60
    app.duct_rh = 65.0
    app.raw_duct_rh = 65.0
    app.execute_loop_b()
    assert app.steam_voltage == 0.0

    # Warm-restart Tick 1 (duct_w == supply_w, no steam arrived yet) MUST NOT wipe adapted startup_pulse_lb_h!
    app.steam_voltage = 3.5
    app.boil_achieved = True
    app.stasis_active = False
    app.duct_rh = 55.0
    app.raw_duct_rh = 55.0
    app.duct_derivative = 0.0
    app.duct_w = app.supply_w
    app._update_anti_cycle_state(was_firing=True)
    assert app.startup_pulse_lb_h == pytest.approx(max_pulse)

    # Active refill freeze MUST NOT wipe adapted startup_pulse_lb_h!
    app.supply_flow = 355.0
    app.supply_t = 66.0
    app.supply_rh = 35.0
    _, app.supply_w = app.calc_psychrometrics(66.0, 35.0)
    app.duct_rh = 68.0
    app.raw_duct_rh = 68.0
    _, app.duct_w = app.calc_psychrometrics(68.0, 68.0)
    app.refill_freeze_ticks = 10
    app._update_anti_cycle_state(was_firing=True)
    assert app.startup_pulse_lb_h == pytest.approx(max_pulse)

    # Once real steaming cruise settles (>=0.75*min_fire in duct, <74% RH, refill clear), relaxes to baseline!
    app.refill_freeze_ticks = 0
    app._update_anti_cycle_state(was_firing=True)
    assert app.startup_pulse_lb_h == pytest.approx(expected_base)

    # BLOCKING-2 regression: bin-0-only trained curve [2.88, 0, 0, 0] on 4.61 lb/h unit must NOT paralyze adaptation!
    app_b0 = make_controller(tmp_path / "bin0_only")
    app_b0.MAX_CAPACITY = 4.61
    app_b0.boiler_curve = [2.88, 0.0, 0.0, 0.0]
    app_b0.boiler_curve_counts = [100, 0, 0, 0]
    assert app_b0.baseline_startup_pulse() == pytest.approx(2.88 * 1.15)
    app_b0.anti_cycle_braked = True
    app_b0.steam_voltage = 0.0
    app_b0._update_anti_cycle_state(was_firing=True)
    assert app_b0.startup_pulse_lb_h == pytest.approx(2.88 * 1.15 + 0.35)

    # Low-capacity unit (<2.0 lb/h) stays bounded by physical hardware capacity.
    app_lo = make_controller(tmp_path / "low_cap")
    app_lo.MAX_CAPACITY = 1.5
    app_lo.boiler_curve = [0.0, 0.0, 0.0, 0.0]
    app_lo.boiler_curve_counts = [0, 0, 0, 0]
    assert app_lo.baseline_startup_pulse() == pytest.approx(1.5)


def test_soft_start_ignition_caps_tight_duct_and_keeps_9_5_on_open_duct(tmp_path):
    """Phase 1/2 soft-start avoids filling the canister to 100% when warmed duct is RH-limited."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = False
    app.ever_fired = False
    app.steam_voltage = 0.0
    # Cool/tight inlet on Medium (355 m3/h, 59.4F, 48% RH, duct 61F) -> duct_cap_78 ~3.3 lb/h -> ~4.5 V!
    app.supply_flow = 355.0
    app.supply_t = 59.4
    app.supply_rh = 48.0
    app.duct_ema_t = 61.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_rh = 50.0
    app.raw_duct_rh = 50.0
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 50.0)
    app.execute_loop_b()
    assert app.stasis_active is True
    assert 4.5 <= app.steam_voltage <= 6.0
    stasis_v = app.steam_voltage

    # Phase 2 shatter seeds integrator_b from stasis_v (not 9.5 V!).
    app.duct_derivative = 1.5
    app.execute_loop_b()
    assert app.stasis_active is False
    assert app.boil_achieved is True
    assert app.steam_voltage == pytest.approx(stasis_v)

    # Warm, dry, high-flow duct (450 m3/h, 68F, 30% RH) -> full 9.5 V ignition overdrive preserved!
    app2 = make_controller(tmp_path)
    app2.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app2.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app2.boil_achieved = False
    app2.ever_fired = False
    app2.steam_voltage = 0.0
    app2.supply_flow = 450.0
    app2.supply_t = 68.0
    app2.supply_rh = 30.0
    app2.duct_ema_t = 70.0
    _, app2.supply_w = app2.calc_psychrometrics(app2.supply_t, app2.supply_rh)
    app2.duct_rh = 35.0
    app2.raw_duct_rh = 35.0
    app2.duct_dp, app2.duct_w = app2.calc_psychrometrics(app2.duct_ema_t, 35.0)
    app2.execute_loop_b()
    assert app2.stasis_active is True
    assert app2.steam_voltage == pytest.approx(9.5)


def test_boiler_curve_settling_gate_blocks_ramp_up_and_boil_down_transients(tmp_path):
    """Reproduces Dec 23 19:20-19:54 corruption: post-9.5V boil-down must not poison bin 0."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.supply_flow = 355.0
    dry_air_lbs_hr = app.supply_flow * 0.5886 * 60.0 * app.RHO

    def step(volts, lbs_hr, boiling=True, stasis=False):
        app.steam_voltage = volts
        app.boil_achieved = boiling
        app.stasis_active = stasis
        app.duct_w = app.supply_w + lbs_hr * 7000.0 / dry_air_lbs_hr
        app.run_diagnostics()

    # 1. Start from OFF/stasis, enter 9.5 V with low ramp-up steam (0.5 lb/h) for 4 min (< 5 min): bin 3 untouched!
    step(0.0, 0.0, boiling=False, stasis=False)
    for _ in range(48):  # 48 * 5s = 240s < 300s
        step(9.5, 0.5, boiling=True, stasis=False)
    assert app.boiler_curve_counts[3] == 1000
    assert app.boiler_curve[3] == pytest.approx(4.77)

    # 2. Drop 9.5 V -> 3.5 V with 4.5 lb/h boil-down surge for 29 min (< 30 min): bin 0 untouched!
    for _ in range(348):  # 348 * 5s = 1740s < 1800s
        step(3.5, 4.5, boiling=True, stasis=False)
    assert app.boiler_curve_counts[0] == 1000
    assert app.boiler_curve[0] == pytest.approx(2.64)

    # 3. Mid-boil-down upward bounce (3.5 V -> 4.5 V at min 5) must carry over remaining settle (~25 min)!
    step(9.5, 4.77, boiling=True, stasis=False)
    for _ in range(60):  # 5 min at 3.5 V (remaining = 25 min = 1500s)
        step(3.5, 4.5, boiling=True, stasis=False)
    for _ in range(120):  # 10 min at 4.5 V (< carried-over 25 min -> bin 1 still untouched!)
        step(4.5, 4.4, boiling=True, stasis=False)
    assert app.boiler_curve_counts[1] == 1000
    assert app.boiler_curve[1] == pytest.approx(3.60)

    # 4. Holding steady past the 30-min settle window learns cleanly!
    for _ in range(365):  # 365 * 5s = 1825s >= 1800s
        step(3.5, 2.40, boiling=True, stasis=False)
    assert app.boiler_curve_counts[0] > 1000
    assert app.boiler_curve[0] < 2.64


def test_refill_dip_freeze_blocks_chasing_quench_and_bounds_to_120s(tmp_path):
    """Reproduces Dec 23 23:46 refill quench: freeze upward slew & integrator, release on rebound or 120s max."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.0
    app.duct_ema_t = 62.0
    app.steam_voltage = 6.0
    app.integrator_b = 10.0
    app.upward_rate_ticks = 11

    # Establish steady cruise at 76.9% RH
    app.duct_rh = 76.9
    app.raw_duct_rh = 76.9
    app.duct_dp, _ = app.calc_psychrometrics(62.0, 76.9)
    app.execute_loop_b()
    assert app.refill_freeze_ticks == 0

    # Cold tap water fill plunges raw RH 76.9% -> 56.6% -> 54.2% while Loop B wants >6.0 V
    app.integrator_b = 10.0
    app.upward_rate_ticks = 11
    for rh in (56.6, 54.2, 54.5):
        app.raw_duct_rh = rh
        app.duct_rh = 0.9 * app.duct_rh + 0.1 * rh
        app.duct_dp, _ = app.calc_psychrometrics(62.0, app.duct_rh)
        app.execute_loop_b()
        assert app.refill_freeze_ticks > 0
        assert app.steam_voltage == pytest.approx(6.0)
        assert app.upward_rate_ticks == 0
        assert app.integrator_b == pytest.approx(10.0)

    # Re-boil recovers within 2% of pre-refill peak (75.5% rising) -> releases early!
    app.raw_duct_rh = 75.5
    app.duct_rh = 75.0
    app.duct_dp, _ = app.calc_psychrometrics(62.0, 75.0)
    app.execute_loop_b()
    assert app.refill_freeze_ticks == 0

    # Doubt-review regression: sustained permanent drop (76% -> 55% forever) must NOT stay frozen past 24 ticks (120s).
    app2 = make_controller(tmp_path)
    app2.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app2.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app2.boil_achieved = True
    app2.ever_fired = True
    app2.supply_flow = 355.0
    app2.duct_ema_t = 62.0
    app2.steam_voltage = 5.0
    app2.duct_rh = 76.0
    app2.raw_duct_rh = 76.0
    app2.duct_dp, _ = app2.calc_psychrometrics(62.0, 76.0)
    app2.execute_loop_b()
    # Drop permanently to 55% RH
    app2.raw_duct_rh = 55.0
    app2.duct_rh = 55.0
    app2.duct_dp, _ = app2.calc_psychrometrics(62.0, 55.0)
    app2.execute_loop_b()
    assert app2.refill_freeze_ticks == app2.REFILL_FREEZE_TICKS  # 24 ticks
    for _ in range(app2.REFILL_FREEZE_TICKS):
        app2.execute_loop_b()
    assert app2.refill_freeze_ticks == 0
    # Next tick must NOT re-trigger freeze and must allow upward slew ticks to advance
    app2.execute_loop_b()
    assert app2.refill_freeze_ticks == 0
    assert app2.upward_rate_ticks >= 1


def test_near_ceiling_upward_slew_and_cruise_anti_windup(tmp_path):
    """Fresher Loop B slew: 45s (9 ticks) <74% RH, 180s (36 ticks) in [74%, 76.5%), hold >=76.5%, 20s (4 ticks) down."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.0
    app.duct_ema_t = 62.0
    app.steam_voltage = 5.0
    app.integrator_b = 200.0  # Huge carried-over windup!
    app.duct_rh = 75.5
    app.raw_duct_rh = 75.5
    app.duct_dp, _ = app.calc_psychrometrics(62.0, 75.5)

    # Tick 1 trims carried-over integrator_b near max(prev_voltage, v_ff) + 0.5
    app.execute_loop_b()
    assert app.integrator_b < 200.0
    # 12 ticks (60s) at 75.5% RH must NOT step up yet (needs 36 ticks = 180s near ceiling to preserve 300s bin dwell)
    for _ in range(11):
        app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(5.0)
    # By 36 ticks (180s) total, steps up +0.5 V cleanly
    for _ in range(24):
        app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(5.5)

    # Below 74% RH (65%): 9 ticks (45s) steps up +0.5 V responsively (25% fresher than old 60s!)
    app2 = make_controller(tmp_path)
    app2.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app2.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app2.boil_achieved = True
    app2.ever_fired = True
    app2.supply_flow = 355.0
    app2.duct_ema_t = 62.0
    app2.steam_voltage = 5.0
    app2.integrator_b = 100.0
    app2.duct_rh = 65.0
    app2.raw_duct_rh = 65.0
    app2.duct_dp, _ = app2.calc_psychrometrics(62.0, 65.0)
    for _ in range(8):
        app2.execute_loop_b()
    assert app2.steam_voltage == pytest.approx(5.0)
    app2.execute_loop_b()
    assert app2.steam_voltage == pytest.approx(5.5)

    # Downward modulation slew steps down -0.5 V in 4 ticks (20s vs old 30s)
    app_dn = make_controller(tmp_path)
    app_dn.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app_dn.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app_dn.boil_achieved = True
    app_dn.ever_fired = True
    app_dn.supply_flow = 355.0
    app_dn.duct_ema_t = 62.0
    app_dn.target_duct_dp = 50.0  # Lower target -> quantized_target < 6.0 V
    app_dn.steam_voltage = 6.0
    app_dn.integrator_b = 0.0
    app_dn.duct_rh = 68.0
    app_dn.raw_duct_rh = 68.0
    app_dn.duct_dp, _ = app_dn.calc_psychrometrics(62.0, 68.0)
    for _ in range(3):
        app_dn.execute_loop_b()
    assert app_dn.steam_voltage == pytest.approx(6.0)
    app_dn.execute_loop_b()
    assert app_dn.steam_voltage == pytest.approx(5.5)

    # Aged canister needing prev_voltage=6.5V (> v_ff) at 75.5% RH must NOT be starved below prev_voltage
    app3 = make_controller(tmp_path)
    app3.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app3.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app3.boil_achieved = True
    app3.ever_fired = True
    app3.supply_flow = 355.0
    app3.duct_ema_t = 62.0
    app3.steam_voltage = 6.5
    app3.integrator_b = 150.0
    app3.duct_rh = 75.5
    app3.raw_duct_rh = 75.5
    app3.duct_dp, _ = app3.calc_psychrometrics(62.0, 75.5)
    app3.execute_loop_b()
    assert app3.steam_voltage == pytest.approx(6.5)
    assert app3.integrator_b >= 20.0  # Preserves trim needed to hold 6.5-7.0V


def test_e2e_live_dec23_refill_cycle_prevents_7_45v_overshoot(tmp_path):
    """End-to-end replay of Dec 23 23:44-23:48 live refill dip through full Loop B + diagnostics."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.0
    app.supply_t = 58.5
    app.supply_rh = 47.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 61.5
    app.target_duct_dp = 60.0
    app.steam_voltage = 5.95
    app.integrator_b = 80.0  # Simulates pre-refill carried-over windup that caused 7.45 V live!

    # Replay the actual 23:44 -> 23:48 raw RH sequence (20s steps expanded to 5s ticks)
    rh_trace = (
        [76.9] * 12     # 60s steady near 77%
        + [75.9] * 12   # 60s slight pre-refill sag
        + [73.4] * 4    # 20s dipping
        + [56.6] * 4    # 20s cold fill water opens
        + [54.2] * 6    # 30s peak quench
        + [69.7] * 4    # 20s re-boil rising
        + [74.1] * 4    # 20s re-boil rising
        + [77.4] * 4    # 20s recovered!
    )
    max_v = 0.0
    learned_during_freeze = 0
    for raw_rh in rh_trace:
        app.raw_duct_rh = raw_rh
        app.duct_rh = 0.9 * app.duct_rh + 0.1 * raw_rh
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
        app.execute_loop_b()
        before_counts = list(app.boiler_curve_counts)
        app.run_diagnostics()
        if app.refill_freeze_ticks > 0 and app.boiler_curve_counts != before_counts:
            learned_during_freeze += 1
        max_v = max(max_v, app.steam_voltage)

    # Live pre-fix climbed 5.95 -> 7.45 V right into the fill valve; new controller stays <= 6.5 V!
    assert max_v <= 6.5, f"Expected <=6.5V through refill dip, saw {max_v}V"
    assert learned_during_freeze == 0  # Boiler curve learning paused during cold-water refill quench!


def test_integration_fan_switch_and_deliberate_downshift_do_not_false_freeze(tmp_path):
    """Integration: fan optimizer speed switch and deliberate downward slew/taper never false-freeze."""
    app = make_controller(tmp_path)
    app.states.update(
        {
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
            "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Manual (permanent)",
            "sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Balanced",
            "sensor.zehnder_occupancy_policy": "Manual",
        }
    )
    app.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.bypass_state = 0.0
    app.room_t, app.room_rh = 68.0, 40.0
    _, app.room_w = app.calc_psychrometrics(app.room_t, app.room_rh)
    app.outdoor_t, app.outdoor_rh = 15.0, 65.0
    _, app.outdoor_w = app.calc_psychrometrics(app.outdoor_t, app.outdoor_rh)
    app.supply_flow = 355.0
    app.supply_t, app.supply_rh = 54.0, 50.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 57.0
    app.duct_rh = 76.0
    app.raw_duct_rh = 76.0
    app.steam_voltage = 6.0
    app.refill_peak_rh = 76.0
    app.refill_freeze_ticks = 15
    app.fan_optimizer_last_switch_ticks = -1000
    app.tick_counter = 500
    # Fan optimizer escalates Medium -> High -> must clear refill_peak_rh & refill_freeze_ticks
    app._run_fan_optimizer()
    assert app.fan_optimizer_owned_high is True
    assert app.refill_freeze_ticks == 0
    assert app.refill_peak_rh != app.refill_peak_rh  # NaN

    # Deliberate predictive-taper downshift lowers refill_peak_rh so normal post-taper cooling won't false-freeze
    app2 = make_controller(tmp_path)
    app2.boil_achieved = True
    app2.ever_fired = True
    app2.steam_voltage = 7.0
    app2.duct_rh = 76.0
    app2.raw_duct_rh = 76.0
    app2.execute_loop_b()
    # Trigger taper clamp (76 -> 78 -> projected 84% -> drops 7.0 -> 3.5V)
    app2.raw_duct_rh = 78.0
    app2.duct_rh = 77.0
    app2.execute_loop_b()
    assert app2.steam_voltage < 7.0
    assert app2.refill_peak_rh <= 78.0


def test_refill_rebound_below_76_rh_does_not_sawtooth_voltage(tmp_path):
    """Reproduces Dec 24 01:23 & 01:39 live sawtooth: refill rebound in 55-75% RH must NOT slam to 3.5 V."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.87, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.0
    app.supply_t = 59.4
    app.supply_rh = 44.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 62.1
    app.target_duct_dp = 60.0
    app.steam_voltage = 6.0
    app.integrator_b = 20.0

    # Actual Dec 24 01:38-01:40 5-second sampled raw duct RH trace across a full refill dip & rebound
    rh_trace = [
        74.0, 73.8, 73.4, 71.1, 65.8, 59.8, 56.0, 56.2,
        61.7, 67.5, 70.6, 73.4, 75.4, 76.2, 76.9, 77.7,
    ]
    min_v = 9.5
    voltages = []
    for raw_rh in rh_trace:
        app.raw_duct_rh = raw_rh
        app.duct_rh = 0.8 * app.duct_rh + 0.2 * raw_rh
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
        app.execute_loop_b()
        voltages.append(app.steam_voltage)
        min_v = min(min_v, app.steam_voltage)

    # Pre-fix slammed 6.0 -> 3.5 V at 67.5% RH; post-fix holds 6.0 V through 76.9% and trims gently to >= 5.0 V at 77.7%
    assert min_v >= 5.0, f"Sawtooth false taper during refill rebound! voltages={voltages}"
    assert all(v == pytest.approx(6.0) for v in voltages[:-1]), f"Unexpected drop below 77% RH: {voltages}"

    # Safety invariant 1: Startup/stasis (not boiled yet) MUST keep full 15s slope projection even below 76% RH!
    app_stasis = make_controller(tmp_path)
    app_stasis.boil_achieved = False
    app_stasis.stasis_active = True
    app_stasis.stasis_voltage = 7.5
    app_stasis.stasis_timer = 100
    app_stasis.steam_voltage = 7.5
    app_stasis.raw_duct_rh = 63.0
    app_stasis.duct_rh = 63.0
    app_stasis.duct_dp, _ = app_stasis.calc_psychrometrics(app_stasis.duct_ema_t, 63.0)
    app_stasis.execute_loop_b()
    # Huge +6% jump in 5s during startup stasis (63 -> 69 -> projected 87%) MUST still curtail stasis!
    app_stasis.raw_duct_rh = 69.0
    app_stasis.duct_rh = 65.0
    app_stasis.duct_dp, _ = app_stasis.calc_psychrometrics(app_stasis.duct_ema_t, 65.0)
    app_stasis.execute_loop_b()
    assert app_stasis.steam_voltage == pytest.approx(3.5)
    assert app_stasis.stasis_active is False

    # Safety invariant 2: Boiled cruise rapid overshoot AT/ABOVE 76% RH still tapers immediately!
    app_hi = make_controller(tmp_path)
    app_hi.boil_achieved = True
    app_hi.ever_fired = True
    app_hi.steam_voltage = 7.0
    app_hi.raw_duct_rh = 74.0
    app_hi.duct_rh = 74.0
    app_hi.execute_loop_b()
    app_hi.raw_duct_rh = 76.5  # >= 76%, +2.5%/5s -> projected 84.0% -> taper to 3.5 V
    app_hi.duct_rh = 75.0
    app_hi.execute_loop_b()
    assert app_hi.steam_voltage == pytest.approx(3.5)


def test_warm_restart_resumes_at_min_fire_without_cold_9_5v_blast(tmp_path):
    """Reproduces Dec 24 16:05 HA/AppDaemon reload while canister is already boiling hot."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = False
    app.ever_fired = False
    app.stasis_active = False
    app.steam_voltage = 0.0
    app.supply_flow = 355.0
    app.supply_t = 62.6
    app.supply_rh = 32.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 64.0
    app.duct_rh = 60.6
    app.raw_duct_rh = 60.6
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
    app.target_duct_dp = 58.0

    # Tick 1 after reload: duct already carries ~2.2 lb/h live steam at 60.6% RH -> warm-resume at 3.5 V!
    app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(3.5)
    assert app.boil_achieved is True
    assert app.stasis_active is False

    # Boundary 1: Genuinely cold start (duct_rh=35%, duct_w ≈ supply_w) MUST still enter stasis preheat!
    cold = make_controller(tmp_path)
    cold.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    cold.boiler_curve_counts = [1000, 1000, 1000, 1000]
    cold.boil_achieved = False
    cold.ever_fired = False
    cold.steam_voltage = 0.0
    cold.supply_flow = 450.0
    cold.supply_t = 68.0
    cold.supply_rh = 30.0
    _, cold.supply_w = cold.calc_psychrometrics(cold.supply_t, cold.supply_rh)
    cold.duct_ema_t = 68.0
    cold.duct_rh = 31.0
    cold.raw_duct_rh = 31.0
    cold.duct_dp, cold.duct_w = cold.calc_psychrometrics(cold.duct_ema_t, cold.duct_rh)
    cold.execute_loop_b()
    assert cold.stasis_active is True
    assert cold.steam_voltage == pytest.approx(9.5)

    # Boundary 2: Humid shoulder air with NO steam (duct_w == supply_w at 58% RH) MUST still enter stasis!
    humid = make_controller(tmp_path)
    humid.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    humid.boiler_curve_counts = [1000, 1000, 1000, 1000]
    humid.boil_achieved = False
    humid.ever_fired = False
    humid.steam_voltage = 0.0
    humid.supply_flow = 355.0
    humid.supply_t = 62.0
    humid.supply_rh = 58.0
    _, humid.supply_w = humid.calc_psychrometrics(humid.supply_t, humid.supply_rh)
    humid.duct_ema_t = 62.0
    humid.duct_rh = 58.0
    humid.raw_duct_rh = 58.0
    humid.duct_dp, humid.duct_w = humid.calc_psychrometrics(humid.duct_ema_t, humid.duct_rh)
    humid.execute_loop_b()
    assert humid.stasis_active is True
    assert humid.boil_achieved is False

    # Boundary 3: Dry duct below 45% RH even with sensor offset MUST still enter stasis!
    dry_off = make_controller(tmp_path)
    dry_off.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    dry_off.boiler_curve_counts = [1000, 1000, 1000, 1000]
    dry_off.boil_achieved = False
    dry_off.ever_fired = False
    dry_off.steam_voltage = 0.0
    dry_off.supply_flow = 355.0
    dry_off.supply_t = 66.0
    dry_off.supply_rh = 20.0
    _, dry_off.supply_w = dry_off.calc_psychrometrics(dry_off.supply_t, dry_off.supply_rh)
    dry_off.duct_ema_t = 66.0
    dry_off.duct_rh = 40.0
    dry_off.raw_duct_rh = 40.0
    dry_off.duct_dp, dry_off.duct_w = dry_off.calc_psychrometrics(dry_off.duct_ema_t, dry_off.duct_rh)
    dry_off.execute_loop_b()
    assert dry_off.stasis_active is True
    assert dry_off.boil_achieved is False

    # Boundary 4: duct_temp_fallback_active (70 F synthetic duct temp) MUST NOT false-trigger warm restart!
    fb = make_controller(tmp_path)
    fb.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    fb.boiler_curve_counts = [1000, 1000, 1000, 1000]
    fb.boil_achieved = False
    fb.ever_fired = False
    fb.steam_voltage = 0.0
    fb.supply_flow = 355.0
    fb.supply_t = 58.0
    fb.supply_rh = 48.0
    _, fb.supply_w = fb.calc_psychrometrics(fb.supply_t, fb.supply_rh)
    fb.duct_ema_t = 70.0
    fb.duct_temp_fallback_active = True
    fb.duct_rh = 48.0
    fb.raw_duct_rh = 48.0
    fb.duct_dp, fb.duct_w = fb.calc_psychrometrics(70.0, 48.0)
    fb.execute_loop_b()
    assert fb.stasis_active is True
    assert fb.boil_achieved is False

    # Boundary 5: Wet reload (duct_rh=86%, ceiling=3.1V -> 0.0V) rolls back boil_achieved so Tick 2 does NOT hit ASCT!
    wet = make_controller(tmp_path)
    wet.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    wet.boiler_curve_counts = [1000, 1000, 1000, 1000]
    wet.boil_achieved = False
    wet.ever_fired = False
    wet.steam_voltage = 0.0
    wet.supply_flow = 355.0
    wet.supply_t = 62.6
    wet.supply_rh = 32.0
    _, wet.supply_w = wet.calc_psychrometrics(wet.supply_t, wet.supply_rh)
    wet.duct_ema_t = 64.0
    wet.duct_rh = 86.0
    wet.raw_duct_rh = 86.0
    wet.duct_dp, wet.duct_w = wet.calc_psychrometrics(wet.duct_ema_t, wet.duct_rh)
    wet.execute_loop_b()
    assert wet.steam_voltage == pytest.approx(0.0)
    assert wet.boil_achieved is False
    assert wet.fan_ignition_settle_until_ticks == -1
    # Tick 2 after RH clears to 70% -> immediately resumes warmly at 3.5 V (no 5-min ASCT lockout!)
    wet.duct_rh = 70.0
    wet.raw_duct_rh = 70.0
    wet.duct_dp, wet.duct_w = wet.calc_psychrometrics(wet.duct_ema_t, wet.duct_rh)
    wet.execute_loop_b()
    assert wet.steam_voltage == pytest.approx(3.5)
    assert wet.boil_achieved is True


def test_closed_loop_warm_reload_holds_medium_protects_curve_and_ramps_smoothly(tmp_path):
    """Multi-tick closed-loop Dec 24 16:04 reload simulation: no 9.5 V spike, no early Med->Low, no curve poisoning."""
    app = make_controller(tmp_path)
    app.states.update(
        {
            "sensor.zehnder_comfoair_q_a4cb9c_fan_level": "Medium",
            "sensor.zehnder_comfoair_q_a4cb9c_operating_mode": "Manual (limited)",
            "sensor.zehnder_comfoair_q_a4cb9c_balance_mode": "Balanced",
            "sensor.zehnder_comfoair_q_a4cb9c_bypass_state": "0.0",
            "sensor.zehnder_occupancy_policy": "Manual",
        }
    )
    calls = []
    app.call_service = lambda svc, **kw: calls.append((svc, kw))
    app.boiler_curve = [2.64, 3.60, 4.15, 4.77]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = False
    app.ever_fired = False
    app.stasis_active = False
    app.steam_voltage = 0.0
    app.tick_counter = 1
    app.fan_optimizer_last_switch_ticks = -180
    app.supply_flow = 355.0
    app.supply_t = 66.0
    app.supply_rh = 32.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.room_t = 70.0
    app.room_rh = 44.0
    _, app.room_w = app.calc_psychrometrics(app.room_t, app.room_rh)
    app.outdoor_t = 38.0
    app.outdoor_rh = 30.0
    _, app.outdoor_w = app.calc_psychrometrics(app.outdoor_t, app.outdoor_rh)
    app.duct_ema_t = 67.5
    app.duct_rh = 60.6
    app.raw_duct_rh = 60.6
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
    app.target_duct_dp = 60.0

    # Run 24 ticks (120s) post-reload: must hold Medium, stay smooth (3.5 -> 4.0 V, never 9.5 or 0.0),
    # and never corrupt boiler_curve[0] during the 30-min step-down settle window.
    voltages = []
    for tick in range(1, 25):
        app.tick_counter = tick
        was_firing = app.steam_voltage >= 3.5
        app.execute_loop_b()
        app._update_anti_cycle_state(was_firing)
        app._run_fan_optimizer()
        app.run_diagnostics()
        voltages.append(app.steam_voltage)

    assert voltages[0] == pytest.approx(3.5)
    assert max(voltages) <= 4.5, f"Unexpected preheat spike after warm reload: {voltages}"
    assert min(voltages) >= 3.5, f"Unexpected 0V early-brake trip after warm reload: {voltages}"
    assert not [
        kw for svc, kw in calls if svc == "select/select_option"
    ], "Must hold Medium during 120s post-reload settle"
    assert app.fan_optimizer_reason == "HOLD_MED_FOR_IGNITION"
    assert app.boiler_curve[0] == pytest.approx(2.64)
    assert app.boiler_curve_counts[0] == 1000

    # Tick 25 (after 120s settle expires, derivative settled) -> Low downshift is now allowed cleanly.
    app.tick_counter = 25
    app.duct_derivative = 0.2
    app._run_fan_optimizer()
    assert [kw["option"] for svc, kw in calls if svc == "select/select_option"] == ["Low"]


def test_dec25_live_post_refill_reboil_surge_eliminates_3_5v_sawtooth(tmp_path):
    """Reproduces Dec 25 01:03:25-01:06:15 live sawtooth: +35s/+50s post-freeze ~1.08% re-boil steps
    into 78.3-79.4% RH must trim smoothly to ~6.0-6.15 V instead of slamming to 3.5 V, while
    a genuine >1.5%/5s surge inside grace STILL brakes immediately."""
    app = make_controller(tmp_path / "dec25")
    app.boiler_curve = [2.878, 3.594, 4.093, 5.119]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 356.17
    app.supply_t = 60.26
    app.supply_rh = 42.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 62.9
    app.target_duct_dp = 60.0
    app.steam_voltage = 6.5
    app.integrator_b = 0.0
    app.duct_rh = 72.1

    live_trace = [
        72.10, 72.10, 72.10, 72.10,
        67.20, 54.80, 49.90, 51.20, 58.40, 66.10,
        71.58,  # +0s: exits refill_freeze
        73.10, 74.60, 76.12, 76.12, 77.25, 77.25,  # +30s
        78.33,  # +35s: +1.08% Shelly report-on-change step above 77.5%
        78.33, 78.33,
        79.35,  # +50s: +1.02% Shelly report-on-change step
        79.35, 78.30, 77.40, 76.90, 76.90, 76.90,
    ]
    voltages = []
    for raw_rh in live_trace:
        app.raw_duct_rh = raw_rh
        app.duct_rh = 0.9 * app.duct_rh + 0.1 * raw_rh
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
        app.execute_loop_b()
        voltages.append(app.steam_voltage)

    # Pre-fix slammed 6.5 -> 3.9 -> 3.5 V; post-fix trims smoothly into 6.0-6.5 V without ever crashing < 5.5 V!
    assert min(voltages) >= 5.5, f"Post-refill re-boil sawtooth crash still occurred! voltages={voltages}"
    assert max(voltages) <= 6.5, f"Chased refill quench upward! voltages={voltages}"
    assert voltages[-1] < 6.5, f"Expected smooth proportional trim at 79.35% RH: voltages={voltages}"

    # Safety boundary: genuine fast surge (+2.5% in 5s > 1.5% quantum) INSIDE post-refill grace MUST brake to 3.5 V!
    surge = make_controller(tmp_path / "dec25_surge")
    surge.boiler_curve = [2.878, 3.594, 4.093, 5.119]
    surge.boiler_curve_counts = [1000, 1000, 1000, 1000]
    surge.boil_achieved = True
    surge.ever_fired = True
    surge.supply_flow = 356.17
    surge.supply_t = 60.26
    surge.supply_rh = 42.0
    _, surge.supply_w = surge.calc_psychrometrics(surge.supply_t, surge.supply_rh)
    surge.duct_ema_t = 62.9
    surge.target_duct_dp = 60.0
    surge.steam_voltage = 6.5
    surge.duct_rh = 74.0
    for raw_rh in (74.0, 62.0, 73.0, 76.5):
        surge.raw_duct_rh = raw_rh
        surge.duct_rh = 0.9 * surge.duct_rh + 0.1 * raw_rh
        surge.duct_dp, _ = surge.calc_psychrometrics(surge.duct_ema_t, surge.duct_rh)
        surge.execute_loop_b()
    assert surge.refill_rebound_grace_ticks > 0
    # Sudden +2.5% jump in 5s (76.5 -> 79.0 > 1.5% quantum) -> projected 86.5% -> must brake immediately to 3.5 V!
    surge.raw_duct_rh = 79.0
    surge.duct_rh = 77.0
    surge.duct_dp, _ = surge.calc_psychrometrics(surge.duct_ema_t, 77.0)
    surge.execute_loop_b()
    assert surge.steam_voltage == pytest.approx(3.5)


def test_shelly_quantized_1pct_rh_step_does_not_slam_taper_voltage(tmp_path):
    """Reproduces Dec 24 20:06 & 21:02 live Shelly 1%-deadband taper slams while preserving surge brake."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.88, 3.59, 4.15, 5.12]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.5
    app.supply_t = 61.16
    app.supply_rh = 39.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 63.72
    app.target_duct_dp = 60.0
    app.steam_voltage = 7.5
    app.integrator_b = 0.0

    # Shelly holds 75.14% unchanged for 50s (10 ticks), then emits +1.11% deadband step to 76.25%
    for _ in range(10):
        app.raw_duct_rh = 75.14
        app.duct_rh = 75.14
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 75.14)
        app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(7.5)

    app.raw_duct_rh = 76.25
    app.duct_rh = 75.25
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 75.25)
    app.execute_loop_b()
    # True slope is +1.11% / 55s -> 15s projection ~76.55% (taper ~8.95V), must NOT slam 7.5V -> 5.92V!
    assert app.steam_voltage >= 7.0, f"Quantized 1% step falsely slammed voltage to {app.steam_voltage}V"

    # Safety boundary: genuine rapid +2.5% jump in 5s after a flat spell MUST still use dt=5s and taper immediately!
    app_surge = make_controller(tmp_path)
    app_surge.boiler_curve = [2.88, 3.59, 4.15, 5.12]
    app_surge.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app_surge.boil_achieved = True
    app_surge.ever_fired = True
    app_surge.steam_voltage = 7.5
    for _ in range(10):
        app_surge.raw_duct_rh = 75.0
        app_surge.duct_rh = 75.0
        app_surge.duct_dp, _ = app_surge.calc_psychrometrics(app_surge.duct_ema_t, 75.0)
        app_surge.execute_loop_b()
    app_surge.raw_duct_rh = 77.5  # +2.5% > 1.5% quantum -> genuine fast surge -> projected 85.0% -> 3.5V!
    app_surge.duct_rh = 75.5
    app_surge.duct_dp, _ = app_surge.calc_psychrometrics(app_surge.duct_ema_t, 75.5)
    app_surge.execute_loop_b()
    assert app_surge.steam_voltage == pytest.approx(3.5)


def test_ceiling_78_cap_holds_upward_slew_at_76_5_and_trims_optimistic_vff_without_trap(tmp_path):
    """Reproduces Dec 24 21:24-21:32 over-fill: holds >=76.5% RH, trims optimistic v_ff above 78.8%, unwinds cleanly."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.88, 3.59, 4.15, 5.12]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.5
    app.supply_t = 61.16
    app.supply_rh = 39.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.duct_ema_t = 63.72
    app.target_duct_dp = 60.0  # cap_dp_78 ~56.73F -> v_ff ~8.78V (9.0V)
    app.steam_voltage = 7.5
    app.integrator_b = 0.0

    # 1. At 76.8% RH (>=76.5% ceiling hold band), Loop B must NOT climb 7.5 -> 8.0 V even after 60 ticks!
    app.duct_rh = 76.8
    app.raw_duct_rh = 76.8
    app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 76.8)
    for _ in range(60):
        app.execute_loop_b()
    assert app.steam_voltage == pytest.approx(7.5)
    assert app.upward_rate_ticks == 0

    # 2. Steady 79.8% RH at 5.0 V with optimistic v_ff (~5.8 V, where taper_limit = 5.7V > 5.0V cannot clamp):
    # old +/-1.5F deadband + integrator_b>=0 left voltage stuck at 5.0V forever; new ceiling trim steps down to 4.5V!
    trim = make_controller(tmp_path)
    trim.boiler_curve = [2.20, 3.00, 4.15, 5.12]
    trim.boiler_curve_counts = [1000, 1000, 1000, 1000]
    trim.boil_achieved = True
    trim.ever_fired = True
    trim.supply_flow = 355.0
    trim.supply_t = 61.0
    trim.supply_rh = 50.0
    _, trim.supply_w = trim.calc_psychrometrics(trim.supply_t, trim.supply_rh)
    trim.duct_ema_t = 63.0
    trim.target_duct_dp = 60.0
    trim.steam_voltage = 5.0
    trim.integrator_b = 0.0
    trim.duct_rh = 79.8
    trim.raw_duct_rh = 79.8
    trim.duct_dp, trim.duct_w = trim.calc_psychrometrics(trim.duct_ema_t, 79.8)
    for _ in range(200):
        trim.execute_loop_b()
    assert trim.integrator_b < 0.0
    assert trim.steam_voltage <= 4.5

    # 3. Doubt boundary: when RH cools to 75.8% (< 77.2% unwind threshold, still inside +1.5F normal deadband),
    # negative integrator_b unwinds smoothly back to 0.0 (never trapped!) and stops at 0.0 (zero positive windup).
    trim.duct_rh = 75.8
    trim.raw_duct_rh = 75.8
    trim.duct_dp, trim.duct_w = trim.calc_psychrometrics(trim.duct_ema_t, 75.8)
    for _ in range(360):
        trim.execute_loop_b()
    assert trim.integrator_b == pytest.approx(0.0, abs=1e-6)


def test_hourly_full_canister_drain_refill_freezes_up_to_360s_and_protects_boiler_curve(tmp_path):
    """Reproduces Dec 24 19:08 (341s) & 19:59 (305s) deep drain/refills without mid-fill ramp or curve poisoning."""
    app = make_controller(tmp_path)
    app.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    app.boiler_curve_counts = [1000, 1000, 1000, 1000]
    app.boil_achieved = True
    app.ever_fired = True
    app.supply_flow = 355.5
    app.supply_t = 61.16
    app.supply_rh = 39.0
    app.supply_dp, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    app.room_t, app.room_rh = 69.7, 44.8
    _, app.room_w = app.calc_psychrometrics(app.room_t, app.room_rh)
    app.outdoor_t, app.outdoor_rh = 37.8, 39.0
    _, app.outdoor_w = app.calc_psychrometrics(app.outdoor_t, app.outdoor_rh)
    app.duct_ema_t = 63.72
    app.duct_t = 63.72
    app.target_duct_dp = 60.0
    app.steam_voltage = 7.0
    app.integrator_b = 15.0

    # Warm up steady bin-2 (6-8V) curve settle for >5 minutes at 75.0% RH (~4.65 lb/h), staying in bin 2 (7.0->7.5V)
    for _ in range(70):
        app.raw_duct_rh = 75.0
        app.duct_rh = 75.0
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 75.0)
        app.execute_loop_b()
        app.run_diagnostics()
    curve_before = app.boiler_curve[2]
    counts_before = app.boiler_curve_counts[2]
    assert curve_before >= 4.65
    assert app.steam_voltage == pytest.approx(7.5)
    app.upward_rate_ticks = 0

    # Full 300-second (60-tick) drain + cold fill + slow re-boil:
    # 45 ticks (225s) collapsed at 37.5% RH (~0.15 lb/h), then 15 ticks (75s) re-boiling 41% -> 76.5%
    drain_trace = [37.5] * 45 + [
        41.0, 44.0, 47.0, 50.0, 53.5, 57.0, 60.5, 64.0, 67.2, 70.0, 72.4, 74.2, 75.1, 76.2, 76.5
    ]
    voltages = []
    for raw_rh in drain_trace:
        app.raw_duct_rh = raw_rh
        app.duct_rh = 0.85 * app.duct_rh + 0.15 * raw_rh
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, app.duct_rh)
        app.execute_loop_b()
        app.run_diagnostics()
        voltages.append(app.steam_voltage)

    # Must hold 7.5 V flat across the entire 300s drain/refill AND the 76.5% rebound (no 9.0V climb, no 6.0V slam)!
    assert max(voltages) == pytest.approx(7.5), f"Mid-drain ramp-up occurred: max={max(voltages)}V"
    assert min(voltages) >= 7.0, f"Post-refill rebound slammed taper: min={min(voltages)}V"
    assert app.boiler_curve_counts[2] == counts_before, "Boiler curve poisoned during deep drain/refill!"
    assert app.boiler_curve[2] == pytest.approx(curve_before)

    # During first 30 ticks (150s < 180s post-refill settle) of low transient output, curve remains protected
    for _ in range(30):
        app.raw_duct_rh = 65.0
        app.duct_rh = 65.0
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 65.0)
        app.run_diagnostics()
    assert app.boiler_curve_counts[2] == counts_before

    # After 180s post-refill settle completes, steady-state learning resumes normally
    for _ in range(10):
        app.raw_duct_rh = 75.0
        app.duct_rh = 75.0
        app.duct_dp, app.duct_w = app.calc_psychrometrics(app.duct_ema_t, 75.0)
        app.run_diagnostics()
    assert app.boiler_curve_counts[2] > counts_before

    # Adversarial open-electrode bound: collapsed steam forever unfreezes at REFILL_DRAIN_MAX_TICKS (72 ticks = 360s)
    stuck = make_controller(tmp_path)
    stuck.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    stuck.boiler_curve_counts = [1000, 1000, 1000, 1000]
    stuck.boil_achieved = True
    stuck.ever_fired = True
    stuck.supply_flow = 355.5
    stuck.supply_t = 61.16
    stuck.supply_rh = 39.0
    _, stuck.supply_w = stuck.calc_psychrometrics(stuck.supply_t, stuck.supply_rh)
    stuck.duct_ema_t = 63.72
    stuck.steam_voltage = 7.0
    stuck.raw_duct_rh = 75.0
    stuck.duct_rh = 75.0
    stuck.duct_dp, _ = stuck.calc_psychrometrics(stuck.duct_ema_t, 75.0)
    stuck.execute_loop_b()
    stuck.raw_duct_rh = 37.5
    stuck.duct_rh = 37.5
    stuck.duct_dp, _ = stuck.calc_psychrometrics(stuck.duct_ema_t, 37.5)
    for _ in range(73):
        stuck.execute_loop_b()
    assert stuck.refill_freeze_ticks == 0
    stuck.execute_loop_b()
    assert stuck.refill_freeze_ticks == 0  # Never re-latches after 360s cap!


def test_review_regressions_f2_f3_f4_f5_f6_f7_f9(tmp_path):
    """Covers 3-axis review findings F2-F7 & F9: cap_78 transition, single-decrement _control_tick,
    9.5V/0V rail anti-windup, recovery!=NORMAL stale RH reset, >78% peak rebound, fallback/reboiled drain, cached RH."""
    f2 = make_controller(tmp_path / "f2")
    f2.boiler_curve = [2.20, 3.00, 4.15, 5.12]
    f2.boiler_curve_counts = [1000, 1000, 1000, 1000]
    f2.boil_achieved = True
    f2.ever_fired = True
    f2.supply_flow = 355.0
    f2.supply_t, f2.supply_rh = 61.0, 44.0
    _, f2.supply_w = f2.calc_psychrometrics(f2.supply_t, f2.supply_rh)
    f2.duct_ema_t = 63.0
    f2.target_duct_dp = 60.0
    f2.steam_voltage = 5.0
    f2.duct_rh = 81.5
    f2.raw_duct_rh = 81.5
    f2.duct_dp, f2.duct_w = f2.calc_psychrometrics(63.0, 81.5)
    for _ in range(220):
        f2.execute_loop_b()
    assert f2.integrator_b < -150.0
    assert f2.steam_voltage == pytest.approx(3.5)
    f2.target_duct_dp = 53.5
    f2.duct_rh = 68.0
    f2.raw_duct_rh = 68.0
    f2.duct_dp = 52.3
    for _ in range(240):
        f2.execute_loop_b()
        assert f2.steam_voltage >= 3.5, "Negative ceiling trim prematurely shut boiler OFF to 0.0 V!"
    assert f2.integrator_b == pytest.approx(0.0, abs=1e-5)
    assert f2.steam_voltage >= 5.5

    f3 = make_controller(tmp_path / "f3")
    f3._curve_refill_recover_sec = 180.0
    f3.dt = 5.0
    for _ in range(35):
        f3._invalidate_current_diagnostics()
        f3.run_diagnostics()
    assert f3._curve_refill_recover_sec == pytest.approx(5.0), "Double-decrement halved 180s shield!"
    f3._invalidate_current_diagnostics()
    f3.run_diagnostics()
    assert f3._curve_refill_recover_sec == pytest.approx(0.0)

    f4_hi = make_controller(tmp_path / "f4_hi")
    f4_hi.fsm_state = "ACTIVE_TURBO"
    f4_hi.boil_achieved = True
    f4_hi.ever_fired = True
    f4_hi.steam_voltage = 9.5
    f4_hi.target_duct_dp = 60.0
    f4_hi.duct_rh = 60.0
    f4_hi.raw_duct_rh = 60.0
    f4_hi.duct_dp, _ = f4_hi.calc_psychrometrics(f4_hi.duct_ema_t, 60.0)
    f4_hi.integrator_b = 50.0
    for _ in range(50):
        f4_hi.execute_loop_b()
    assert f4_hi.integrator_b == pytest.approx(50.0), "Upper 9.5V rail wound up integrator_b!"

    f4_lo = make_controller(tmp_path / "f4_lo")
    f4_lo.boil_achieved = False
    f4_lo.ever_fired = True
    f4_lo.steam_voltage = 0.0
    f4_lo.zero_volt_ticks = 100
    f4_lo.target_duct_dp = 38.0
    f4_lo.duct_dp = 40.0
    f4_lo.integrator_b = 0.0
    for _ in range(20):
        f4_lo.execute_loop_b()
    assert f4_lo.integrator_b == pytest.approx(0.0), "Lower 0.0V rail wound integrator_b negative!"

    f5 = make_controller(tmp_path / "f5")
    f5.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    f5.boiler_curve_counts = [1000, 1000, 1000, 1000]
    f5.boil_achieved = True
    f5.ever_fired = True
    f5.steam_voltage = 5.0
    f5.raw_duct_rh = 58.0
    f5.duct_rh = 58.0
    f5.duct_dp, _ = f5.calc_psychrometrics(f5.duct_ema_t, 58.0)
    f5.execute_loop_b()
    assert f5.last_raw_duct_rh == pytest.approx(58.0)
    f5.recovery.state = "LIMITED_FIRE"
    f5.raw_duct_rh = 76.8
    f5.duct_rh = 76.8
    f5.duct_dp, _ = f5.calc_psychrometrics(f5.duct_ema_t, 76.8)
    f5.execute_loop_b()
    f5.recovery.state = "NORMAL"
    f5.execute_loop_b()
    assert f5.steam_voltage == pytest.approx(5.0), f"Stale pre-recovery RH slammed voltage to {f5.steam_voltage}V!"

    f6 = make_controller(tmp_path / "f6")
    f6.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    f6.boiler_curve_counts = [1000, 1000, 1000, 1000]
    f6.boil_achieved = True
    f6.ever_fired = True
    f6.steam_voltage = 6.5
    f6.raw_duct_rh = 78.8
    f6.duct_rh = 77.5
    f6.duct_dp, _ = f6.calc_psychrometrics(f6.duct_ema_t, 77.5)
    f6.execute_loop_b()
    assert f6.steam_voltage == pytest.approx(6.5)
    for rh in (60.0, 73.2, 76.4):
        f6.raw_duct_rh = rh
        f6.duct_rh = 74.0
        f6.duct_dp, _ = f6.calc_psychrometrics(f6.duct_ema_t, 74.0)
        f6.execute_loop_b()
    assert f6.steam_voltage == pytest.approx(6.5), f"Mid-freeze rebound slammed voltage to {f6.steam_voltage}V!"

    f7a = make_controller(tmp_path / "f7a")
    f7a.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    f7a.boiler_curve_counts = [1000, 1000, 1000, 1000]
    f7a.boil_achieved = True
    f7a.ever_fired = True
    f7a.supply_flow = 355.5
    f7a.supply_t, f7a.supply_rh = 61.16, 39.0
    _, f7a.supply_w = f7a.calc_psychrometrics(f7a.supply_t, f7a.supply_rh)
    f7a.duct_ema_t = 63.72
    f7a.steam_voltage = 7.5
    f7a.raw_duct_rh = 76.0
    f7a.duct_rh = 76.0
    f7a.duct_dp, _ = f7a.calc_psychrometrics(63.72, 76.0)
    f7a.execute_loop_b()
    f7a.raw_duct_rh = 37.5
    f7a.duct_rh = 70.0
    f7a.execute_loop_b()
    assert f7a.refill_freeze_ticks > 0
    f7a.duct_ema_t = 65.22
    f7a.raw_duct_rh = 73.2
    f7a.duct_rh = 73.2
    f7a.duct_dp, _ = f7a.calc_psychrometrics(65.22, 73.2)
    for _ in range(f7a.REFILL_FREEZE_TICKS):
        f7a.execute_loop_b()
    assert f7a.refill_freeze_ticks == 0, "Sticky refill_deep latched to 360s despite full 4.55 lb/h steam recovery!"

    f9 = make_controller(tmp_path / "f9")
    f9.boil_achieved = True
    f9.ever_fired = True
    f9.steam_voltage = 7.5
    f9.duct_rh_cached = True
    for _ in range(10):
        f9.raw_duct_rh = 75.0
        f9.duct_rh = 75.0
        f9.duct_dp, _ = f9.calc_psychrometrics(f9.duct_ema_t, 75.0)
        f9.execute_loop_b()
    assert f9.raw_rh_unchanged_sec == pytest.approx(0.0), "Debounced cached RH accumulated fake unchanged dwell!"

    # f10: Phase 1/2 cold-start stasis or 0V idle must NEVER accumulate raw_rh_unchanged_sec
    # or dilute the 15s slope projection on the shatter tick
    f10 = make_controller(tmp_path / "f10")
    f10.boil_achieved = False
    f10.stasis_active = True
    f10.stasis_voltage = 9.5
    f10.stasis_timer = 12
    f10.steam_voltage = 9.5
    f10.target_duct_dp = 60.0
    for _ in range(11):
        f10.raw_duct_rh = 75.8
        f10.duct_rh = 75.8
        f10.duct_dp, _ = f10.calc_psychrometrics(f10.duct_ema_t, 75.8)
        f10.execute_loop_b()
        assert f10.raw_rh_unchanged_sec == pytest.approx(0.0)
    f10.raw_duct_rh = 77.2
    f10.duct_rh = 76.1
    f10.duct_dp, _ = f10.calc_psychrometrics(f10.duct_ema_t, 76.1)
    f10.execute_loop_b()
    assert not f10.stasis_active and f10.boil_achieved
    assert f10.steam_voltage == pytest.approx(4.1), (
        f"Pre-boil stasis dwell diluted post-shatter slope projection ({f10.steam_voltage}V != 4.1V)!"
    )

    # f11: Report-on-change flat hold on refill_freeze timeout exit must still grant 90s rebound grace
    # when RH has genuinely rebounded >=2% above trough, while flat permanent drops get 0 grace
    f11 = make_controller(tmp_path / "f11")
    f11.boiler_curve = [2.88, 3.59, 4.70, 5.12]
    f11.boiler_curve_counts = [1000, 1000, 1000, 1000]
    f11.boil_achieved = True
    f11.ever_fired = True
    f11.supply_flow = 355.5
    f11.supply_t, f11.supply_rh = 61.16, 39.0
    _, f11.supply_w = f11.calc_psychrometrics(f11.supply_t, f11.supply_rh)
    f11.duct_ema_t = 65.22
    f11.steam_voltage = 6.5
    f11.target_duct_dp = 60.0
    f11.raw_duct_rh = 76.5
    f11.duct_rh = 76.5
    f11.duct_dp, _ = f11.calc_psychrometrics(f11.duct_ema_t, 76.5)
    f11.execute_loop_b()
    f11.raw_duct_rh = 49.9
    f11.duct_rh = 71.0
    f11.duct_dp, _ = f11.calc_psychrometrics(f11.duct_ema_t, 71.0)
    f11.execute_loop_b()
    assert f11.refill_freeze_ticks == f11.REFILL_FREEZE_TICKS
    # Rebound midway to 73.2% (< 76.5 - 2.0 = 74.5%) and hold flat (Shelly report-on-change) until timeout
    f11.raw_duct_rh = 73.2
    f11.duct_rh = 73.2
    f11.duct_dp, _ = f11.calc_psychrometrics(f11.duct_ema_t, 73.2)
    for _ in range(f11.REFILL_FREEZE_TICKS):
        f11.execute_loop_b()
    assert f11.refill_freeze_ticks == 0
    assert f11.refill_rebound_grace_ticks == f11.REFILL_REBOUND_GRACE_TICKS, (
        "Shelly report-on-change hold on freeze timeout dropped 90s post-refill rebound grace!"
    )
    # Flat permanent dry drop (76.5% -> 55.0% held flat) must still get 0 grace
    f11_flat = make_controller(tmp_path / "f11_flat")
    f11_flat.boil_achieved = True
    f11_flat.ever_fired = True
    f11_flat.steam_voltage = 6.5
    f11_flat.target_duct_dp = 60.0
    f11_flat.raw_duct_rh = 76.5
    f11_flat.duct_rh = 76.5
    f11_flat.duct_dp, _ = f11_flat.calc_psychrometrics(f11_flat.duct_ema_t, 76.5)
    f11_flat.execute_loop_b()
    f11_flat.raw_duct_rh = 55.0
    f11_flat.duct_rh = 55.0
    f11_flat.duct_dp, _ = f11_flat.calc_psychrometrics(f11_flat.duct_ema_t, 55.0)
    f11_flat.execute_loop_b()
    for _ in range(f11_flat.REFILL_FREEZE_TICKS):
        f11_flat.execute_loop_b()
    assert f11_flat.refill_freeze_ticks == 0
    assert f11_flat.refill_rebound_grace_ticks == 0


def test_python_and_native_cpp_anti_cycling_parity(tmp_path):
    """Compile and execute native C++ HapsicController against Python across all v2.12.0 rules."""
    binary = tmp_path / "anti-cycling-native"
    subprocess.run(
        [
            "c++",
            "-std=c++17",
            "-I",
            str(ROOT),
            "-I",
            str(ROOT / "tests/native/include"),
            str(ROOT / "tests/anti_cycling_native.cpp"),
            str(ROOT / "components/hapsic/hapsic.cpp"),
            "-o",
            str(binary),
        ],
        check=True,
    )
    out = subprocess.check_output([str(binary)], text=True).strip().splitlines()
    assert out[-1] == "PARITY_OK"
