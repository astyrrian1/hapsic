"""Contracts for the advisory forecast. No hardware or real clock required."""

import json
import math
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import hapsic_controller as hp
import pytest

from safety_test_support import ControllerRig


def scenario(**changes):
    inputs = dict(room_c=6.1, target_c=6.8, inlet_c=0.3, outside_c=-7.2, flow_m3_h=385,
                  delivery_kg_h=1.82, lower_kg_h=None, upper_kg_h=None,
                  volume_m3=1060.5, uptake=12, leakage_m3_h=138, duct_temp_c=15, exchange_h=3)
    return {**inputs, **changes}


def solve(**changes):
    return hp.MoistureForecast.solve(**scenario(**changes))


def test_fixed_point_loss_and_analytic_transient():
    result = solve()
    assert result["status"] == "eta"
    assert result["limit_c"] == pytest.approx(7.3, abs=0.12)
    assert result["loss_kg_h"] == pytest.approx(1.51, abs=0.02)
    assert result["eta_h"] > 0
    assert solve(uptake=6, exchange_h=0)["eta_h"] == pytest.approx(solve(exchange_h=0)["eta_h"] / 2)
    assert solve(uptake=6)["eta_h"] < result["eta_h"]
    assert solve(uptake=6)["limit_c"] == result["limit_c"]
    assert solve(volume_m3=530.25, exchange_h=1.5)["eta_h"] == pytest.approx(result["eta_h"] / 2)
    assert solve(flow_m3_h=557)["limit_c"] < result["limit_c"]
    assert solve(flow_m3_h=557)["duct_headroom_kg_h"] > result["duct_headroom_kg_h"]
    assert solve(inlet_c=9, outside_c=8)["loss_kg_h"] < 0
    assert solve(target_c=6.1)["eta_h"] == 0
    assert solve(uptake=100)["status"] == "beyond_horizon"


def test_materials_exchange_gradually_and_conserve_mass():
    # Independent one-second Euler integration of the two moisture stores.
    x = scenario(target_c=6.28, delivery_kg_h=2.2)
    result = hp.MoistureForecast.solve(**x)
    ratio = hp.MoistureForecast._ratio
    w = material = ratio(x["room_c"])
    target = ratio(x["target_c"])
    inlet, outdoor = ratio(x["inlet_c"]), ratio(x["outside_c"])
    for second in range(1, 3601):
        change = (w - material) / (3600 * x["exchange_h"])
        net = (x["delivery_kg_h"] / 1.041 - x["flow_m3_h"] * (w - inlet)
               - x["leakage_m3_h"] * (w - outdoor))
        w += net / (3600 * x["volume_m3"]) - (x["uptake"] - 1) * change
        material += change
        if w >= target:
            break
    assert w >= target
    assert result["eta_h"] * 3600 == pytest.approx(second, abs=1)
    assert result["air_only_h"] < result["eta_h"] < result["instant_storage_h"]
    assert solve(**{**x, "exchange_h": 0})["eta_h"] == pytest.approx(result["instant_storage_h"])
    assert solve(**{**x, "uptake": 1})["eta_h"] == pytest.approx(result["air_only_h"])
    assert solve(**{**x, "exchange_h": 24})["limit_c"] == result["limit_c"]
    assert solve(exchange_h=-1)["status"] == "unavailable"


def test_distinguish_a_provisional_steady_state_from_a_supported_upper_limit():
    assert solve(target_c=11)["status"] == "above_estimate"
    assert solve(target_c=11, lower_kg_h=1.6, upper_kg_h=2.1)["status"] == "unreachable"
    assert solve(target_c=7.2, lower_kg_h=1.6, upper_kg_h=2.1)["status"] == "uncertain"
    bounded = solve(target_c=6.3, lower_kg_h=1.7, upper_kg_h=2.1)
    assert bounded["earliest_h"] < bounded["eta_h"] < bounded["latest_h"]
    assert solve(delivery_kg_h=0)["eta_h"] is None
    assert solve(delivery_kg_h=-0.2)["eta_h"] is None
    assert solve(target_c=solve()["limit_c"])["eta_h"] is None
    for invalid in (dict(room_c=None), dict(outside_c=float("nan")), dict(flow_m3_h=0),
                    dict(upper_kg_h=1, lower_kg_h=2), dict(duct_temp_c=500), dict(uptake=False)):
        assert solve(**invalid)["status"] == "unavailable"


