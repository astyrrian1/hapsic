import csv
from pathlib import Path

from hapsic_controller import DuctRecovery

TRACE = Path(__file__).parent / "tests/duct_slowdown.csv"


def test_incident_restarts_are_inhibited():
    guard = DuctRecovery()
    with TRACE.open() as stream:
        rows = list(csv.DictReader(stream))
    restarts = 0
    previous = "on"
    for row in rows:
        t = float(row["seconds"]) + 1000
        flow = float(row["flow"] or "nan")
        report = min(float(row["rh_report"]), float(row["flow_report"])) + 1000
        guard.step(t, float(row["raw_rh"]), flow, report, True, True, 9.5, False)
        if row["shelly"] == "on" and previous == "off":
            restarts += 1
            assert guard.cap == 0
        previous = row["shelly"]
    assert restarts == 6


def test_legacy_modulation_reproduces_the_recorded_restarts():
    """Exercise the modulation loop against the incident independently of the new guard."""
    import hapsic_controller as module

    controller = module.HapsicController()
    controller.P_ATM, controller.RHO = 88.6, 0.065
    controller.BOILER_CURVE_MIN_SAMPLES = 50
    controller.BOILER_CURVE_BINS = 4
    controller.BOILER_CURVE_V_MIN, controller.BOILER_CURVE_V_STEP = 2, 2
    controller.boiler_curve = [1.844, 4.243, 4.280, 3.845]
    controller.boiler_curve_counts = [9618, 77782, 80319, 100277]
    controller.supply_w = controller.calc_psychrometrics(61.34, 52)[1]
    controller.dt, controller.target_duct_dp = 5, 60
    controller.integrator_b = controller.stasis_timer = controller.zero_volt_ticks = 0
    controller.upward_rate_ticks = controller.downward_rate_ticks = 0
    controller.stasis_active = controller.boil_achieved = False
    controller.recovery = DuctRecovery()
    history = {}
    with TRACE.open() as stream:
        for row in csv.DictReader(stream):
            t, raw = int(row["seconds"]), float(row["raw_rh"])
            history[t] = float(row["duct_dp"])
            if t == -180:
                controller.duct_rh = raw
            controller.duct_rh = 0.2 * raw + 0.8 * controller.duct_rh
            if t < -25:
                controller.steam_voltage = float(row["command"])
                continue
            controller.supply_flow = float(row["flow"])
            controller.duct_dp = history[t]
            controller.duct_derivative = history[t] - history[t - 60]
            controller.zero_volt_ticks = controller.zero_volt_ticks + 1 if controller.steam_voltage == 0 else 0
            previous = controller.steam_voltage
            controller.execute_loop_b()
            if raw >= 88:
                controller.steam_voltage = 0
                controller.stasis_active = False
            if t >= 0:
                assert bool(controller.steam_voltage) == (row["shelly"] == "on")
                if not previous and controller.steam_voltage:
                    assert abs(controller.steam_voltage - float(row["command"])) < 0.011


def test_closed_loop_minimum_fire():
    """30 minutes at 305 m³/h. Delays and time constants were fitted to the recorded hot cylinder."""
    import math

    for equilibrium in (76, 84, 92):
        for delay_offset in (-2, 0, 2):
            guard = DuctRecovery()
            raw, filtered = 88.5, 85.0
            output, delivered = 6.21, 6.21
            pending = {}
            starts = []
            for t in range(1801):
                delivered = pending.pop(t, delivered)
                if t:
                    goal = (92 if delivered > 3.5 else equilibrium) if delivered else 53.75
                    tau = 14.5 if delivered else 9.25
                    raw = goal + (raw - goal) * math.exp(-1 / tau)
                if t % 5:
                    continue
                filtered = 0.2 * raw + 0.8 * filtered
                guard.step(t, raw, 305, t, True, True, 9.5 - (filtered - 82) * 1.6, output >= 3.5)
                if guard.cap != output:
                    if guard.cap:
                        starts.append(t)
                    pending[t + (10 if guard.cap else 12) + delay_offset] = guard.cap
                    output = guard.cap
            assert len(starts) == 1 and starts[0] >= 300
            assert guard.state == ("AIRFLOW_HOLD" if equilibrium == 92 else "MINIMUM_FIRE")


