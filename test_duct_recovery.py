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


def test_repaired_modulation_inhibits_the_recorded_short_cycle_restarts():
    """Verify Loop B's universal ASCT + predictive taper suppress the Dec 14 short-cycle restarts."""
    import hapsic_controller as module

    controller = module.HapsicController()
    controller.P_ATM, controller.RHO = 88.6, 0.065
    controller.BOILER_CURVE_MIN_SAMPLES = 50
    controller.BOILER_CURVE_BINS = 4
    controller.boiler_curve = [1.844, 4.243, 4.280, 3.845]
    controller.boiler_curve_counts = [9618, 77782, 80319, 100277]
    controller.supply_t, controller.supply_rh = 61.34, 52.0
    controller.supply_w = controller.calc_psychrometrics(61.34, 52)[1]
    controller.dt, controller.target_duct_dp = 5, 60
    controller.integrator_b = controller.stasis_timer = controller.zero_volt_ticks = 0
    controller.upward_rate_ticks = controller.downward_rate_ticks = 0
    controller.stasis_active = controller.boil_achieved = False
    controller.ever_fired = True
    controller.recovery = DuctRecovery()
    history = {}
    restart_times = []
    with TRACE.open() as stream:
        for row in csv.DictReader(stream):
            t, raw = int(row["seconds"]), float(row["raw_rh"])
            history[t] = float(row["duct_dp"])
            if t == -180:
                controller.duct_rh = raw
            controller.duct_rh = 0.2 * raw + 0.8 * controller.duct_rh
            controller.raw_duct_rh = raw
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
            if t >= 0 and not previous and controller.steam_voltage > 0:
                restart_times.append(t)
    # Early brake shuts off 10s before t=0 and ASCT holds for a full 300s (single restart at t=290),
    # eliminating all six short-cycle restarts from the Dec 14 incident.
    assert restart_times == [290], f"Unexpected restart sequence: {restart_times}"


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
                if guard.state == "NORMAL":
                    # At handoff the cap stops being a voltage command.
                    assert equilibrium == 76 and t >= starts[0] + 300 and guard.cap == 3.5
                    break
                if guard.cap != output:
                    if guard.cap:
                        starts.append(t)
                    pending[t + (10 if guard.cap else 12) + delay_offset] = guard.cap
                    output = guard.cap
            assert starts[0] >= 300
            assert len(starts) == (3 if equilibrium == 92 else 1)
            assert all(b - a >= 600 for a, b in zip(starts, starts[1:]))
            assert guard.state == {76: "NORMAL", 84: "MINIMUM_FIRE", 92: "AIRFLOW_HOLD"}[equilibrium]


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
    for t in range(2600, 5600, 5):
        rh = {2600: 88, 2910: 88, 3520: 80, 3525: 88}.get(t, 70)
        inputs.append((t, rh, 385, t, 1, 1, 9.5, 1))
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
    assert seen == {"NORMAL", "DRYING", "MINIMUM_FIRE", "AIRFLOW_HOLD", "LIMITED_FIRE", "RETRY_BACKOFF"}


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
        app.packets = []

        def service(name, **kwargs):
            import json
            if name.startswith("light/"):
                calls.append(kwargs.get("brightness", 0))
            if name == "mqtt/publish" and kwargs["topic"] == "hapsic/telemetry/state":
                app.packets.append(json.loads(kwargs["payload"]))
            assert not (name == "button/press" and "boost_60" in kwargs["entity_id"])

        app.call_service = service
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
    assert app.packets[-1]["fsm"]["state"] == "DUCT_HOLD"
    assert app.packets[-1]["fsm"]["mode"] == "ACTIVE_CRUISE"
    assert not app.packets[-1]["advisory"]["steaming_active"]
    assert app.packets[-1]["recovery"]["remaining_s"] == 200
    for _ in range(40):
        tick(70)
    assert app.packets[-1]["fsm"]["state"] == "DUCT_LIMITED"
    assert calls[-1] == int(3.5 / 10 * 255)
    for _ in range(61):
        tick(70)
    assert app.recovery.state == "NORMAL"
    assert app.steam_voltage == 3.5
    # The guarded handoff bypasses ignition stasis. Never label an energized,
    # unconfirmed boiler as cold, or infer physical boil from a timer alone.
    assert app.packets[-1]["health"]["boil_status"] == "UNCONFIRMED"
    assert not app.packets[-1]["health"]["chi_eligible"]
    assert not app.boil_achieved
    for _ in range(60):
        tick(70)
    assert app.steam_voltage > 0
    assert app.packets[-1]["health"]["boil_status"] == "UNCONFIRMED"
    assert not app.packets[-1]["health"]["chi_eligible"]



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


