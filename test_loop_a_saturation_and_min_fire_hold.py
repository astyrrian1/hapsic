"""Regression tests for Bug A (Loop A physical-saturation anti-windup) and Bug B (Loop B min-fire hold).

Covers both Python Digital Twin and C++ ESPHome native parity, plus a closed-loop
reproduction of the 2026-12-26 18:05-18:40 production shutoff cycle.
"""

import json
import math
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from test_eco_target import _calc_w_gr, _dp_from_w_gr, _make_controller, _rh_from_t_w

ROOT = Path(__file__).resolve().parent


def _f_to_c(f: float) -> float:
    return (f - 32.0) / 1.8


def _c_to_f(c: float) -> float:
    return c * 1.8 + 32.0


def test_loop_a_unfreezes_when_not_physically_saturated_and_freezes_at_duct_cap(tmp_path):
    """Bug A: Loop A must not freeze integrator_a on is_target_infeasible while loafing at 4V / 52.8F."""
    c = _make_controller(tmp_path, eco_enabled=True)
    c.fsm_state = "ACTIVE_CRUISE"
    c.dt = 5.0
    c.room_dp = 47.8
    c.target_room_dp = 52.0
    c.effective_target_dp = 48.9
    c.max_achievable_dp = 48.71
    c.is_target_infeasible = True
    c.eco_target_active = True
    c.supply_dp = 37.4
    c.duct_ema_t = 65.1  # 78% RH cap_dp_78 ~= 58.2F
    c.steam_voltage = 4.0
    c.integrator_a = 17.0  # puts output_dp around 52.8F

    # 1. Loafing well below 78% duct cap and below 9.5V: integrator_a MUST advance.
    c.execute_loop_a()
    assert c.integrator_a > 17.0, "Loop A froze integrator_a while boiler was loafing at 4.0 V!"
    assert c.target_duct_dp > 52.8

    # 2. Once ideal_output reaches cap_dp_78 (~58.2F), integrator_a MUST freeze cleanly.
    cap_78 = c.calc_psychrometrics(c.duct_ema_t, 78.0)[0]
    c.integrator_a = (cap_78 - c.effective_target_dp - 2.0 * (c.effective_target_dp - c.room_dp)) / 0.1 + 1.0
    before = c.integrator_a
    c.execute_loop_a()
    assert c.integrator_a == pytest.approx(before, abs=1e-6), "Loop A must freeze once hitting 78% duct cap"

    # 3. Also freezes when boiler is saturated at 9.5V.
    c.integrator_a = 17.0
    c.steam_voltage = 9.5
    c.execute_loop_a()
    assert c.integrator_a == pytest.approx(17.0, abs=1e-6), "Loop A must freeze when boiler is saturated at 9.5V"

    # 4. Unwinds immediately when room overshoots target (error < 0), even at 9.5V.
    c.room_dp = 49.5
    c.execute_loop_a()
    assert c.integrator_a < 17.0, "Loop A must unwind immediately on error < 0"

    # 5. Uninitialized duct_ema_t (None / NaN) falls back cleanly to MAX_DUCT_DP without crashing.
    c.room_dp = 47.8
    c.steam_voltage = 4.0
    c.duct_ema_t = None
    c.integrator_a = 17.0
    c.execute_loop_a()
    assert c.integrator_a > 17.0

    # 6. Cold duct (40F -> cap_dp_78 ~= 33.7F < supply_dp) freezes positive error cleanly.
    c.duct_ema_t = 40.0
    c.supply_dp = 36.0
    c.integrator_a = 10.0
    c.execute_loop_a()
    assert c.integrator_a == pytest.approx(10.0, abs=1e-6)


