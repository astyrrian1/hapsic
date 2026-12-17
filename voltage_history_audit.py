"""Summarize HA state history in five-second intervals. Use exported timestamp/value series."""

import argparse
import json
from bisect import bisect_right
from collections import defaultdict
from statistics import median


class Series:
    def __init__(self, records):
        self.times = [t for t, _ in records]
        self.values = [value for _, value in records]

    def index(self, t):
        return bisect_right(self.times, t) - 1

    def at(self, t):
        index = self.index(t)
        return self.values[index] if index >= 0 else None


def summarize(data):
    series = {key: Series(records) for key, records in data.items()}
    changes = []
    for t, voltage in data["steam_voltage"]:
        if not changes or changes[-1][1] != voltage:
            changes.append((t, voltage))
    command = Series(changes)
    groups = defaultdict(list)
    for i, (start, voltage) in enumerate(zip(command.times, command.values)):
        if voltage is None or voltage <= 0 or i + 1 == len(command.times):
            continue
        end = command.times[i + 1]
        for t in range(int(start) + 301, int(end), 5):
            flow = series["supply_flow"].at(t)
            rh = series["pre_steam_rh"].at(t)
            if flow is None or rh is None or not (375 <= flow <= 400 and 40 <= rh <= 55):
                continue
            # Retain non-positive observations and count time where the estimate was unavailable.
            rate = series["health_measured_steam"].at(t)
            groups[voltage].append((i, rate))
    for voltage, samples in sorted(groups.items()):
        rates = [rate for _, rate in samples if rate is not None]
        if len(samples) < 50:
            continue
        if not rates:
            print(f"{voltage} V: no usable readings")
            continue
        print(
            f"{voltage:4.2f} V   {len(set(i for i, _ in samples)):3} holds"
            f"   {len(samples) * 5 / 60:7.1f} min   {len(rates) / len(samples):5.1%} coverage"
            f"   mean {sum(rates) / len(rates):5.2f}   median {median(rates):5.2f}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history")
    args = parser.parse_args()
    with open(args.history) as stream:
        summarize(json.load(stream))