def control(t, state="ACTIVE_CRUISE", volts=9.5, flow=385, duct=10.4):
    return dict(published_at=t, fsm=dict(state=state), io=dict(steam_volts=volts, steam_mass=999),
                process=dict(user_target=44.24, max_achievable_dp=99),
                psychrometrics=dict(room_dp=42.98, pre_steam_dp=32.54, outdoor_dp=19.04,
                                    post_steam_dp=duct * 1.8 + 32, duct_temp_c=15,
                                    supply_flow_m3_h=flow, duct_temp_fallback_active=False, inputs_current=True))


def observe(forecast, t, packet=None, **kwargs):
    return forecast.observe(control(t) if packet is None else packet, t, **kwargs)


def test_signed_observation_weights_elapsed_time_and_rejects_stale_evidence():
    f = hp.MoistureForecast()
    for t in range(0, 301, 5):
        result = observe(f, t)
    assert result["source"] == "duct_estimate"
    assert result["delivery_kg_h"] == pytest.approx(1.82, abs=.03)
    assert result["status"] == "eta"
    assert result["seconds"] == 300
    for t in range(305, 606, 5):
        held = observe(f, t, control(t, "DUCT_HOLD", 0))
    assert held["status"] == "paused" and held["eta_h"] is None
    resumed = observe(f, 610)
    assert resumed["delivery_kg_h"] == pytest.approx(result["delivery_kg_h"] / 2)
    assert resumed["current_delivery_kg_h"] == pytest.approx(result["delivery_kg_h"], abs=0.05)
    assert resumed["paused_seconds"] == pytest.approx(300.0, abs=10.0)
    assert observe(f, 615, control(615, flow=550))["status"] == "collecting"
    assert observe(f, 635, control(615))["status"] == "unavailable"
    assert observe(f, 640, control(640, "FAULT", 0))["status"] == "unavailable"
    assert observe(f, 645, control(645, "DUCT_LIMITED", 3.5))["status"] == "paused"
    assert observe(f, 655, control(655, duct=-1))["status"] == "collecting"
    assert observe(f, 690)["seconds"] == 0
    bad = control(695)
    bad["psychrometrics"]["duct_temp_fallback_active"] = True
    assert observe(f, 695, bad)["status"] == "unavailable"


def test_controller_cache_does_not_extend_forecast_evidence(monkeypatch):
    rig = ControllerRig(monkeypatch)
    f = hp.MoistureForecast()
    rig.controller.fsm_state = "ACTIVE_CRUISE"
    rig.controller.steam_voltage = 5

    def read():
        assert rig.controller.read_and_validate_sensors()
        rig.controller.publish_telemetry()
        packet = json.loads(rig.commands[-1]["payload"])
        return f.observe(packet, rig.clock.time())

    assert read()["status"] == "collecting"
    rig.clock.advance(5)
    rig.report("sensor.hapsic_cleansed_supply_rh", "unavailable")
    assert read()["status"] == "unavailable"
    rig.clock.advance(5)
    rig.report("sensor.hapsic_cleansed_supply_rh", 30)
    assert read()["seconds"] == 0


def test_reference_needs_full_window_at_maximum_matching_flow():
    f = hp.MoistureForecast()
    measured = dict(corrected_kg_h=1.8, lower_kg_h=1.7, upper_kg_h=1.9,
                    flow=385, status="valid", reason="OK", eligible=True)
    for t in range(0, 1801, 5):
        packet = control(t)
        packet["process"]["user_target"] = 52
        result = observe(f, t, packet, measurement=measured, reference_upper=2.2, generation="v1")
        if t < 1800:
            assert result["status"] != "unreachable"
    assert result["status"] == "unreachable" and result["source"] == "baseline_corrected"
    assert result["upper_kg_h"] == 2.2
    assert observe(f, 1805, measurement=measured, generation="v2")["seconds"] == 0
    assert observe(f, 1810, measurement={**measured, "flow": 550})["source"] == "duct_estimate"
    assert observe(f, 1815, measurement={**measured, "reason": "MEASUREMENT_MISMATCH"})["status"] == "unavailable"


