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
    app.duct_rh = 84.0  # ceiling_volts = 9.5 - 2*1.6 = 6.3 V (clips 9.5 V strike to 6.3 V)
    app.raw_duct_rh = 84.0
    app.execute_loop_b()
    assert app.steam_voltage >= 3.5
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
    # Learned bin 0 = 2.64 -> baseline = max(4.0, 1.4*2.64=3.696) = 4.0 lb/h (NOT hardcoded 5.25!).
    assert app.baseline_startup_pulse() == pytest.approx(4.0)
    assert app.startup_pulse_lb_h == pytest.approx(4.0)

    # Real Dec 22 house condition (321 m3/h, 61.7F, 53% RH) where 5.25 lb/h falsely predicted 107% RH
    # but actual duct peaked at 84.8%: baseline 4.0 lb/h MUST admit the restart!
    app.supply_flow = 321.0
    app.supply_t = 61.7
    app.supply_rh = 53.0
    _, app.supply_w = app.calc_psychrometrics(app.supply_t, app.supply_rh)
    assert app._startup_plume_saturates() is False

    # Simulate 3 early-brake aborts -> pulse adapts upward: 4.0 -> 4.5 -> 5.0 -> 5.25 lb/h.
    for expected in (4.5, 5.0, 5.25):
        app.anti_cycle_braked = True
        app._update_anti_cycle_state(was_firing=True)
        assert app.startup_pulse_lb_h == pytest.approx(expected)

    # At adapted 5.25 lb/h on wet 61.7F/53% RH inlet, restart is now screened out!
    assert app._startup_plume_saturates() is True
    app.ever_fired = True
    app.boil_achieved = True
    app.steam_voltage = 0.0
    app.zero_volt_ticks = 60
    app.duct_rh = 65.0
    app.raw_duct_rh = 65.0
    app.execute_loop_b()
    assert app.steam_voltage == 0.0

    # After 60 consecutive firing ticks (300s clean run), pulse relaxes -0.25 lb/h toward baseline.
    app.steam_voltage = 3.5
    app.anti_cycle_run_ticks = 59
    app._update_anti_cycle_state(was_firing=True)
    assert app.startup_pulse_lb_h == pytest.approx(5.0)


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