def test_loop_b_holds_min_fire_when_room_dry_and_duct_safe_but_shuts_off_on_safety_or_satisfied(tmp_path):
    """Bug B: Loop B holds 3.5V when room still needs moisture & duct < 76% RH, else drops to 0V."""
    def run_scenario(
        room_dp: float,
        eff_target: float,
        duct_rh: float,
        raw_rh: float,
        prev_v: float = 3.5,
        target_duct_dp: float = 52.8,
        boil_achieved: bool = True,
        stasis_active: bool = False,
        fsm_state: str = "ACTIVE_CRUISE",
        zero_volt_ticks: int = 0,
        last_raw_rh: float | None = None,
        ticks: int = 30,
    ):
        tag = f"sc_{room_dp}_{duct_rh}_{raw_rh}_{prev_v}_{boil_achieved}_{stasis_active}_{fsm_state}"
        c = _make_controller(tmp_path / tag.replace(".", "_"), eco_enabled=True)
        c.fsm_state = fsm_state
        c.boil_achieved = boil_achieved
        c.ever_fired = True
        c.stasis_active = stasis_active
        c.zero_volt_ticks = zero_volt_ticks
        c.dt = 5.0
        c.room_dp = room_dp
        c.target_room_dp = eff_target
        c.effective_target_dp = eff_target
        c.target_duct_dp = target_duct_dp
        c.supply_t = 64.2
        c.supply_rh = 37.0
        c.supply_dp, c.supply_w = c.calc_psychrometrics(c.supply_t, c.supply_rh)
        c.duct_ema_t = 65.1
        c.duct_rh = duct_rh
        c.raw_duct_rh = raw_rh
        c.last_raw_duct_rh = raw_rh if last_raw_rh is None else last_raw_rh
        if math.isfinite(duct_rh):
            c.duct_dp, c.duct_w = c.calc_psychrometrics(c.duct_ema_t, c.duct_rh)
        else:
            c.duct_dp, c.duct_w = math.nan, math.nan
        c.supply_flow = 290.0
        c.steam_voltage = prev_v
        c.boiler_curve = [2.88, 3.58, 4.43, 4.94]
        c.boiler_curve_counts = [1000, 1000, 1000, 1000]
        for _ in range(ticks):
            c.tick_counter += 1
            c.execute_loop_b()
        return c

    # 1. Room still dry (47.8 vs 48.9) and duct safely < 76% RH (70.7% -> ~55.3F DP > 52.8F target):
    #    MUST hold 3.5 V continuous fire instead of slamming to 0.0 V.
    c_hold = run_scenario(room_dp=47.8, eff_target=48.9, duct_rh=70.7, raw_rh=70.7)
    assert c_hold.steam_voltage == pytest.approx(3.5, abs=1e-6)

    # 2. Exact thresholds: eff_rh=75.9 holds, eff_rh=76.0 releases; room=target-0.15 holds, target-0.05 releases.
    assert run_scenario(room_dp=47.8, eff_target=48.9, duct_rh=75.9, raw_rh=75.9).steam_voltage == pytest.approx(3.5)
    assert run_scenario(room_dp=47.8, eff_target=48.9, duct_rh=76.0, raw_rh=76.0).steam_voltage == pytest.approx(0.0)
    assert run_scenario(room_dp=48.75, eff_target=48.9, duct_rh=70.7, raw_rh=70.7).steam_voltage == pytest.approx(3.5)
    assert run_scenario(room_dp=48.85, eff_target=48.9, duct_rh=70.7, raw_rh=70.7).steam_voltage == pytest.approx(0.0)

    # 3. Step-down into min-fire hold from 4.0 V and continuous post-taper 3.7 V: must land on 3.5 V, NOT 0.0 V.
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=70.7, raw_rh=70.7, prev_v=4.0
    ).steam_voltage == pytest.approx(3.5)
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=70.7, raw_rh=70.7, prev_v=3.7
    ).steam_voltage == pytest.approx(3.5)

    # 4. BLOCKING-1 regression: prev_voltage=0.0 during ASCT lockout with negative quantized_target (-0.5V)
    #    MUST stay 0.0 V and NEVER ignite to 3.5 V!
    c_asct = run_scenario(
        room_dp=47.8,
        eff_target=48.9,
        duct_rh=70.7,
        raw_rh=70.7,
        prev_v=0.0,
        target_duct_dp=40.0,  # forces v_ff ~ 0 and negative error -> raw_ideal < -0.5 -> quantized_target = -0.5
        zero_volt_ticks=5,
        ticks=10,
    )
    assert c_asct.steam_voltage == pytest.approx(0.0, abs=1e-6), (
        f"ASCT lockout bypassed! prev_voltage=0.0 ignited to {c_asct.steam_voltage}V"
    )

    # 5. Room satisfied (48.9 vs 48.9): MUST allow step-down to 0.0 V (no overshoot).
    assert run_scenario(room_dp=48.9, eff_target=48.9, duct_rh=70.7, raw_rh=70.7).steam_voltage == pytest.approx(0.0)

    # 6. Duct RH >= 76% or raw spike >= 76%: MUST allow step-down to 0.0 V.
    assert run_scenario(room_dp=47.8, eff_target=48.9, duct_rh=77.5, raw_rh=77.5).steam_voltage == pytest.approx(0.0)
    assert run_scenario(room_dp=47.8, eff_target=48.9, duct_rh=74.0, raw_rh=76.5).steam_voltage == pytest.approx(0.0)

    # 7. Downstream safety limits still cut 3.5V -> 0.0V (82% safety ceiling & early brake).
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=86.5, raw_rh=86.5, ticks=1
    ).steam_voltage == pytest.approx(0.0)
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=81.0, raw_rh=81.0, last_raw_rh=77.0, ticks=1
    ).steam_voltage == pytest.approx(0.0)

    # 8. Invalid NaN room_dp or non-cruising / unboiled states fail closed (do NOT hold 3.5 V).
    assert run_scenario(
        room_dp=math.nan, eff_target=48.9, duct_rh=70.7, raw_rh=70.7
    ).steam_voltage == pytest.approx(0.0)
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=70.7, raw_rh=70.7, boil_achieved=False
    ).steam_voltage == pytest.approx(0.0)
    assert run_scenario(
        room_dp=47.8, eff_target=48.9, duct_rh=70.7, raw_rh=70.7, fsm_state="STANDBY"
    ).steam_voltage == pytest.approx(0.0)