def test_forecast_survives_uncommissioned_clock_and_expires_without_control(monkeypatch, tmp_path):
    now = [1000]
    monkeypatch.setattr(hp.time, "time", lambda: now[0])
    monkeypatch.setattr(hp.time, "monotonic", lambda: now[0])
    app = hp.HapsicDiagnostics()
    app.args = {"data_path": str(tmp_path / "test.json")}
    app.listen_event = MagicMock()
    app.get_state = MagicMock(return_value=None)
    packets = {}
    app.call_service = lambda name, **kw: packets.update({kw["topic"]: json.loads(kw["payload"])}) \
        if name == "mqtt/publish" else None
    app.initialize()
    try:
        for t in range(1000, 1310, 5):
            now[0] = t
            app.diagnostic_message(None, dict(topic=app.control_topic, payload=json.dumps(control(t))), {})
            app.diagnostic_tick({})
        q = packets[app.topic]["qualification"]
        assert q["reason"] == "CLOCK_UNSYNCHRONIZED"
        assert q["forecast"]["status"] == "eta"
        assert q["forecast"]["source"] == "duct_estimate"
        assert packets[app.topic + "/inputs"]["forecast_input"]["delivery_kg_h"] < 2
        with monkeypatch.context() as patch:
            patch.setattr(app.forecast, "observe", MagicMock(side_effect=RuntimeError))
            app.diagnostic_tick({})
            assert packets[app.topic]["qualification"]["forecast"]["status"] == "unavailable"
            assert packets[app.topic + "/inputs"]["forecast_input"] is None
            assert packets[app.topic + "/inputs"]["samples"]["command"]["value"] == 9.5
        now[0] += 20
        app.diagnostic_tick({})
        assert packets[app.topic]["qualification"]["forecast"]["status"] == "unavailable"
    finally:
        app.terminate()


def test_native_solver_matches_analytical_results(tmp_path):
    root = Path(__file__).parent
    binary = tmp_path / "forecast"
    subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(root),
                    str(root / "tests/forecast_native.cpp"), "-o", str(binary)], check=True)
    examples = [scenario(), scenario(target_c=11), scenario(lower_kg_h=1.7, upper_kg_h=2.1),
                scenario(target_c=11, lower_kg_h=1.6, upper_kg_h=2.1), scenario(target_c=6.1),
                scenario(delivery_kg_h=0), scenario(flow_m3_h=0), scenario(uptake=100),
                scenario(inlet_c=10, outside_c=8), scenario(duct_temp_c=5.0),
                scenario(target_c=6.28, delivery_kg_h=2.2), scenario(exchange_h=0),
                scenario(uptake=1), scenario(exchange_h=-1), scenario(target_c=6.10001)]
    raw = "".join(" ".join(str(v if v is not None else math.nan) for v in e.values()) + "\n" for e in examples)
    rows = subprocess.check_output([str(binary)], input=raw, text=True).splitlines()
    for example, row in zip(examples, rows, strict=True):
        native = json.loads(row)
        for k, v in hp.MoistureForecast.solve(**example).items():
            if isinstance(v, float):
                assert native[k] == pytest.approx(v, rel=1e-6, abs=1e-6)
            else:
                assert native[k] == v


def test_dynamic_leakage_from_control_telemetry_and_breakdown():
    f = hp.MoistureForecast()
    pkt = control(0)
    pkt["physics"] = {"leakage_m3_h": 82.5, "leakage_source": "adaptive"}
    collecting = f.observe(pkt, 0)
    assert collecting["status"] == "collecting"
    assert collecting["leakage_m3_h"] == pytest.approx(82.5)
    assert collecting["leakage_source"] == "adaptive"
    assert collecting["erv_loss_kg_h"] + collecting["leak_loss_kg_h"] == pytest.approx(collecting["loss_kg_h"])

    for t in range(5, 306, 5):
        p = control(t)
        p["physics"] = {"leakage_m3_h": 82.5, "leakage_source": "adaptive"}
        res = f.observe(p, t)
    assert res["status"] == "eta"
    assert res["leakage_m3_h"] == pytest.approx(82.5)
    assert res["leakage_source"] == "adaptive"
    assert res["erv_loss_kg_h"] + res["leak_loss_kg_h"] == pytest.approx(res["loss_kg_h"])

    pinned = hp.MoistureForecast({"leakage_m3_h": 65.0})
    for t in range(0, 306, 5):
        p = control(t)
        p["physics"] = {"leakage_m3_h": 110.0, "leakage_source": "adaptive"}
        p_res = pinned.observe(p, t)
    assert p_res["leakage_m3_h"] == pytest.approx(65.0)
    assert p_res["leakage_source"] == "configured"