def test_medium_recovery_handles_lag_and_releases_without_turbo():
    # Dec 14. The 3.5 V retry reached 88.3% after 135 seconds at Medium.
    guard = DuctRecovery()
    for t in range(0, 435, 5):
        guard.step(t, 88.1 if t == 0 else 70, 385.15, t, True, True, 9.5, guard.cap == 3.5)
    assert guard.state == "MINIMUM_FIRE"
    guard.step(435, 88.3, 385.15, 435, True, True, 9.5, True)
    assert guard.cap == 0
    for t in range(440, 1035, 5):
        guard.step(t, 30, 385, t, True, True, 9.5, False)
        assert guard.cap == 0
    guard.step(1035, 30, 385, 1035, True, True, 9.5, False)
    assert guard.cap == 3.5 and guard.state == "LIMITED_FIRE"
    guard.step(1040, 80, 385, 1040, True, True, 9.5, True)
    assert guard.cap == 0 and guard.state == "AIRFLOW_HOLD"
    # Residual steam can still trip the hard limit after we stop.
    guard.step(1045, 88, 385, 1045, True, True, 9.5, False)
    assert guard.state == "RETRY_BACKOFF" and guard.remaining == 1800
    for t in range(1050, 2845, 5):
        guard.step(t, 40, 385, t, True, True, 9.5, False)
        assert guard.cap == 0
    for t in range(2845, 3155, 5):
        guard.step(t, 70, 385, t, True, True, 9.5, t > 2845)
        assert guard.cap == 3.5
    assert guard.state == "NORMAL"


def test_medium_retry_needs_current_dry_evidence_and_demand():
    guard = DuctRecovery("AIRFLOW_HOLD", 385)
    for t in range(0, 700, 5):
        report = t if t < 565 or t >= 635 else 565
        guard.step(t, 70, 385, report, True, t != 695, 9.5, False)
        assert guard.cap == 0
    guard.step(700, 70, 385, 700, True, True, 9.5, False)
    assert guard.cap == 3.5
    guard.step(705, 70, 385, 705, False, True, 9.5, True)
    assert guard.cap == 0
    guard.step(710, 70, 385, 710, True, True, 9.5, False)
    assert guard.cap == 0


def test_raw_shelly_trip_cannot_be_masked_by_dry_sample(tmp_path):
    import hapsic_controller as module

    from test_output_safety import ARGS, BASE_STATES

    app = module.HapsicController()
    app.args = dict(ARGS, recovery_path=str(tmp_path / "hold.json"))
    app.states = dict(BASE_STATES)
    app.initialize()
    app.steam_voltage = 3.5
    app.states[app.SHELLY_DUCT_RH_ENTITY] = "88"
    app.states[app.HAPSIC_DUCT_RH_ENTITY] = "60"
    app._recovery_observation = lambda entity, now: (60 if entity == app.SAMPLED_DUCT_RH_ENTITY else 385, now)
    app.master_tick({})
    assert app.steam_voltage == 0
    assert app.recovery.state == "DRYING"


def test_limited_retry_hard_trip_backoff_survives_restart():
    guard = DuctRecovery("LIMITED_FIRE", 385)
    guard.step(310, 88, 385, 310, True, True, 9.5, True)
    assert guard.state == "RETRY_BACKOFF" and guard.cap == 0
    restored = DuctRecovery(guard.state, guard.reference, now=2000)
    for t in range(2000, 3800, 5):
        restored.step(t, 30, 560, t, True, True, 9.5, False)
        assert restored.cap == 0
    restored.step(3800, 30, 560, 3800, True, True, 9.5, False)
    assert restored.cap == 3.5 and restored.state == "LIMITED_FIRE"