def test_closed_loop_dec26_evening_eco_does_not_freeze_or_shut_off(tmp_path, monkeypatch):
    """Closed-loop regression reproducing 2026-12-26 18:05-18:40 production state.

    With room_dp=47.8F, goal=52.0F, eco_target_active=True, flow=290 m3/h,
    leak=152 m3/h, and learned 3.5V min-fire=2.88 lb/h, the controller must NOT
    freeze Loop A at 52.8F or trip repeated 5-minute 0.0V shutoffs.
    """
    clock = [1798330000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    out_t, out_rh = 42.0, 42.0  # ~20.5F outdoor DP
    sup_t, room_t = 64.2, 70.2
    flow_m3h, leak_m3h = 290.5, 152.3
    out_w = _calc_w_gr(out_t, out_rh)
    room_w = _calc_w_gr(room_t, 44.7)  # ~47.7F room DP
    eta_l_true = 0.50
    sup_rh_0 = _rh_from_t_w(sup_t, out_w + eta_l_true * (room_w - out_w))

    c = _make_controller(
        tmp_path,
        state_overrides={
            "input_number.humidifier_max_capacity": 5.56,
            "input_number.target_dew_point": 52.0,
            "sensor.hapsic_supply_flow": flow_m3h,
            "sensor.hapsic_extract_flow": flow_m3h,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature": out_t,
            "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity": out_rh,
            "sensor.hapsic_cleansed_supply_temp": sup_t,
            "sensor.hapsic_cleansed_supply_rh": sup_rh_0,
            "sensor.hapsic_cleansed_post_steam_temp": 65.1,
            "sensor.hapsic_cleansed_post_steam_rh": 68.0,
            "sensor.shelly0110dimg3_28372f3e866c_temperature_2": 65.1,
            "sensor.shelly0110dimg3_28372f3e866c_input_100_analog": 68.0,
            "sensor.hapsic_room_average_temp": room_t,
            "sensor.hapsic_room_average_rh": 44.7,
            "sensor.hapsic_cleansed_inside_temp": room_t,
            "sensor.hapsic_cleansed_inside_rh": 44.7,
        },
        arg_overrides={"natural_infiltration_cfm": leak_m3h * 0.5886},
        eco_enabled=True,
    )
    c.fsm_state = "ACTIVE_CRUISE"
    c.boil_achieved = True
    c.ever_fired = True
    c.eco_target_active = True
    c.effective_target_dp = 48.9
    c.is_target_infeasible = True
    c.steam_voltage = 4.5
    c.integrator_a = 15.0
    c.boiler_curve = [2.88, 3.58, 4.43, 4.94]
    c.boiler_curve_counts = [1004, 1283, 1631, 2033]

    vent_lb_h = flow_m3h * 0.5886 * 60.0 * c.RHO
    infil_lb_h = leak_m3h * 0.5886 * 60.0 * c.RHO
    air_mass_lb = 7300.0
    dt_h = 5.0 / 3600.0

    zero_volt_ticks = 0
    max_target_duct_dp = 0.0
    for tick in range(720):  # 60 minutes at 5s/tick
        sup_w = out_w + eta_l_true * (room_w - out_w)
        sup_rh = _rh_from_t_w(sup_t, sup_w)
        room_rh = _rh_from_t_w(room_t, room_w)
        if c.steam_voltage < 3.5:
            steam_lb_h = 0.0
            zero_volt_ticks += 1
        else:
            # Match production learned curve: 2.88 lb/h at 3.5V -> 4.94 lb/h at 9.0V
            steam_lb_h = c._expected_steam_at_voltage(c.steam_voltage)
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
        max_target_duct_dp = max(max_target_duct_dp, c.target_duct_dp)

        loss_lb_h = (vent_lb_h * (room_w - sup_w) + infil_lb_h * (room_w - out_w)) / 7000.0
        room_w = max(out_w, room_w + ((steam_lb_h - loss_lb_h) * dt_h * 7000.0) / air_mass_lb)

    assert zero_volt_ticks == 0, f"Boiler tripped {zero_volt_ticks} zero-volt ticks during dry Eco cruise!"
    assert max_target_duct_dp >= 56.0, f"Loop A remained trapped low (max target_duct_dp={max_target_duct_dp:.2f}F)"
    assert _dp_from_w_gr(room_w) >= 47.65, f"Room DP sagged to {_dp_from_w_gr(room_w):.2f}F"


def test_loop_a_and_min_fire_hold_cpp_native_parity(tmp_path):
    """Python and C++ HapsicController must agree on Loop A physical anti-windup and Loop B min-fire hold."""
    compiler = shutil.which("g++") or shutil.which("clang++")
    assert compiler, "C++ compiler required for native parity test"
    binary = tmp_path / "loop_a_min_fire_native"
    cmd = [
        compiler,
        "-std=c++17",
        "-O2",
        f"-I{ROOT}",
        f"-I{ROOT / 'tests' / 'native' / 'include'}",
        str(ROOT / "tests" / "loop_a_min_fire_native.cpp"),
        str(ROOT / "components" / "hapsic" / "hapsic.cpp"),
        "-o",
        str(binary),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Compile failed:\n{proc.stderr}"

    loop_a_cases = [
        # (room_f, target_f, eff_f, max_ach_f, sup_dp_f, ema_duct_t_f, steam_v, int_a, infeas, eco_active)
        (47.8, 52.0, 48.9, 48.71, 37.4, 65.1, 4.0, 17.0, 1, 1),   # Loafing at 4V -> MUST integrate
        (47.8, 52.0, 48.9, 48.71, 37.4, 65.1, 9.5, 17.0, 1, 1),   # Boiler at 9.5V -> MUST freeze
        (47.8, 52.0, 48.9, 48.71, 37.4, 65.1, 6.0, 80.0, 1, 1),   # At 78% duct cap -> MUST freeze
        (49.5, 52.0, 48.9, 48.71, 37.4, 65.1, 9.5, 17.0, 1, 1),   # Error < 0 at 9.5V -> MUST unwind
    ]
    loop_b_cases = [
        # (room_f, eff_f, target_duct_f, sup_t_f, sup_rh, duct_t_f, duct_rh, raw_rh, flow_m3h, prev_v, ticks, exp_limit)
        (47.8, 48.9, 52.8, 64.2, 37.0, 65.1, 70.7, 70.7, 290.0, 3.5, 30, "MIN_FIRE_HOLD"),  # Dry & < 76% -> HOLD 3.5V
        (47.8, 48.9, 52.8, 64.2, 37.0, 65.1, 70.7, 70.7, 290.0, 3.7, 30, "MIN_FIRE_HOLD"),  # Post-taper 3.7V -> 3.5V
        (47.8, 48.9, 52.8, 64.2, 37.0, 65.1, 70.7, 70.7, 290.0, 4.0, 30, "MIN_FIRE_HOLD"),  # 4.0V -> 3.5V hold
        (47.8, 48.9, 40.0, 64.2, 37.0, 65.1, 70.7, 70.7, 290.0, 0.0, 10, None),             # ASCT 0V stays 0V!
        (48.9, 48.9, 52.8, 64.2, 37.0, 65.1, 70.7, 70.7, 290.0, 3.5, 30, None),             # Satisfied -> 0.0V
        (47.8, 48.9, 52.8, 64.2, 37.0, 65.1, 77.5, 77.5, 290.0, 3.5, 30, None),             # Wet duct -> 0.0V
        (47.8, 48.9, 52.8, 64.2, 37.0, 65.1, 74.0, 76.5, 290.0, 3.5, 30, None),             # Raw spike -> 0.0V
    ]

    lines = []
    for (r, t, ef, ma, sd, dt, sv, ia, inf, eco) in loop_a_cases:
        lines.append(
            f"LOOP_A {_f_to_c(r):.6f} {_f_to_c(t):.6f} {_f_to_c(ef):.6f} {_f_to_c(ma):.6f} "
            f"{_f_to_c(sd):.6f} {_f_to_c(dt):.6f} {sv:.4f} {ia / 1.8:.6f} {inf} {eco}"
        )
    for (r, ef, td, st, srh, dt, drh, rrh, fl, pv, tk, _exp) in loop_b_cases:
        lines.append(
            f"LOOP_B {_f_to_c(r):.6f} {_f_to_c(ef):.6f} {_f_to_c(td):.6f} {_f_to_c(st):.6f} "
            f"{srh:.3f} {_f_to_c(dt):.6f} {drh:.3f} {rrh:.3f} {fl:.3f} {pv:.4f} {tk}"
        )

    run = subprocess.run([str(binary)], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True)
    cpp_rows = [json.loads(ln) for ln in run.stdout.strip().splitlines()]
    assert len(cpp_rows) == len(loop_a_cases) + len(loop_b_cases)

    for idx, (r, t, ef, ma, sd, dt, sv, ia, inf, eco) in enumerate(loop_a_cases):
        py = _make_controller(tmp_path / f"py_a_{idx}", eco_enabled=True)
        py.fsm_state = "ACTIVE_CRUISE"
        py.dt = 5.0
        py.room_dp = r
        py.target_room_dp = t
        py.effective_target_dp = ef
        py.max_achievable_dp = ma
        py.supply_dp = sd
        py.duct_ema_t = dt
        py.steam_voltage = sv
        py.integrator_a = ia
        py.is_target_infeasible = bool(inf)
        py.eco_target_active = bool(eco)
        py.execute_loop_a()

        cpp_row = cpp_rows[idx]
        assert py.target_duct_dp == pytest.approx(_c_to_f(cpp_row["target_duct_dp_c"]), abs=0.05), f"Loop A case {idx}"
        assert py.integrator_a == pytest.approx(cpp_row["integrator_a"] * 1.8, abs=0.05), f"Loop A int case {idx}"

    for j, (r, ef, td, st, srh, dt, drh, rrh, fl, pv, tk, exp_limit) in enumerate(loop_b_cases):
        py = _make_controller(tmp_path / f"py_b_{j}", eco_enabled=True)
        py.fsm_state = "ACTIVE_CRUISE"
        py.boil_achieved = True
        py.ever_fired = True
        py.stasis_active = False
        py.dt = 5.0
        py.room_dp = r
        py.target_room_dp = ef
        py.effective_target_dp = ef
        py.target_duct_dp = td
        py.supply_t = st
        py.supply_rh = srh
        py.supply_dp, py.supply_w = py.calc_psychrometrics(st, srh)
        py.duct_ema_t = dt
        py.duct_rh = drh
        py.raw_duct_rh = rrh
        py.last_raw_duct_rh = rrh
        py.duct_dp, py.duct_w = py.calc_psychrometrics(dt, drh)
        py.supply_flow = fl
        py.steam_voltage = pv
        py.boiler_curve = [2.88, 3.58, 4.43, 4.94]
        py.boiler_curve_counts = [1000, 1000, 1000, 1000]
        for _ in range(tk):
            py.tick_counter += 1
            py.execute_loop_b()

        cpp_row = cpp_rows[len(loop_a_cases) + j]
        assert py.steam_voltage == pytest.approx(cpp_row["steam_voltage"], abs=1e-4), (
            f"Loop B case {j}: py={py.steam_voltage} cpp={cpp_row['steam_voltage']}"
        )
        assert py.integrator_b == pytest.approx(cpp_row["integrator_b"], abs=0.05), f"Loop B int case {j}"
        if exp_limit is not None:
            assert cpp_row["active_limit"] == exp_limit, f"Loop B case {j} limit mismatch: {cpp_row}"