def test_adaptive_envelope_leakage_converges_and_persists(monkeypatch, tmp_path):
    leak_path = tmp_path / "envelope-leakage.json"
    rig = ControllerRig(monkeypatch, args={"leakage_path": str(leak_path)})
    c = rig.controller
    assert c.adaptive_leakage_enabled is True
    assert c.leakage_m3_h == pytest.approx(30.0 / 0.5886, abs=0.1)

    # Steady-state synthetic house with true envelope leakage = 90 m³/h
    c.fsm_state = "ACTIVE_CRUISE"
    c.dt = 60.0  # 120 ticks = 2.0h window (valid <= 120s)
    c.supply_flow = 300.0
    c.bypass_state = 0.0
    c.steam_voltage = 5.0
    c.boil_achieved = True
    c.stasis_active = False
    c.room_w = 56.0     # 0.008 kg/kg
    c.supply_w = 35.0   # 0.005 kg/kg
    c.outdoor_w = 21.0  # 0.003 kg/kg -> gradient = 0.005 kg/kg (>> 0.0012 gate)
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI
    vent_kg_h = rho * 300.0 * (56.0 - 35.0) / 7000.0
    true_leak_kg_h = rho * 90.0 * (56.0 - 21.0) / 7000.0
    c._last_measured_steam = (vent_kg_h + true_leak_kg_h) / 0.45359237
    c.calc_effective_steam = c._last_measured_steam

    for _ in range(120 * 36):  # 72 hours -> 36 windows
        c._update_adaptive_leakage()

    assert c.adaptive_leakage_windows == 36
    assert 68.0 < c.leakage_m3_h < 92.0
    assert leak_path.exists()

    # Cold-start preheat (stasis_active=True, duct_w == supply_w) must integrate 0 phantom steam
    c.stasis_active = True
    c.boil_achieved = False
    c.steam_voltage = 10.0
    c._last_measured_steam = 0.0
    c.calc_effective_steam = 4.61  # curve/nameplate fallback must NOT enter leakage integral
    c.duct_w = c.supply_w
    assert c._adaptive_leakage_steam_lb_h() == pytest.approx(0.0)

    # STANDBY / zero-steam windows must NOT perturb learned leakage (protects against occupant/desorption bias)
    c.stasis_active = False
    c.boil_achieved = False
    saved_leak = c.leakage_m3_h
    saved_windows = c.adaptive_leakage_windows
    c.steam_voltage = 0.0
    c._last_measured_steam = 0.0
    for _ in range(120):
        c._update_adaptive_leakage()
    assert c.leakage_m3_h == pytest.approx(saved_leak)
    assert c.adaptive_leakage_windows == saved_windows

    # Low-gradient summer window (even if steaming) must NOT perturb learned leakage
    c.boil_achieved = True
    c.steam_voltage = 5.0
    c._last_measured_steam = 2.5
    c.outdoor_w = 54.0  # gradient = 2 gr/lb << 8.4 gr/lb gate
    for _ in range(120):
        c._update_adaptive_leakage()
    assert c.leakage_m3_h == pytest.approx(saved_leak)
    assert c.adaptive_leakage_windows == saved_windows

    # Fresh restart restores learned adaptive leakage
    rig2 = ControllerRig(monkeypatch, args={"leakage_path": str(leak_path)})
    assert rig2.controller.leakage_m3_h == pytest.approx(saved_leak, abs=0.01)
    assert rig2.controller.adaptive_leakage_windows == saved_windows
    rig2.controller.publish_telemetry()
    payload = json.loads(rig2.commands[-1]["payload"])
    assert payload["physics"]["leakage_source"] == "adaptive"
    assert payload["physics"]["leakage_windows"] == saved_windows
    assert payload["physics"]["leakage_m3_h"] == pytest.approx(saved_leak, abs=0.1)