def test_exact_boundaries_and_airflow_rearm():
    guard = DuctRecovery()

    def feed(t, rh=79, flow=300, enabled=True, demand=True, ceiling=9.5, firing=False, report=None):
        guard.step(t, rh, flow, t if report is None else report, enabled, demand, ceiling, firing)
        return guard.cap

    assert feed(0, 87.99) == 9.5
    assert feed(5, 88) == 0
    for t in range(10, 306, 5):
        assert feed(t, rh=80 if t == 255 else 79) == 0
    for t in range(310, 325, 5):
        cap = feed(t)
    assert cap == 3.5
    assert feed(325, demand=False) == 0
    assert feed(330, enabled=False) == 0
    assert feed(335) == 3.5
    assert feed(340, ceiling=3.49, firing=True) == 0
    assert guard.state == "AIRFLOW_HOLD"
    for t in range(345, 705, 5):
        # Airflow spike and a repeated old source report cannot qualify recovery.
        assert feed(t, flow=345 if t >= 600 else 300, report=min(t, 615)) == 0
    for t in range(705, 765, 5):
        assert feed(t, flow=345) == 0
    assert feed(765, flow=345) == 3.5
    for t in range(770, 835, 5):
        assert feed(t, flow=345, firing=True) == 3.5
    assert guard.state == "NORMAL"
    assert feed(835, flow=345) == 9.5


def test_native_and_twin_match_every_frame(tmp_path):
    import subprocess

    root = TRACE.parents[1]
    binary = tmp_path / "duct-recovery"
    subprocess.run(
        ["c++", "-std=c++17", "-I", str(root), str(root / "tests/duct_recovery_native.cpp"), "-o", str(binary)],
        check=True,
    )
    inputs = []
    with TRACE.open() as stream:
        for row in csv.DictReader(stream):
            t = 1000 + int(row["seconds"])
            report = 1000 + min(float(row["flow_report"]), float(row["rh_report"]))
            inputs.append((t, float(row["raw_rh"]), float(row["flow"] or 0), report, 1, 1, 9.5, 0))
    for t in range(1315, 2600, 5):
        inputs.append(
            (
                t,
                88 if t == 1660 else 75,
                305 if t < 2000 else 370,
                t if t != 2055 else float("nan"),
                int(t != 1750),
                int(t != 1650),
                9.5,
                1,
            )
        )
    data = "".join(" ".join(map(str, row)) + "\n" for row in inputs)
    rows = subprocess.check_output([str(binary)], text=True, input=data).splitlines()
    guard = DuctRecovery()
    seen = set()
    for values, output in zip(inputs, rows, strict=True):
        guard.step(*values)
        state, reason, cap, remaining, reference = output.split()
        assert (state, reason) == (guard.state, guard.reason)
        assert (float(cap), float(remaining), float(reference)) == (guard.cap, guard.remaining, guard.reference)
        seen.add(state)
    assert seen == {"NORMAL", "DRYING", "MINIMUM_FIRE", "AIRFLOW_HOLD"}


def test_scheduler_commands_shelly_and_restores_failed_trial(monkeypatch, tmp_path):
    import hapsic_controller as module

    from test_output_safety import ARGS, BASE_STATES

    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    path = tmp_path / "recovery.json"

    def make():
        app = module.HapsicController()
        app.args = dict(ARGS, recovery_path=str(path))
        app.states = dict(BASE_STATES)

        def read(entity, attribute=None):
            value = app.states.get(entity)
            if attribute == "all":
                return {"state": value, "last_updated": clock[0], "attributes": {"sampled_at": clock[0]}}
            return value

        app.get_state = read
        calls = []
        app.turn_on = lambda entity, **kwargs: calls.append(kwargs["brightness"])
        app.turn_off = lambda entity: calls.append(0)
        app.initialize()
        app.fsm_state = "ACTIVE_CRUISE"
        return app, calls

    app, calls = make()

    def tick(rh):
        clock[0] += 5
        app.states[app.SAMPLED_DUCT_RH_ENTITY] = str(rh)
        app.states[app.HAPSIC_DUCT_RH_ENTITY] = app.states[app.SHELLY_DUCT_RH_ENTITY] = str(rh)
        app.states[app.SHELLY_LIGHT_ENTITY] = "on" if app.steam_voltage else "off"
        app.master_tick({})

    app.target_duct_dp = 60
    app.steam_voltage = 9.5
    tick(88)
    assert calls[-1] == 0 and app.recovery.state == "DRYING"
    app, calls = make()
    app.target_duct_dp = 60
    for _ in range(59):
        tick(70)
        assert app.steam_voltage == 0
    tick(70)
    assert app.recovery.state == "MINIMUM_FIRE"
    assert calls[-1] == int(3.5 / 10 * 255)
    interrupted, _ = make()
    assert interrupted.recovery.state == "AIRFLOW_HOLD"
    assert interrupted.recovery.reference == app.recovery.reference
    tick(88)
    assert calls[-1] == 0 and app.recovery.state == "AIRFLOW_HOLD"
    app, calls = make()
    for _ in range(80):
        tick(70)
        assert app.recovery.cap == 0 and app.steam_voltage == 0
    assert app.recovery.state == "AIRFLOW_HOLD"



