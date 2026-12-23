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
    c.room_w = 56.0     # 0.008 kg/kg
    c.supply_w = 35.0   # 0.005 kg/kg
    c.outdoor_w = 21.0  # 0.003 kg/kg -> gradient = 0.005 kg/kg (>> 0.0012 gate)
    rho = c.ADAPTIVE_LEAKAGE_RHO_SI
    vent_kg_h = rho * 300.0 * (56.0 - 35.0) / 7000.0
    true_leak_kg_h = rho * 90.0 * (56.0 - 21.0) / 7000.0
    c.calc_effective_steam = (vent_kg_h + true_leak_kg_h) / 0.45359237

    for _ in range(120 * 24):  # 48 hours -> 24 windows
        c._update_adaptive_leakage()

    assert c.adaptive_leakage_windows == 24
    assert 68.0 < c.leakage_m3_h < 92.0
    assert leak_path.exists()

    # Low-gradient summer window must NOT perturb learned leakage
    saved_leak = c.leakage_m3_h
    saved_windows = c.adaptive_leakage_windows
    c.outdoor_w = 54.0  # gradient = 2 gr/lb << 8.4 gr/lb gate
    c.calc_effective_steam = 0.0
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