def test_python_and_native_cpp_adaptive_leakage_parity(monkeypatch, tmp_path):
    """Drive identical 82-hour multi-regime trajectories through Python and real C++ firmware."""
    root = Path(__file__).parent
    binary = tmp_path / "adaptive_leakage_native"
    subprocess.run(
        [
            "c++", "-std=c++17", "-Wall", "-Wextra",
            "-I", str(root / "tests/native/include"),
            "-I", str(root),
            str(root / "tests/adaptive_leakage_native.cpp"),
            str(root / "components/hapsic/hapsic.cpp"),
            "-o", str(binary),
        ],
        check=True,
    )

    rig = ControllerRig(monkeypatch, args={"leakage_path": str(tmp_path / "py-leak.json")})
    c = rig.controller
    c.fsm_state = "ACTIVE_CRUISE"
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI

    def steam_for(flow, room_g, sup_g, out_g, true_leak_m3h):
        vent = rho * flow * (room_g - sup_g) / 1000.0
        leak = rho * true_leak_m3h * (room_g - out_g) / 1000.0
        return (vent + leak) / 0.45359237

    # Trajectory: (count, dt, fault, flow, bypass, volts, boil, stasis, room_g, sup_g, out_g, duct_g, last_meas)
    phases = [
        # 24h mild high-leakage (95 m3/h)
        (120 * 12, 60.0, 0, 300.0, 0.0, 5.0, 1, 0, 8.0, 5.0, 3.0, 8.0, steam_for(300.0, 8.0, 5.0, 3.0, 95.0)),
        # 2h cold-start preheat (stasis=1, duct_g == sup_g -> zero phantom steam)
        (120, 60.0, 0, 355.0, 0.0, 10.0, 0, 1, 8.0, 5.0, 3.0, 5.0, 0.0),
        # 24h tight cold day (25 m3/h)
        (120 * 12, 60.0, 0, 290.0, 0.0, 3.5, 1, 0, 7.5, 4.5, 1.5, 7.5, steam_for(290.0, 7.5, 4.5, 1.5, 25.0)),
        # 1h partial window + FAULT reset + 2h clean window
        (60, 60.0, 0, 300.0, 0.0, 5.0, 1, 0, 8.0, 5.0, 3.0, 8.0, steam_for(300.0, 8.0, 5.0, 3.0, 120.0)),
        (1, 60.0, 1, 300.0, 0.0, 0.0, 0, 0, 8.0, 5.0, 3.0, 5.0, 0.0),
        (120, 60.0, 0, 300.0, 0.0, 5.0, 1, 0, 8.0, 5.0, 3.0, 8.0, steam_for(300.0, 8.0, 5.0, 3.0, 45.0)),
        # 4h summer low-gradient gate (room - out = 0.5 g/kg < 1.2 g/kg -> ignored)
        (120 * 2, 60.0, 0, 300.0, 0.0, 0.0, 0, 0, 8.0, 7.8, 7.5, 7.8, 0.0),
        # 144h extreme clamp check (true = 300 m3/h -> rises past old 140 cap, clamped at 200 m3/h)
        (120 * 72, 60.0, 0, 300.0, 0.0, 9.0, 1, 0, 8.0, 5.0, 3.0, 8.0, steam_for(300.0, 8.0, 5.0, 3.0, 300.0)),
    ]

    stdin_lines = []
    py_outputs = []
    for count, dt, fault, flow, bypass, volts, boil, stasis, rg, sg, og, dg, meas in phases:
        for _ in range(count):
            stdin_lines.append(
                f"{dt} {fault} {flow} {bypass} {volts} {boil} {stasis} {rg} {sg} {og} {dg} {meas}\n"
            )
            c.dt = dt
            c.supply_flow = flow
            c.bypass_state = bypass
            c.steam_voltage = volts
            c.boil_achieved = bool(boil)
            c.stasis_active = bool(stasis)
            c.room_w = rg * 7.0
            c.supply_w = sg * 7.0
            c.outdoor_w = og * 7.0
            c.duct_w = dg * 7.0
            c._last_measured_steam = meas
            if fault:
                c.fsm_state = "FAULT"
                c._invalidate_current_diagnostics()
            else:
                c.fsm_state = "ACTIVE_CRUISE"
                c._update_adaptive_leakage()
            py_outputs.append((c.natural_infiltration_cfm / 0.5886, c.natural_infiltration_cfm,
                               c.adaptive_leakage_windows))

    raw = subprocess.check_output([str(binary)], input="".join(stdin_lines), text=True).splitlines()
    assert len(raw) == len(py_outputs)
    for idx, (py_row, cpp_line) in enumerate(zip(py_outputs, raw, strict=True)):
        cpp = json.loads(cpp_line)
        assert py_row[2] == cpp["windows"], f"Window count mismatch at step {idx}: {py_row} vs {cpp}"
        assert py_row[0] == pytest.approx(cpp["leakage_m3_h"], abs=0.05), f"Step {idx}: {py_row} vs {cpp}"
        assert py_row[1] == pytest.approx(cpp["cfm"], abs=0.05), f"Step {idx}: {py_row} vs {cpp}"
    assert 140.0 < py_outputs[-1][0] <= 200.0


