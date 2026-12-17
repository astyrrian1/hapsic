import math

from voltage_envelope_simulation import TRIAL, cycle_rate, fit_trial, peak_rh


def test_reference_reproduces_high_limit_and_rejects_inactive_input():
    model = fit_trial(TRIAL)
    assert model.error < 1.5
    assert peak_rh(model, 3.5, "proportional") >= 88
    assert peak_rh(model, 1, "inactive below 2") == model.baseline


def test_equal_average_command_can_still_trip_in_long_bursts():
    model = fit_trial(TRIAL)
    assert peak_rh(model, 2.5, "proportional") < 80
    assert peak_rh(model, 2.5, "burst", period=300) >= 88


def test_full_cycle_gains_can_reverse():
    assert math.isclose(cycle_rate(10 / 9.5, 0.05), 1.0)
    assert cycle_rate(10 / 9.5, 0.10) < cycle_rate(1, 0)
