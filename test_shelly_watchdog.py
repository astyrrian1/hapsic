"""TDD tests for HAPSIC's Shelly hardware watchdog keepalive refresh."""

import sys

from conftest import load_controller
from safety_test_support import Clock


def _make_live_controller(monkeypatch):
    """Build a HapsicController (production class) with deterministic clock."""
    clock = Clock()
    module = load_controller(
        f"_hapsic_watchdog_test_{id(clock)}",
        lambda name, value: monkeypatch.setitem(sys.modules, name, value),
    )
    module.time = clock
    c = module.HapsicController()
    c.args = {}
    commands = []
    states = {
        c.SHELLY_LIGHT_ENTITY: "on",
        c.SHELLY_DUCT_RH_ENTITY: "65.0",
        c.HAPSIC_DUCT_RH_ENTITY: "65.0",
        c.HAPSIC_DUCT_TEMP_ENTITY: "66.0",
    }

    def fake_get_state(entity, attribute=None):
        if attribute == "all":
            return None
        return states.get(entity)

    def fake_call_service(service, **kwargs):
        commands.append({"service": service, "time": clock.monotonic(), **kwargs})

    c.get_state = fake_get_state
    c.call_service = fake_call_service
    c.turn_off = lambda entity, **kw: fake_call_service("light/turn_off", entity_id=entity, **kw)
    c.turn_on = lambda entity, **kw: fake_call_service("light/turn_on", entity_id=entity, **kw)
    c.run_every = lambda *args, **kw: None
    c.run_in = lambda *args, **kw: None
    c.log = lambda *args, **kw: None
    c.initialize()
    commands.clear()
    return c, clock, commands, states


def test_steady_brightness_refreshes_shelly_every_60s_without_spam(monkeypatch):
    c, clock, commands, _ = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0

    # First write dispatches immediately.
    c.write_output()
    assert len(commands) == 1
    assert commands[0]["service"] == "light/turn_on"
    expected_brightness = int((6.0 / 10.0) * 255)
    assert commands[0]["brightness"] == expected_brightness

    # Ticks before 60s must NOT spam duplicate light/turn_on calls.
    for _ in range(11):  # 55 seconds total
        clock.advance(5)
        c.write_output()
    assert len(commands) == 1

    # At 60s elapsed, a watchdog refresh MUST re-dispatch light/turn_on.
    clock.advance(5)
    c.write_output()
    assert len(commands) == 2
    assert commands[1]["service"] == "light/turn_on"
    assert commands[1]["brightness"] == expected_brightness

    # After refresh, wait another full 60s before next refresh.
    clock.advance(55)
    c.write_output()
    assert len(commands) == 2
    clock.advance(5)
    c.write_output()
    assert len(commands) == 3


def test_brightness_change_resets_watchdog_refresh_timer(monkeypatch):
    c, clock, commands, _ = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    assert len(commands) == 1

    # Modulate voltage at t=40s -> dispatches new brightness and resets timer.
    clock.advance(40)
    c.steam_voltage = 7.0
    c.write_output()
    assert len(commands) == 2

    # 30s later (70s since first write, only 30s since brightness change): no refresh yet.
    clock.advance(30)
    c.write_output()
    assert len(commands) == 2

    # 30s later (60s since brightness change): refresh fires.
    clock.advance(30)
    c.write_output()
    assert len(commands) == 3
    assert commands[2]["brightness"] == int((7.0 / 10.0) * 255)


def test_external_off_recovery_resets_watchdog_refresh_timer(monkeypatch):
    c, clock, commands, states = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    assert len(commands) == 1

    # External off at t=40s triggers immediate re-dispatch and resets keepalive timer.
    clock.advance(40)
    states[c.SHELLY_LIGHT_ENTITY] = "off"
    c.write_output()
    assert len(commands) == 2

    # Once back on, no duplicate keepalive fires before +60s from recovery.
    states[c.SHELLY_LIGHT_ENTITY] = "on"
    clock.advance(55)
    c.write_output()
    assert len(commands) == 2
    clock.advance(5)
    c.write_output()
    assert len(commands) == 3


def test_off_and_fault_clear_refresh_state_and_rearm_cleanly(monkeypatch):
    c, clock, commands, states = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    assert len(commands) == 1
    assert c.last_output_dispatch_mono is not None

    # Turn OFF via fault.
    c.trigger_fault("test fault")
    states[c.SHELLY_LIGHT_ENTITY] = "off"
    assert c.last_output_dispatch_mono is None
    assert [cmd["service"] for cmd in commands if cmd["service"].startswith("light/")][-1] == "light/turn_off"

    # Wait 120s while OFF: must NEVER emit light/turn_on.
    commands.clear()
    clock.advance(120)
    c.write_output()
    assert all(cmd["service"] == "light/turn_off" for cmd in commands)
    assert not any(cmd["service"] == "light/turn_on" for cmd in commands)

    # Re-arm ON: dispatches immediately and refreshes again at +60s.
    commands.clear()
    c.fsm_state = "ACTIVE_CRUISE"
    c.steam_voltage = 5.0
    states[c.SHELLY_LIGHT_ENTITY] = "on"
    c.write_output()
    assert len(commands) == 1
    assert commands[0]["service"] == "light/turn_on"
    clock.advance(60)
    c.write_output()
    assert len(commands) == 2


def test_failed_refresh_does_not_advance_timestamp_and_retries_next_tick(monkeypatch):
    c, clock, commands, _ = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    assert len(commands) == 1

    clock.advance(60)
    orig_call_service = c.call_service

    def fail_once(service, **kwargs):
        raise RuntimeError("transient HA service error")

    c.call_service = fail_once
    try:
        c.write_output()
    except RuntimeError:
        pass

    # Restore transport and advance 5s: must retry immediately, NOT wait another 60s.
    c.call_service = orig_call_service
    clock.advance(5)
    c.write_output()
    assert len(commands) == 2
    assert commands[1]["service"] == "light/turn_on"


def test_shelly_transient_offline_recovery_triggers_immediate_keepalive(monkeypatch):
    c, clock, commands, states = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    assert len(commands) == 1

    # Transient <60s Wi-Fi blip while Shelly goes unavailable then returns "on".
    clock.advance(20)
    states[c.SHELLY_LIGHT_ENTITY] = "unavailable"
    assert c.check_shelly_availability(clock.time()) is True
    assert c.shelly_offline_since != 0

    clock.advance(10)
    states[c.SHELLY_LIGHT_ENTITY] = "on"
    assert c.check_shelly_availability(clock.time()) is True
    assert c.last_output_dispatch_mono is None

    # Next write_output immediately refreshes Shelly without waiting the remaining 30s.
    c.write_output()
    assert len(commands) == 2
    assert commands[1]["service"] == "light/turn_on"


def test_uncertain_output_blocks_watchdog_refresh_and_forces_off(monkeypatch):
    c, clock, commands, _ = _make_live_controller(monkeypatch)
    c.steam_voltage = 6.0
    c.write_output()
    commands.clear()

    # Explicitly mark uncertain on HapsicController (sole cause of block).
    c.output_commands.uncertain = True
    clock.advance(65)
    c.write_output()
    assert [cmd["service"] for cmd in commands] == ["light/turn_off"]
    assert c.last_output_dispatch_mono is None