def test_e2e_adaptive_leakage_through_diagnostics_to_dashboard(monkeypatch, tmp_path):
    """End-to-end: HapsicController -> MQTT telemetry -> HapsicDiagnostics -> Mission Control cards."""
    import yaml
    from jinja2 import Environment

    rig = ControllerRig(monkeypatch, args={"leakage_path": str(tmp_path / "e2e-leak.json")})
    c = rig.controller
    # Train adaptive leakage to a distinct non-default value (~72 m³/h)
    c.fsm_state = "ACTIVE_CRUISE"
    c.dt = 60.0
    c.supply_flow = 300.0
    c.bypass_state = 0.0
    c.steam_voltage = 5.0
    c.boil_achieved = True
    c.stasis_active = False
    c.room_w = 56.0
    c.supply_w = 35.0
    c.outdoor_w = 21.0
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI
    c._last_measured_steam = (rho * 300.0 * 21.0 / 7000.0 + rho * 85.0 * 35.0 / 7000.0) / 0.45359237
    for _ in range(120 * 18):
        c._update_adaptive_leakage()
    learned_leak = round(c.natural_infiltration_cfm / 0.5886, 1)
    assert learned_leak > 60.0 and c.adaptive_leakage_windows == 18

    # Wire real telemetry from controller into real HapsicDiagnostics
    now = [2000.0]
    monkeypatch.setattr(hp.time, "time", lambda: now[0])
    monkeypatch.setattr(hp.time, "monotonic", lambda: now[0])
    diag = hp.HapsicDiagnostics()
    diag.args = {"data_path": str(tmp_path / "diag.json")}
    diag.listen_event = MagicMock()
    diag.get_state = MagicMock(return_value=None)
    published = {}
    diag.call_service = lambda name, **kw: published.update({kw["topic"]: json.loads(kw["payload"])}) \
        if name == "mqtt/publish" else None
    diag.initialize()
    try:
        c.room_dp = 45.0
        c.target_room_dp = 48.0
        c.supply_dp = 34.0
        c.outdoor_dp = 20.0
        c.duct_dp = 54.0
        c.duct_t = 66.0
        c.supply_flow = 355.0
        c.forecast_inputs_current = True
        c.duct_temp_fallback_active = False
        for t in range(2000, 2315, 5):
            now[0] = float(t)
            rig.clock.elapsed = float(t) - 1_700_000_000
            c.publish_telemetry()
            raw_ctrl = rig.commands[-1]["payload"]
            pkt = json.loads(raw_ctrl)
            pkt["published_at"] = now[0]
            diag.diagnostic_message(None, dict(topic=diag.control_topic, payload=json.dumps(pkt)), {})
            diag.diagnostic_tick({})
        forecast = published[diag.topic]["qualification"]["forecast"]
        assert forecast["status"] == "eta"
        assert forecast["leakage_m3_h"] == pytest.approx(learned_leak, abs=0.1)
        assert forecast["leakage_source"] == "adaptive"
        assert forecast["leakage_windows"] == 18
        assert forecast["current_delivery_kg_h"] > 0
        assert forecast["paused_seconds"] == 0.0
        assert "fan_optimizer" in forecast
        assert "net_high_lb_h" in forecast["fan_optimizer"]
        assert forecast["fan_optimizer"]["owned_high"] is False
        assert forecast["erv_loss_kg_h"] + forecast["leak_loss_kg_h"] == pytest.approx(forecast["loss_kg_h"])

        # Render BOTH Mission Control cards against the live forecast output
        dashboard = yaml.safe_load((Path(__file__).parent / "dashboards/mission-control.yaml").read_text())
        stack = dashboard["views"][0]["cards"][0]["cards"]
        eta_card = next(card for card in stack if card.get("title") == "Time to target")
        mb_card = next(card for card in stack if card.get("title") == "Mass Balance Tracker")
        env = Environment()
        eta_html = env.from_string(eta_card["content"]).render(
            states=lambda _: "QUALIFIED", state_attr=lambda *_: forecast
        )
        mb_html = env.from_string(mb_card["content"]).render(
            states=lambda _: "QUALIFIED", state_attr=lambda *_: forecast
        )
        expected_leak_label = f"{round(learned_leak)} m³/h · adaptive"
        assert expected_leak_label in eta_html
        assert expected_leak_label in mb_html
        assert "Live delivery now" in eta_html and "Live delivery now" in mb_html
        net_str = f"{forecast['net_kg_h'] / 0.45359237:+.2f} lb/h"
        assert net_str in eta_html and net_str in mb_html
        assert "None" not in eta_html and "nan" not in eta_html
        assert "None" not in mb_html and "nan" not in mb_html
    finally:
        diag.terminate()


