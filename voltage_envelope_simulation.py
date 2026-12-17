"""Offline sensitivity study of recovery commands and full-cycle delivery."""

import csv
from dataclasses import dataclass
from math import exp, sqrt
from pathlib import Path

TRIAL = Path(__file__).parent / "tests/duct_minimum_fire_trial.csv"


@dataclass(frozen=True)
class StepResponse:
    baseline: float
    rise: float
    delay: int
    tau: int
    error: float


def fit_trial(path):
    """Fit a delayed first-order RH step at the incident's temperature and airflow."""
    with path.open() as stream:
        rows = [(float(r["seconds"]), float(r["post_steam_rh"])) for r in csv.DictReader(stream)]
    baseline = rows[0][1]
    best = None
    for delay in range(20, 56):
        for tau in range(5, 41):
            factors = [1 - exp(-max(t - delay, 0) / tau) for t, _ in rows]
            rise = sum(f * (rh - baseline) for f, (_, rh) in zip(factors, rows)) / sum(f * f for f in factors)
            error = sqrt(sum((baseline + rise * f - rh) ** 2 for f, (_, rh) in zip(factors, rows)) / len(rows))
            if best is None or error < best.error:
                best = StepResponse(baseline, rise, delay, tau, error)
    return best


def peak_rh(model, voltage, response, period=300):
    """Thirty-minute open-loop peak to test whether a command would cross the guard."""
    fraction = voltage / 3.5
    rh = peak = model.baseline
    for second in range(1800):
        elapsed = second - model.delay
        if elapsed < 0 or (response == "inactive below 2" and voltage < 2):
            amplitude = 0
        elif response == "burst":
            amplitude = float(elapsed % period < period * fraction)
        else:
            amplitude = fraction
        goal = model.baseline + amplitude * model.rise
        # Decay time from the separate hot-cylinder slowdown replay.
        rh = goal + (rh - goal) * exp(-1 / (model.tau if amplitude else 9.25))
        peak = max(peak, rh)
    return peak


def cycle_rate(firing_rate, zero_delivery_fraction):
    """Average delivery over elapsed time with an assumed zero-output refill/reheat interval."""
    return firing_rate * (1 - zero_delivery_fraction)


if __name__ == "__main__":
    model = fit_trial(TRIAL)
    print(model)
    for v in (1, 1.5, 2, 2.5, 3, 3.5):
        print(
            f"{v:3.1f} V",
            {kind: round(peak_rh(model, v, kind), 1) for kind in ("proportional", "inactive below 2", "burst")},
        )
    for penalty in (0, 0.025, 0.05, 0.10, 0.20):
        print(
            f"{penalty:.1%} lost productive time relative to 9.5 V",
            {
                case: round(cycle_rate(gain, penalty), 3)
                for case, gain in [("flat", 1), ("proportional 10 V", 10 / 9.5)]
            },
        )