def test_minimum_fire_stop_reenters_drying_and_blocks_rapid_restart():
    guard = DuctRecovery()
    # Trip at t=0, wait 300s drying with >60s dry RH, enter MINIMUM_FIRE at t=300.
    guard.step(0, 88, 320, 0, True, True, 9.5, True)
    for t in range(5, 300, 5):
        guard.step(t, 70, 320, t, True, True, 9.5, False)
        assert guard.cap == 0
    guard.step(300, 70, 320, 300, True, True, 9.5, False)
    assert guard.state == "MINIMUM_FIRE" and guard.cap == 3.5

    # One tick of firing, then demand drops to False at t=310.
    guard.step(305, 70, 320, 305, True, True, 9.5, True)
    assert guard.state == "MINIMUM_FIRE" and guard.cap == 3.5
    guard.step(310, 70, 320, 310, True, False, 9.5, True)
    assert guard.state == "DRYING" and guard.cap == 0 and guard.remaining == 300 and guard.reference == 0

    # Immediate demand return 5 seconds later must stay off for full 300s cooldown.
    for t in range(315, 610, 5):
        # Interrupt dryness near the end to verify fresh 60s dry qualification is required.
        rh = 81 if t == 560 else 70
        guard.step(t, rh, 320, t, True, True, 9.5, False)
        assert guard.cap == 0
    # At t=610 timer reaches 0, but dry_since restarted at t=565 (only 45s dry so far).
    guard.step(610, 70, 320, 610, True, True, 9.5, False)
    assert guard.state == "DRYING" and guard.reason == "DRY_RH_REQUIRED" and guard.cap == 0
    for t in range(615, 625, 5):
        guard.step(t, 70, 320, t, True, True, 9.5, False)
        assert guard.cap == 0
    guard.step(625, 70, 320, 625, True, True, 9.5, False)
    assert guard.state == "MINIMUM_FIRE" and guard.cap == 3.5


def test_minimum_fire_interruption_paths_match_native(tmp_path):
    import subprocess

    root = TRACE.parents[1]
    binary = tmp_path / "duct-recovery-minfire"
    subprocess.run(
        ["c++", "-std=c++17", "-I", str(root), str(root / "tests/duct_recovery_native.cpp"), "-o", str(binary)],
        check=True,
    )
    # Four interruption causes while firing in MINIMUM_FIRE: demand loss, interlock, stale input, NaN ceiling.
    cases = [
        ("demand", (310, 70, 320, 310, 1, 0, 9.5, 1), "DRYING_TIMER"),
        ("interlock", (310, 70, 320, 310, 0, 1, 9.5, 1), "INTERLOCK"),
        ("stale", (310, 70, 320, float("nan"), 1, 1, 9.5, 1), "STALE_INPUT"),
        ("nan_ceiling", (310, 70, 320, 310, 1, 1, float("nan"), 1), "DRYING_TIMER"),
    ]
    for _, interrupt_row, expected_reason in cases:
        inputs = [(0, 88, 320, 0, 1, 1, 9.5, 1)]
        inputs.extend((t, 70, 320, t, 1, 1, 9.5, 0) for t in range(5, 305, 5))
        inputs.append((305, 70, 320, 305, 1, 1, 9.5, 1))
        inputs.append(interrupt_row)
        inputs.append((315, 70, 320, 315, 1, 1, 9.5, 0))
        data = "".join(" ".join(map(str, row)) + "\n" for row in inputs)
        rows = subprocess.check_output([str(binary)], text=True, input=data).splitlines()
        guard = DuctRecovery()
        for values, output in zip(inputs, rows, strict=True):
            guard.step(*values)
            state, reason, cap, remaining, reference = output.split()
            assert (state, reason) == (guard.state, guard.reason)
            assert (float(cap), float(remaining), float(reference)) == (guard.cap, guard.remaining, guard.reference)
        # Check interruption tick and recovery tick.
        assert rows[-2].split()[:4] == ["DRYING", expected_reason, "0", "300"]
        assert rows[-1].split()[:4] == ["DRYING", "DRYING_TIMER", "0", "295"]