def test_adaptive_leakage_fast_cold_start_and_partial_window_restart(monkeypatch, tmp_path):
    """Cold start converges within 8h (4 windows), partial windows survive short restarts, stale/faulted ones clear."""
    leak_path = tmp_path / "envelope-leakage-restart.json"

    rig = ControllerRig(monkeypatch, args={"leakage_path": str(leak_path)})
    c = rig.controller
    c.fsm_state = "ACTIVE_CRUISE"
    c.dt = 60.0
    c.supply_flow = 355.0
    c.bypass_state = 0.0
    c.steam_voltage = 5.5
    c.boil_achieved = True
    c.stasis_active = False
    c.room_w = 56.5
    c.supply_w = 38.0
    c.outdoor_w = 14.0
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI
    true_leak = 115.0
    c._last_measured_steam = (
        rho * 355.0 * (56.5 - 38.0) / 7000.0 + rho * true_leak * (56.5 - 14.0) / 7000.0
    ) / 0.45359237

    # Run 90 minutes (90 ticks of 60s) -> partial window checkpointed on disk, window #1 not yet closed
    for _ in range(90):
        rig.clock.advance(60.0)
        c._update_adaptive_leakage()
    assert c.adaptive_leakage_windows == 0
    assert leak_path.exists()

    # Simulate a 60-second AppDaemon restart: fresh controller restores partial 90-min accumulator!
    rig2 = ControllerRig(monkeypatch, initialize=False, args={"leakage_path": str(leak_path)})
    rig2.clock.elapsed = rig.clock.elapsed + 60.0
    rig2.controller.initialize()
    c2 = rig2.controller
    assert c2._leak_window_sec == pytest.approx(5400.0)
    c2.fsm_state = "ACTIVE_CRUISE"
    c2.dt = 60.0
    c2.supply_flow = 355.0
    c2.bypass_state = 0.0
    c2.steam_voltage = 5.5
    c2.boil_achieved = True
    c2.stasis_active = False
    c2.room_w = 56.5
    c2.supply_w = 38.0
    c2.outdoor_w = 14.0
    c2._last_measured_steam = c._last_measured_steam

    # Remaining 30 minutes (30 ticks) completes window #1 seamlessly!
    for _ in range(30):
        rig2.clock.advance(60.0)
        c2._update_adaptive_leakage()
    assert c2.adaptive_leakage_windows == 1

    # 3 more windows (4 total = 8 hours) must converge fast (> 85 m³/h, not stuck near 56 m³/h!)
    for _ in range(120 * 3):
        rig2.clock.advance(60.0)
        c2._update_adaptive_leakage()
    assert c2.adaptive_leakage_windows == 4
    assert c2.leakage_m3_h > 85.0, f"Cold start too slow: {c2.leakage_m3_h:.1f} m3/h after 4 windows"

    # Stale partial window (> 15 min outage) must NOT be restored on restart
    for _ in range(40):  # 40 min into window #5 -> partial checkpoint saved
        rig2.clock.advance(60.0)
        c2._update_adaptive_leakage()
    rig3 = ControllerRig(monkeypatch, initialize=False, args={"leakage_path": str(leak_path)})
    rig3.clock.elapsed = rig2.clock.elapsed + 1800.0  # 30-minute outage (> 900s max gap)
    rig3.controller.initialize()
    assert rig3.controller._leak_window_sec == pytest.approx(0.0)
    assert rig3.controller.adaptive_leakage_windows == 4
    assert rig3.controller.leakage_m3_h == pytest.approx(c2.leakage_m3_h, abs=0.05)

    # FAULT must clear the persisted partial window on disk so an immediate restart cannot resurrect it
    c2.fsm_state = "FAULT"
    c2._invalidate_current_diagnostics()
    saved_after_fault = json.loads(leak_path.read_text())
    assert "partial" not in saved_after_fault
    rig4 = ControllerRig(monkeypatch, initialize=False, args={"leakage_path": str(leak_path)})
    rig4.clock.elapsed = rig2.clock.elapsed + 10.0
    rig4.controller.initialize()
    assert rig4.controller._leak_window_sec == pytest.approx(0.0)