def test_airflow_shadow_records_earlier_cutoff_and_expires():
    from collections import deque

    from hapsic_controller import airflow_shadow

    samples = deque(maxlen=13)
    earlier = []
    with TRACE.open() as stream:
        for row in csv.DictReader(stream):
            t = int(row["seconds"])
            applied = float(row["command"])
            candidate = airflow_shadow(samples, t, float(row["flow"] or "nan"), float(row["raw_rh"]), applied)
            if t < 0 and candidate == 0 and applied > 0:
                earlier.append(t)
    assert earlier == [-5]
    assert airflow_shadow(samples, 500, 305, 85, 3.5) == 3.5


def test_stale_tick_and_exact_reset_threshold_break_qualification():
    guard = DuctRecovery("DRYING", now=0)
    for t in range(0, 301, 5):
        guard.step(t, 79, 305, t, True, False, 9.5, False)
    guard.step(340, 79, 305, 340, True, True, 9.5, False)
    assert guard.cap == 0
    for t in range(345, 406, 5):
        guard.step(t, 80 if t == 395 else 79, 305, t, True, True, 9.5, False)
        assert guard.cap == 0




def test_checkpoint_error_on_release_requires_a_new_guarded_trial(tmp_path, monkeypatch):
    import hapsic_controller as module

    from test_output_safety import ARGS, BASE_STATES

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    app = module.HapsicController()
    app.args = dict(ARGS, recovery_path=str(tmp_path / "hold.json"))
    app.states = dict(BASE_STATES)
    app.initialize()
    app.recovery = DuctRecovery("MINIMUM_FIRE", 305, now=0)
    app.recovery_saved = ("MINIMUM_FIRE", 305)
    app.recovery_firing = app.recovery_demand = True
    app.raw_duct_rh = app.duct_rh = 75
    app.supply_flow = 386
    app._recovery_observation = lambda entity, now: (75 if entity == app.SHELLY_DUCT_RH_ENTITY else 386, now)

    def unavailable(_):
        raise OSError("simulated storage failure")

    app.recovery_store.save = unavailable
    for _ in range(13):
        app._apply_recovery(True)
        clock[0] += 5
    assert app.recovery.state == "AIRFLOW_HOLD"
    assert app.recovery.reason == "CHECKPOINT_FAILED"
    assert app.steam_voltage == 0


def test_cached_report_identity_cannot_advance_with_clock_jitter(monkeypatch, tmp_path):
    import hapsic_controller as module

    from test_output_safety import ARGS, BASE_STATES

    app = module.HapsicController()
    app.args = dict(ARGS, recovery_path=str(tmp_path / "guard.json"))
    app.states = dict(BASE_STATES)
    app.initialize()
    app.get_state = lambda *args, **kwargs: {"state": "75", "last_updated": 1700000000}
    utc = [1700000000.5]
    monkeypatch.setattr(module.time, "time", lambda: utc[0])
    assert app._recovery_observation("rh", 1000) == (75, 999.5)
    utc[0] += 4.999
    assert app._recovery_observation("rh", 1005) == (75, 999.5)



def test_sampled_rh_uses_physical_acquisition_time(monkeypatch):
    import hapsic_controller as module

    app = module.HapsicController()
    entity = "sensor.hapsic_sampled_duct_rh"
    meta = {"state": "72.5", "last_updated": 1000.0, "attributes": {"sampled_at": 925.0}}
    app.get_state = lambda *args, **kwargs: meta
    app.recovery_reports = {}
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    import math
    assert math.isnan(app._recovery_observation(entity, 10)[0])
    meta["attributes"]["sampled_at"] = 999.0
    assert app._recovery_observation(entity, 10) == (72.5, 9.0)
    meta["state"] = "unavailable"
    assert math.isnan(app._recovery_observation(entity, 10)[0])