def test_forecast_tracks_effective_target_when_eco_active_and_preserves_balance_when_reached():
    """When eco_target_active=True, MoistureForecast must compute ETA and required_kg_h
    against effective_target (not user_target) while still reporting goal_dp_f and
    goal_required_kg_h, and never blanking the moisture balance table when eco target is reached."""
    f = hp.MoistureForecast()
    # Case 1: Room DP (44.0F) < Eco Target (46.4F) < Human Goal (52.0F)
    for t in range(0, 305, 5):
        pkt = control(t, flow=362, duct=11.0)
        pkt["process"]["user_target"] = 52.0
        pkt["process"]["effective_target"] = 46.4
        pkt["process"]["eco_target_active"] = True
        pkt["psychrometrics"]["room_dp"] = 44.0
        pkt["psychrometrics"]["pre_steam_dp"] = 35.0
        pkt["psychrometrics"]["outdoor_dp"] = 9.0
        res = f.observe(pkt, t)

    assert res["target_mode"] == "eco"
    assert res["target_dp_f"] == pytest.approx(46.4, abs=0.05)
    assert res["goal_dp_f"] == pytest.approx(52.0, abs=0.05)
    assert res["required_kg_h"] < res["goal_required_kg_h"] - 0.4
    assert res["status"] == "eta"
    assert res["eta_h"] is not None and res["eta_h"] > 0

    # Case 2: Room DP (48.4F) >= Eco Target (46.4F) < Human Goal (52.0F) -> reached eco target,
    # yet delivery_kg_h, loss_kg_h, required_kg_h, goal_required_kg_h, net_kg_h, limit_c stay populated!
    pkt_reached = control(310, flow=362, duct=11.0)
    pkt_reached["process"]["user_target"] = 52.0
    pkt_reached["process"]["effective_target"] = 46.4
    pkt_reached["process"]["eco_target_active"] = True
    pkt_reached["psychrometrics"]["room_dp"] = 48.4
    pkt_reached["psychrometrics"]["pre_steam_dp"] = 35.0
    pkt_reached["psychrometrics"]["outdoor_dp"] = 9.0
    reached = f.observe(pkt_reached, 310)

    assert reached["status"] == "reached"
    assert reached["eta_h"] == 0.0
    assert reached["target_mode"] == "eco"
    assert reached["target_dp_f"] == pytest.approx(46.4, abs=0.05)
    assert reached["goal_dp_f"] == pytest.approx(52.0, abs=0.05)
    assert reached["delivery_kg_h"] > 0
    assert reached["loss_kg_h"] > 0
    assert reached["required_kg_h"] < reached["goal_required_kg_h"] - 0.4
    assert "net_kg_h" in reached
    assert "limit_c" in reached and math.isfinite(reached["limit_c"])


def test_forecast_fresher_60s_readiness_window_and_2m_rolling_physics(monkeypatch, tmp_path):
    """MoistureForecast qualifies ETA in 60s (1 min) instead of 300s while keeping 1800s reference window,
    and HapsicController._physics_rolling uses a fresher 2-minute (24-tick) rolling window."""
    f = hp.MoistureForecast()
    assert f.MINIMUM_SECONDS == 60
    for t in range(0, 56, 5):
        res_55 = observe(f, t)
    assert res_55["status"] == "collecting"
    assert res_55["seconds"] == 55
    res_60 = observe(f, 60)
    assert res_60["status"] == "eta"
    assert res_60["seconds"] == 60
    assert res_60["eta_h"] is not None and res_60["eta_h"] > 0

    # Custom minimum_seconds override is respected and invalid settings fall back safely to 60s
    f_custom = hp.MoistureForecast({"minimum_seconds": 120})
    for t in range(0, 116, 5):
        assert observe(f_custom, t)["status"] == "collecting"
    assert observe(f_custom, 120)["status"] == "eta"

    f_bad = hp.MoistureForecast({"minimum_seconds": -5})
    assert f_bad.minimum_seconds == pytest.approx(60.0)

    # Controller rolling smoothed physics window is 24 ticks (120s = 2 min, not 60 ticks = 5 min)
    rig = ControllerRig(monkeypatch, args={"leakage_path": str(tmp_path / "roll-leak.json")})
    assert rig.controller._physics_rolling.maxlen == 24




