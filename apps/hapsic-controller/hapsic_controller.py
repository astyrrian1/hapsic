import json
import math
import os
import queue
import tempfile
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from itertools import product
from pathlib import Path
from uuid import uuid4

import appdaemon.plugins.hass.hassapi as hass


class DeliveryObserver:
    """Diagnostic-only SI observer. Never receives a controller or actuator object.

    Saturation pressure and dry-air specific volume follow ASHRAE 2017,
    independently checked against PsychroLib 2.5.0:
    https://psychrometrics.github.io/psychrolib/api_docs.html#psychrolib.GetMoistAirVolume
    """

    AIR_KEYS = ("upstream_t", "upstream_rh", "downstream_t", "downstream_rh", "flow")
    KEYS = AIR_KEYS + ("pressure", "command")
    DEFAULTS = dict(algorithm_version="delivery-si-3", airflow_basis="unverified", reporting_verified=False,
                    max_age=120.0, pressure_max_age=900.0, max_skew=30.0,
                    minimum_reports=3, stable_seconds=120.0, warmup_seconds=900.0,
                    off_seconds=900.0, baseline_seconds=600.0, minimum_flow=50.0,
                    min_evidence_voltage=3.5, upstream_t_margin=0.0, upstream_rh_margin=0.0, flow_margin=0.0,
                    command_range=0.2, flow_range=0.05, temperature_slope=0.2,
                    moisture_slope=0.0001, warning=60.0, recovery=65.0,
                    max_evidence=10080, max_window=512, site_pressure_pa=88600.0)

    def __init__(self, config=None):
        self.config = {**self.DEFAULTS, **deepcopy(config or {})}
        for key in ("max_age", "pressure_max_age", "max_skew", "stable_seconds", "warmup_seconds",
                    "off_seconds", "baseline_seconds", "minimum_flow", "command_range", "flow_range",
                    "temperature_slope", "moisture_slope", "max_evidence", "max_window", "site_pressure_pa"):
            if not self._finite(self.config[key]) or self.config[key] <= 0:
                raise ValueError(f"Invalid diagnostic setting: {key}")
        if not self._finite(self.config["min_evidence_voltage"]) or not 0 < self.config["min_evidence_voltage"] <= 10:
            raise ValueError("Invalid diagnostic setting: min_evidence_voltage")
        for key in ("upstream_t_margin", "upstream_rh_margin", "flow_margin"):
            if not self._finite(self.config[key]) or self.config[key] < 0:
                raise ValueError(f"Invalid diagnostic setting: {key}")
        if not 0 < self.config["warning"] < self.config["recovery"]:
            raise ValueError("Diagnostic recovery threshold must exceed warning")
        self.config_id = sha256(json.dumps(self.config, sort_keys=True, allow_nan=False).encode()).hexdigest()[:16]
        self.generation = self.config_id
        self.baseline = None
        self.reference = None
        self.candidate = None
        self.revision = 0
        self.archives = deque(maxlen=4)
        self.evidence = deque()
        self.window = deque()
        self.delivery_window = deque()
        self.previous = None
        self.last_mono = None
        self.last_utc = None
        self.clock_valid = False
        self.clock_anchor = None
        self.clock_recovery = None
        self.zero_since = None
        self.demand_since = None
        self.last_demand_mono = None
        self.cycle = 0
        self.off_period = 0
        self.off_period_open = False
        self.quarantined_evidence = []
        self.last_zero_end = None
        self.qualified_seconds = 0.0
        self.reason = "STARTUP"
        self.last_valid = {}
        self.alert_episode = 0
        self.alert_active = False
        self.alert_snapshot = None
        self.exclusions = {}
        self.cursors = {}
        self.source_identity = None
        self.last_measurement = self._missing("STARTUP")

    @staticmethod
    def _finite(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    @staticmethod
    def _missing(reason):
        return dict(status="unavailable", reason=reason, eligible=False, raw_kg_h=None,
                    corrected_kg_h=None, lower_kg_h=None, upper_kg_h=None, uncertainty_kg_h=None)

    @staticmethod
    def _convert(value, unit, key):
        if key.endswith("_t"):
            if unit in ("°C", "C"): return value, 1.0
            if unit in ("°F", "F"): return (value - 32.0) / 1.8, 1 / 1.8
        elif key.endswith("_rh") and unit == "%": return value, 1.0
        elif key == "flow":
            if unit in ("m³/h", "m3/h"): return value, 1.0
            if unit == "cfm": return value * 1.69901079552, 1.69901079552
        elif key == "pressure":
            factors = {"Pa": 1.0, "kPa": 1000.0, "hPa": 100.0, "mbar": 100.0, "inHg": 3386.389}
            if unit in factors: return value * factors[unit], factors[unit]
        elif key == "command" and unit == "V": return value, 1.0
        raise ValueError(f"Unsupported diagnostic unit: {key}")

    @staticmethod
    def humidity_ratio(temp, rh, pressure):
        if not -80 <= temp <= 100 or not 0 <= rh <= 100 or not 20000 <= pressure <= 120000:
            raise ValueError("Psychrometric input domain")
        kelvin = temp + 273.15
        if temp <= 0.01:
            log_p = (-5674.5359 / kelvin + 6.3925247 - 0.009677843 * kelvin
                     + 0.00000062215701 * kelvin ** 2 + 0.0000000020747825 * kelvin ** 3
                     - 0.0000000000009484024 * kelvin ** 4 + 4.1635019 * math.log(kelvin))
        else:
            log_p = (-5800.2206 / kelvin + 1.3914993 - 0.048640239 * kelvin
                     + 0.000041764768 * kelvin ** 2 - 0.000000014452093 * kelvin ** 3
                     + 6.5459673 * math.log(kelvin))
        vapor = math.exp(log_p) * rh / 100.0
        if vapor >= pressure: raise ValueError("Vapor pressure exceeds absolute pressure")
        return 0.621945 * vapor / (pressure - vapor)

    @classmethod
    def _rates(cls, values, offset):
        ut, ur, dt, dr, flow, pressure = values
        upstream = cls.humidity_ratio(ut, ur, pressure)
        downstream = cls.humidity_ratio(dt, dr, pressure)
        volume = 287.042 * (ut + 273.15) * (1 + 1.607858 * upstream) / pressure
        mass = flow / volume
        return mass * (downstream - upstream), mass * (downstream - upstream - offset), downstream - upstream

    def measure(self, snapshot, now):
        try:
            values, errors, times, ids = [], [], [], []
            verified = self.config["reporting_verified"] is True and self.config["airflow_basis"] == "actual_upstream"
            pressure_fallback = "pressure" not in snapshot
            for key in self.KEYS:
                if key == "pressure" and pressure_fallback:
                    values.append(self.config["site_pressure_pa"])
                    errors.append(None)
                    verified = False
                    continue
                item = snapshot[key]
                if not self._finite(item["value"]) or not self._finite(item["reported_at"]):
                    raise ValueError("Nonfinite source")
                age = now - item["reported_at"]
                max_age = self.config["pressure_max_age"] if key == "pressure" else self.config["max_age"]
                if not 0 <= age <= (15 if key == "command" else max_age):
                    raise ValueError("Stale or future source")
                value, factor = self._convert(item["value"], item["unit"], key)
                if key == "command":
                    if (not 0 <= value <= 10 or item.get("fault", False) or item.get("uncertain", False)
                            or item.get("verified") is not True or not item.get("source")):
                        raise ValueError("Command unavailable or faulted")
                    continue
                values.append(value)
                accuracy = item.get("accuracy")
                errors.append(abs(factor) * accuracy if self._finite(accuracy) and accuracy >= 0 else None)
                verified = verified and item.get("verified") is True and bool(item.get("source"))
                if key in self.AIR_KEYS:
                    times.append(item["reported_at"])
                    ids.append(str(item["report_id"]))
            if max(times) - min(times) > self.config["max_skew"]:
                raise ValueError("Source timestamp skew")
            if values[4] < 0: raise ValueError("Negative flow")
            offset = self.baseline["offset"] if self.baseline else 0.0
            raw, corrected, delta = self._rates(values, offset)
            lower = upper = uncertainty = None
            if all(error is not None for error in errors):
                # Enclose each w and specific-volume term independently. This
                # preserves correlated biases conservatively, without 1/sqrt(N).
                bounds = [(v - e, v + e) for v, e in zip(values, errors)]
                wu, wd, volumes = [], [], []
                for temp, rh, pressure in product(bounds[0], bounds[1], bounds[5]):
                    w = self.humidity_ratio(temp, min(100, max(0, rh)), pressure)
                    wu.append(w)
                    volumes.append(287.042 * (temp + 273.15) * (1 + 1.607858 * w) / pressure)
                for temp, rh, pressure in product(bounds[2], bounds[3], bounds[5]):
                    wd.append(self.humidity_ratio(temp, min(100, max(0, rh)), pressure))
                offset_error = self.baseline.get("residual", 0.0) if self.baseline else 0.0
                deltas = (min(wd) - max(wu) - offset - offset_error,
                          max(wd) - min(wu) - offset + offset_error)
                masses = (max(0, bounds[4][0]) / max(volumes), bounds[4][1] / min(volumes))
                rates = [m * d for m, d in product(masses, deltas)]
                lower, upper = min(rates), max(rates)
                uncertainty = max(corrected - lower, upper - corrected)
            reason = "OK" if verified else "UNVERIFIED_PROVENANCE_OR_AIRFLOW"
            if pressure_fallback: reason = "SITE_PRESSURE_ESTIMATE"
            if self.baseline and not self.baseline.get("uncertainty_known", False):
                lower = upper = uncertainty = None
            if self.baseline and snapshot["command"]["value"] > 0 and upper is not None and upper < 0:
                reason, verified = "MEASUREMENT_MISMATCH", False
            if reason == "OK" and self.baseline and not self._in_envelope(
                    dict(upstream_t=values[0], upstream_rh=values[1], flow=values[4])):
                reason = "OUTSIDE_BASELINE_ENVELOPE"
            return dict(status="valid" if verified and uncertainty is not None and reason == "OK" else "provisional",
                        reason=reason,
                        eligible=bool(verified), raw_kg_h=raw, corrected_kg_h=corrected,
                        lower_kg_h=lower, upper_kg_h=upper, uncertainty_kg_h=uncertainty,
                        delta_uncertainty=(uncertainty / (values[4] /
                                           (287.042 * (values[0] + 273.15) *
                                            (1 + 1.607858 * self.humidity_ratio(values[0], values[1], values[5])) /
                                            values[5]))) if uncertainty is not None and values[4] > 0 else None,
                        delta_w=delta, upstream_t=values[0], upstream_rh=values[1], flow=values[4],
                        report_ids=ids, source_times=times, commanded_voltage=snapshot["command"]["value"])
        except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
            return self._missing("INVALID_OR_MISSING_SOURCE")

    @staticmethod
    def _slope(rows, key):
        mean_t = sum(row["mono"] for row in rows) / len(rows)
        mean_v = sum(row[key] for row in rows) / len(rows)
        denominator = sum((row["mono"] - mean_t) ** 2 for row in rows)
        return (60 * sum((row["mono"] - mean_t) * (row[key] - mean_v) for row in rows) / denominator
                if denominator else 0.0)

    def _stable(self, rows, seconds):
        if not rows or rows[-1]["mono"] - rows[0]["mono"] < seconds - 1e-6: return False
        for index in range(5):
            if len({r["report_ids"][index] for r in rows}) < self.config["minimum_reports"]: return False
        volts = [row["commanded_voltage"] for row in rows]
        flow = [row["flow"] for row in rows]
        return (max(volts) - min(volts) <= self.config["command_range"] + 1e-9
                and max(flow) - min(flow) <= self.config["flow_range"] * sum(flow) / len(flow) + 1e-9
                and abs(self._slope(rows, "upstream_t")) <= self.config["temperature_slope"] + 1e-9
                and abs(self._slope(rows, "delta_w")) <= self.config["moisture_slope"] + 1e-12)

    def interrupt(self, reason):
        self.previous = None
        self.window.clear()
        self.delivery_window.clear()
        self.qualified_seconds = 0.0
        self.reason = reason
        self.exclusions[reason] = self.exclusions.get(reason, 0) + 1

    def _quarantine(self):
        # Preserve unscored mass/time summaries by cycle, not a second full ring.
        # Ambiguous UTC is never used again for retention or scoring.
        grouped = {}
        for block in self.evidence:
            cycle = block["cycle"]
            if cycle not in grouped:
                grouped[cycle] = deepcopy(block)
                continue
            merged = grouped[cycle]
            total = merged["seconds"] + block["seconds"]
            for key in ("measured", "lower", "upper", "reference", "reference_lower", "reference_upper"):
                merged[key] = ((merged[key] * merged["seconds"] + block[key] * block["seconds"]) / total
                               if merged[key] is not None and block[key] is not None else None)
            merged.update(end=block["end"], seconds=total)
        if grouped: self.quarantined_evidence = list(grouped.values())

    def _clock(self, mono, utc, synced):
        if not self._finite(mono) or (self.last_mono is not None and mono <= self.last_mono): return False
        step = (self.last_mono is not None and self._finite(utc) and self._finite(self.last_utc)
                and abs((utc - self.last_utc) - (mono - self.last_mono)) > 5)
        self.last_mono = mono
        if not synced or not self._finite(utc):
            self.clock_valid = False
            self.clock_recovery = mono
        elif self.clock_anchor is None:
            self.clock_anchor = utc - mono
            self.clock_valid = True
        elif abs(utc - mono - self.clock_anchor) > 5 or step:
            self.clock_valid = False
            self.clock_anchor = utc - mono
            self.clock_recovery = mono
            self._quarantine()
            self.evidence.clear()
        elif self.clock_recovery is not None and mono - self.clock_recovery >= 30:
            self.clock_valid = True
            self.clock_recovery = None
        self.last_utc = utc
        if self.clock_valid and self.evidence and self.evidence[-1]["end"] > utc + 5:
            self._quarantine()
            self.evidence.clear()
        return self.clock_valid

    def _active_demand_command_valid(self, snapshot, now):
        item = snapshot.get("command")
        if not isinstance(item, dict): return False
        if not self._finite(item.get("value")) or not self._finite(item.get("reported_at")): return False
        if not 0 <= now - item["reported_at"] <= 15: return False
        try:
            value, _ = self._convert(item["value"], item.get("unit"), "command")
        except ValueError:
            return False
        return (0 < value <= 10 and not item.get("fault", False) and not item.get("uncertain", False)
                and item.get("verified") is True and bool(item.get("source")))

    def observe(self, snapshot, mono, utc, *, synced=False):
        if not self._clock(mono, utc, synced):
            self.zero_since = self.demand_since = self.last_demand_mono = None
            self.interrupt("CLOCK_UNSYNCHRONIZED")
            self.last_measurement = self._missing("CLOCK_UNSYNCHRONIZED")
            return self.telemetry(utc)
        if self.demand_since is not None and (self.last_demand_mono is None or mono - self.last_demand_mono > 15):
            self.zero_since = self.demand_since = self.last_demand_mono = None
        result = self.measure(snapshot, utc)
        self.last_measurement = result
        if not result["eligible"] or result.get("flow", 0) < self.config["minimum_flow"]:
            self.zero_since = None
            if self._active_demand_command_valid(snapshot, utc):
                if self.demand_since is not None:
                    self.last_demand_mono = mono
            else:
                self.demand_since = self.last_demand_mono = None
            self.interrupt(result["reason"] if not result["eligible"] else "LOW_FLOW")
            return self.telemetry(utc)
        identity = {key: [snapshot[key].get(field) for field in ("source", "unit", "accuracy")]
                    for key in self.KEYS if key in snapshot}
        if self.source_identity is not None and identity != self.source_identity:
            self.command("baseline_reset")
            self.source_identity = identity
            self.interrupt("SOURCE_IDENTITY_CHANGED")
            self.last_measurement = self._missing("SOURCE_IDENTITY_CHANGED")
            return self.telemetry(utc)
        self.source_identity = identity
        row = {**result, "mono": mono, "utc": utc}
        voltage = row["commanded_voltage"]
        if self.previous and self.previous["commanded_voltage"] != voltage:
            if (self.previous["commanded_voltage"] == 0) != (voltage == 0):
                self.interrupt("COMMAND_INTERRUPTED")
        if self.previous and row["report_ids"] == self.previous["report_ids"]:
            if voltage > 0 and self.demand_since is not None:
                self.last_demand_mono = mono
            return self.telemetry(utc)
        if self.previous and (mono - self.previous["mono"] > self.config["max_age"]
                              or utc <= self.previous["utc"]
                              or any(a < b for a, b in zip(row["source_times"], self.previous["source_times"]))):
            self.interrupt("OBSERVATION_GAP")
            self.zero_since = None
            self.demand_since = None
            self.last_demand_mono = None
        if voltage == 0:
            if self.zero_since is None:
                self.zero_since = mono
                if not self.off_period_open: self.off_period += 1
                self.off_period_open = True
            self.last_zero_end = mono
            self.demand_since = None
            self.last_demand_mono = None
        else:
            self.off_period_open = False
            if self.demand_since is None:
                off = mono - self.zero_since if self.zero_since is not None else None
                if off is not None and off >= self.config["off_seconds"]: self.cycle += 1
                self.demand_since = mono
                self.warmup_until = mono + self.config["warmup_seconds"] if off is None or off >= 60 else mono
            self.last_demand_mono = mono
            self.zero_since = None
        if voltage > 0 and mono < self.warmup_until:
            self.interrupt("WARMUP")
            self.previous = row
            return self.telemetry(utc)
        if self.previous and (self.previous["commanded_voltage"] == 0) != (voltage == 0):
            self.interrupt("COMMAND_INTERRUPTED")
        self.window.append(row)
        duration = self.config["baseline_seconds"] if voltage == 0 else self.config["stable_seconds"]
        while len(self.window) > 1 and self.window[1]["mono"] <= mono - duration:
            self.window.popleft()
        if len(self.window) > self.config["max_window"]:
            self.interrupt("CAPACITY_EXHAUSTED")
        stable = self._stable(self.window, duration)
        prior = self.previous
        previously_qualified = self.reason == "QUALIFIED"
        self.reason = "QUALIFIED" if stable else "STABILIZING"
        if voltage == 0:
            self.delivery_window.clear()
            self.qualified_seconds = 0.0
            if stable and mono - self.zero_since >= self.config["off_seconds"] + duration:
                self._collect_baseline(row)
        elif stable and previously_qualified and prior:
            seconds = mono - prior["mono"]
            self.qualified_seconds += seconds
            if self._in_envelope(row) and self._in_envelope(prior):
                self._collect_reference(prior, seconds)
                matched = self._reference_rate(prior["commanded_voltage"], prior["flow"])
                if matched:
                    block = dict(start=prior["utc"], end=utc, seconds=seconds, cycle=self.cycle,
                                 generation=self.generation, measured=prior["corrected_kg_h"],
                                 lower=prior["lower_kg_h"], upper=prior["upper_kg_h"],
                                 reference=matched["value"], reference_lower=matched["lower"],
                                 reference_upper=matched["upper"])
                    self.delivery_window.append(block)
                    self._trim(self.delivery_window, self.config["stable_seconds"])
                    min_v = self.config["min_evidence_voltage"]
                    if voltage >= min_v - 1e-6 and prior["commanded_voltage"] >= min_v - 1e-6:
                        self._append_evidence(block)
                else:
                    self.delivery_window.clear()
            else:
                self.delivery_window.clear()
                self.exclusions["OUTSIDE_BASELINE_ENVELOPE"] = self.exclusions.get("OUTSIDE_BASELINE_ENVELOPE", 0) + 1
        else:
            self.delivery_window.clear()
        self.previous = row
        self.cursors = dict(zip(self.AIR_KEYS, row["report_ids"]))
        return self.telemetry(utc)

    def _in_envelope(self, row):
        if not self.baseline: return False
        margins = {
            "upstream_t": self.config["upstream_t_margin"],
            "upstream_rh": self.config["upstream_rh_margin"],
            "flow": self.config["flow_margin"],
        }
        return all(
            lo - margins.get(key, 0.0) - 1e-9 <= row[key] <= hi + margins.get(key, 0.0) + 1e-9
            for key, (lo, hi) in self.baseline["envelope"].items())

    def _collect_baseline(self, row):
        candidate = self.candidate
        if not candidate or candidate["kind"] != "baseline": return
        if any(window["period"] == self.off_period for window in candidate["windows"]): return
        if len(candidate["windows"]) >= 4: return
        rows = list(self.window)
        durations = [b["mono"] - a["mono"] for a, b in zip(rows, rows[1:])]
        mean = sum(a["delta_w"] * dt for a, dt in zip(rows, durations)) / sum(durations)
        window = dict(period=self.off_period, mean=mean, minimum=min(r["delta_w"] for r in rows),
                      maximum=max(r["delta_w"] for r in rows),
                      uncertainty_known=all(r["uncertainty_kg_h"] is not None for r in rows),
                      error=max(r["delta_uncertainty"] or 0 for r in rows),
                      envelope={key: [min(r[key] for r in rows), max(r[key] for r in rows)]
                                for key in ("upstream_t", "upstream_rh", "flow")})
        candidate["windows"].append(window)
        if len(candidate["windows"]) >= 3:
            training = candidate["windows"][:3]
            candidate["offset"] = sorted(w["mean"] for w in training)[1]
            candidate["residual"] = max(abs(w[k] - candidate["offset"]) for w in training
                                        for k in ("minimum", "maximum"))
            candidate["ready"] = (len(candidate["windows"]) == 4 and
                                  abs(mean - candidate["offset"]) <= candidate["residual"] + window["error"] + 1e-12)

    def command(self, action, revision=None, *, healthy=False):
        if action in ("baseline_start", "reference_start"):
            if action == "reference_start" and (not self.baseline or not healthy):
                raise ValueError("Reference requires accepted baseline and owner-confirmed healthy operation")
            self.revision += 1
            self.candidate = dict(kind=action.split("_")[0], revision=self.revision, ready=False,
                                  generation=self.generation, windows=[], bins={}, healthy=healthy)
            self.interrupt("CALIBRATION_STARTED")
        elif action == "cancel":
            self.candidate = None
        elif action in ("baseline_accept", "reference_accept"):
            candidate = self.review()
            if (type(revision) is not int or not candidate or candidate["kind"] != action.split("_")[0]
                    or candidate["revision"] != revision or not candidate["ready"]
                    or candidate["generation"] != self.generation):
                raise ValueError("Candidate is incomplete, incompatible, or stale")
            self._archive()
            if action == "baseline_accept":
                training = candidate["windows"][:3]
                self.baseline = dict(offset=candidate["offset"], residual=candidate["residual"],
                                     uncertainty_known=all(w["uncertainty_known"] for w in candidate["windows"]),
                                     envelope={key: [min(w["envelope"][key][0] for w in training),
                                                     max(w["envelope"][key][1] for w in training)]
                                               for key in ("upstream_t", "upstream_rh", "flow")})
                self.generation = sha256(json.dumps([self.config_id, self.revision, self.baseline],
                                                    sort_keys=True).encode()).hexdigest()[:16]
                self.reference = None
            else:
                self.reference = deepcopy(candidate)
                self.reference["bins"] = {k: b for k, b in self.reference["bins"].items() if b["ready"]}
            self.candidate = None
            self.evidence.clear()
            self.quarantined_evidence.clear()
            self.alert_active = False
            self.alert_snapshot = None
            self.last_valid.clear()
            self.interrupt("CALIBRATION_ACCEPTED")
        elif action in ("baseline_reset", "reference_reset"):
            self._archive()
            self.revision += 1
            if action == "baseline_reset":
                self.baseline = None
                self.generation = sha256(f"{self.config_id}:{self.revision}".encode()).hexdigest()[:16]
            self.reference = self.candidate = None
            self.evidence.clear()
            self.quarantined_evidence.clear()
            self.alert_active = False
            self.alert_snapshot = None
            self.last_valid.clear()
            self.interrupt("CALIBRATION_RESET")
        else:
            raise ValueError("Unknown diagnostic action")
        return self.review()

    def _archive(self):
        if self.baseline or self.reference:
            self.archives.append(deepcopy(dict(generation=self.generation, baseline=self.baseline,
                                               reference=self.reference)))

    def _collect_reference(self, row, seconds):
        candidate = self.candidate
        if not candidate or candidate["kind"] != "reference": return
        index = str(int(math.floor(row["commanded_voltage"] * 2 + 0.5)))
        bins = candidate["bins"]
        bucket = bins.setdefault(index, dict(seconds=0.0, cycles=[], voltage=0.0, flow=0.0, output=0.0,
                                            minimum_voltage=row["commanded_voltage"],
                                            maximum_voltage=row["commanded_voltage"],
                                            minimum_flow=row["flow"], maximum_flow=row["flow"],
                                            lower=None, upper=None, uncertainty_known=True, minimum_output=1e30,
                                            maximum_output=-1e30))
        if bucket["seconds"] >= 1800 and len(bucket["cycles"]) >= 3: return
        vmin, vmax = min(bucket["minimum_voltage"], row["commanded_voltage"]), max(
            bucket["maximum_voltage"], row["commanded_voltage"])
        fmin, fmax = min(bucket["minimum_flow"], row["flow"]), max(bucket["maximum_flow"], row["flow"])
        mean_flow = (bucket["flow"] + row["flow"] * seconds) / (bucket["seconds"] + seconds)
        if vmax - vmin > 0.2 + 1e-9 or fmax - fmin > 0.1 * mean_flow + 1e-9: return
        bucket.update(minimum_voltage=vmin, maximum_voltage=vmax, minimum_flow=fmin, maximum_flow=fmax)
        bucket["seconds"] += seconds
        if self.cycle not in bucket["cycles"]: bucket["cycles"].append(self.cycle)
        for key, source in (("voltage", "commanded_voltage"), ("flow", "flow"), ("output", "corrected_kg_h")):
            bucket[key] += row[source] * seconds
        bucket["minimum_output"] = min(bucket["minimum_output"], row["corrected_kg_h"])
        bucket["maximum_output"] = max(bucket["maximum_output"], row["corrected_kg_h"])
        bucket["uncertainty_known"] &= row["lower_kg_h"] is not None
        if row["lower_kg_h"] is not None:
            bucket["lower"] = min(bucket["lower"] if bucket["lower"] is not None else 1e30, row["lower_kg_h"])
            bucket["upper"] = max(bucket["upper"] if bucket["upper"] is not None else -1e30, row["upper_kg_h"])

    def review(self):
        candidate = deepcopy(self.candidate)
        if candidate and candidate["kind"] == "reference":
            for bucket in candidate["bins"].values():
                seconds = bucket["seconds"]
                bucket["ready"] = (seconds >= 1800 and len(bucket["cycles"]) >= 3 and bucket["output"] > 0)
                bucket["value"] = bucket["output"] / seconds if seconds else None
                bucket["command"] = bucket["voltage"] / seconds if seconds else None
                bucket["airflow"] = bucket["flow"] / seconds if seconds else None
                if not bucket["uncertainty_known"]: bucket["lower"] = bucket["upper"] = None
                if bucket["lower"] is not None and bucket["lower"] <= 0: bucket["ready"] = False
            candidate["ready"] = any(b["ready"] for b in candidate["bins"].values())
        return candidate

    def _reference_rate(self, voltage, flow):
        if not self.reference or self.reference["generation"] != self.generation: return None
        bins = sorted((int(index), bucket) for index, bucket in self.reference["bins"].items())
        matched = [(idx, b) for idx, b in bins if abs(flow / b["airflow"] - 1) <= 0.1 + 1e-9]
        for _, bucket in matched:
            if abs(voltage - bucket["command"]) < 1e-6:
                return {"value": bucket["value"], "lower": bucket["lower"], "upper": bucket["upper"]}
        for (left_idx, left), (right_idx, right) in zip(matched, matched[1:]):
            if right_idx - left_idx != 1 or not left["command"] <= voltage <= right["command"]: continue
            weight = (voltage - left["command"]) / (right["command"] - left["command"])
            known = left["lower"] is not None and right["lower"] is not None
            return dict(value=left["value"] * (1 - weight) + right["value"] * weight,
                        lower=min(left["lower"], right["lower"]) if known else None,
                        upper=max(left["upper"], right["upper"]) if known else None)
        return None

    @staticmethod
    def _trim(blocks, seconds):
        total = sum(block["seconds"] for block in blocks)
        while blocks and total - blocks[0]["seconds"] >= seconds - 1e-9:
            total -= blocks.popleft()["seconds"]
        if blocks and total > seconds:
            old = blocks[0]
            remaining = old["seconds"] - total + seconds
            blocks[0] = {**old, "start": old["end"] - (old["end"] - old["start"]) * remaining / old["seconds"],
                         "seconds": remaining}

    def _append_evidence(self, block):
        self.evidence.append(deepcopy(block))
        self._trim(self.evidence, 7200)
        if len(self.evidence) > self.config["max_evidence"]:
            self.evidence.pop()
            self.interrupt("CAPACITY_EXHAUSTED")

    @staticmethod
    def _score(blocks, minimum, cycles=0):
        seconds = sum(b["seconds"] for b in blocks)
        result = dict(value=None, lower=None, upper=None, seconds=seconds, status="insufficient_data",
                      cycles=len({b["cycle"] for b in blocks}))
        if seconds < minimum - 1e-6 or result["cycles"] < cycles: return result
        measured = sum(b["measured"] * b["seconds"] for b in blocks)
        reference = sum(b["reference"] * b["seconds"] for b in blocks)
        if reference <= 0: return result
        result.update(value=100 * measured / reference, status="provisional")
        if all(b["lower"] is not None and b["reference_lower"] is not None for b in blocks):
            lo_ref = sum(b["reference_lower"] * b["seconds"] for b in blocks)
            hi_ref = sum(b["reference_upper"] * b["seconds"] for b in blocks)
            if lo_ref <= 0: return {**result, "value": None, "status": "inconclusive"}
            lo = sum(b["lower"] * b["seconds"] for b in blocks)
            hi = sum(b["upper"] * b["seconds"] for b in blocks)
            ratios = [100 * a / b for a, b in product((lo, hi), (lo_ref, hi_ref))]
            result.update(lower=min(ratios), upper=max(ratios), status="valid")
        return result

    def telemetry(self, now):
        safe_now = now if self.clock_valid and self._finite(now) else None
        while self.evidence and safe_now is not None and self.evidence[0]["end"] < safe_now - 7 * 86400:
            self.evidence.popleft()
        if self.evidence and safe_now is not None and self.evidence[0]["start"] < safe_now - 7 * 86400:
            first = self.evidence[0]
            cutoff = now - 7 * 86400
            first["seconds"] *= (first["end"] - cutoff) / (first["end"] - first["start"])
            first["start"] = cutoff
        stable_s = self.config["stable_seconds"]
        delivery = (
            self._score(self.delivery_window, stable_s)
            if self.reason == "QUALIFIED"
            else self._score([], stable_s)
        )
        canister = self._score(self.evidence, 1800, 3)
        canister["ready"] = canister["seconds"] >= 7200 and canister["cycles"] >= 3
        if not canister["ready"] and canister["value"] is not None: canister["status"] = "provisional"
        if self.evidence:
            canister["last_observed_at"] = self.evidence[-1]["end"]
            if safe_now is not None and now - self.evidence[-1]["end"] > 86400:
                canister.update(value=None, lower=None, upper=None, status="stale")
        if not self.clock_valid:
            delivery.update(value=None, status="unavailable")
            canister.update(value=None, lower=None, upper=None, status="unavailable")
        decision = "inconclusive"
        if canister["status"] == "valid" and canister["ready"]:
            if canister["upper"] < self.config["warning"]:
                if not self.alert_active:
                    self.alert_episode += 1
                    self.alert_snapshot = deepcopy(canister)
                self.alert_active = True
                decision = "warn"
            elif canister["lower"] > self.config["recovery"]:
                self.alert_active = False
                decision = "clear"
        for key, metric in (("delivery", delivery), ("canister", canister)):
            if metric["value"] is not None:
                self.last_valid[key] = {**metric, "at": (self.evidence[-1]["end"] if key == "canister"
                                                        else self.delivery_window[-1]["end"])}
        return dict(schema_version=1, generation=self.generation, clock_valid=self.clock_valid,
                    observed_at=max(self.last_measurement.get("source_times", []), default=None),
                    source_contract=deepcopy(self.source_identity),
                    measurement=deepcopy(self.last_measurement),
                    qualification=dict(stable=self.reason == "QUALIFIED", reason=self.reason,
                                       qualified_seconds=self.qualified_seconds, cycle_id=self.cycle),
                    calibration=dict(status=("uncalibrated" if not self.reference else
                                             "valid" if self.baseline["uncertainty_known"] else "provisional"),
                                     reference_id=self.reference["revision"] if self.reference else None,
                                     baseline=deepcopy(self.baseline), reference=deepcopy(self.reference),
                                     coverage=list(self.reference["bins"]) if self.reference else [],
                                     candidate=self.review()),
                    delivery=delivery, canister=canister, last_valid=deepcopy(self.last_valid),
                    alert=dict(decision=decision, episode=self.alert_episode, active=self.alert_active,
                               warning=self.config["warning"], recovery=self.config["recovery"],
                               evidence=deepcopy(self.alert_snapshot)),
                    exclusions=dict(self.exclusions))

    def export_state(self):
        return deepcopy(dict(schema_version=1, config_id=self.config_id, generation=self.generation,
                             revision=self.revision, baseline=self.baseline, reference=self.reference,
                             candidate=self.candidate, archives=list(self.archives), evidence=list(self.evidence),
                             cursors=self.cursors, cycle=self.cycle, off_period=self.off_period,
                             source_identity=self.source_identity,
                             off_period_open=self.off_period_open, quarantined_evidence=self.quarantined_evidence,
                             last_valid=self.last_valid, alert_episode=self.alert_episode,
                             alert_active=self.alert_active, alert_snapshot=self.alert_snapshot))

    def restore(self, state):
        if (state.get("schema_version") != 1 or state.get("config_id") != self.config_id
                or len(state.get("evidence", [])) > self.config["max_evidence"]):
            raise ValueError("Incompatible diagnostic storage")
        # JSON roundtrip enforces finite numbers and detaches caller-owned state.
        state = json.loads(json.dumps(state, allow_nan=False))
        self._validate_state(state, max_age=self.config["max_age"])
        for key in ("generation", "revision", "baseline", "reference", "candidate", "cursors", "cycle", "off_period",
                    "last_valid", "alert_episode", "alert_active", "source_identity", "off_period_open",
                    "quarantined_evidence", "alert_snapshot"):
            setattr(self, key, state[key])
        self.evidence = deque(state["evidence"])
        self.archives = deque(state["archives"], maxlen=4)
        self.zero_since = self.demand_since = self.last_demand_mono = None
        self.interrupt("RESTART")

    @classmethod
    def _validate_state(cls, state, *, max_age=120.0):
        try:
            for key in ("revision", "cycle", "off_period", "alert_episode"):
                if type(state[key]) is not int or state[key] < 0: raise ValueError("Invalid counter")
            if not isinstance(state["generation"], str) or len(state["generation"]) != 16:
                raise ValueError("Invalid generation")
            if type(state["alert_active"]) is not bool: raise ValueError("Invalid alert")
            alert = state["alert_snapshot"]
            if alert is not None and (not isinstance(alert, dict) or alert.get("status") != "valid"
                                      or not all(cls._finite(alert.get(k)) for k in ("value", "lower", "upper"))
                                      or not alert["lower"] <= alert["value"] <= alert["upper"]
                                      or alert.get("seconds", 0) < 7200 or alert.get("cycles", 0) < 3):
                raise ValueError("Invalid warning evidence")
            if type(state["off_period_open"]) is not bool: raise ValueError("Invalid period")
            if not isinstance(state["quarantined_evidence"], list): raise ValueError("Invalid quarantine")
            if not isinstance(state["cursors"], dict) or not isinstance(state["last_valid"], dict):
                raise ValueError("Invalid cursor/history")
            if len(state["archives"]) > 4: raise ValueError("Invalid archives")
            if state["source_identity"] is not None and not isinstance(state["source_identity"], dict):
                raise ValueError("Invalid identity")
            baseline = state["baseline"]
            if baseline is not None:
                if (not cls._finite(baseline["offset"]) or not cls._finite(baseline["residual"])
                        or baseline["residual"] < 0 or type(baseline["uncertainty_known"]) is not bool):
                    raise ValueError("Invalid baseline")
                for key in ("upstream_t", "upstream_rh", "flow"):
                    lo, hi = baseline["envelope"][key]
                    if not cls._finite(lo) or not cls._finite(hi) or lo > hi: raise ValueError("Invalid envelope")
            reference = state["reference"]
            if reference is not None:
                if baseline is None or reference["generation"] != state["generation"]:
                    raise ValueError("Incompatible reference")
                if not 1 <= len(reference["bins"]) <= 21: raise ValueError("Invalid bins")
                for index, bucket in reference["bins"].items():
                    if not 0 <= int(index) <= 20 or bucket["seconds"] < 1800 or len(set(bucket["cycles"])) < 3:
                        raise ValueError("Invalid reference evidence")
                    for key in ("value", "command", "airflow"):
                        if not cls._finite(bucket[key]) or bucket[key] <= 0: raise ValueError("Invalid reference rate")
                    if bucket["lower"] is not None:
                        if not 0 < bucket["lower"] <= bucket["value"] <= bucket["upper"]:
                            raise ValueError("Invalid reference bounds")
            previous_end = -math.inf
            for block in state["evidence"]:
                if (block["generation"] != state["generation"] or reference is None
                        or not all(cls._finite(block[key]) for key in
                                   ("start", "end", "seconds", "measured", "reference"))
                        or block["start"] < previous_end or not 0 < block["seconds"] <= max_age
                        or block["end"] <= block["start"]
                        or abs(block["end"] - block["start"] - block["seconds"]) > 5 + 1e-6
                        or block["reference"] <= 0):
                    raise ValueError("Invalid evidence block")
                for lo, hi in (("lower", "upper"), ("reference_lower", "reference_upper")):
                    if block[lo] is not None and (not cls._finite(block[lo]) or not cls._finite(block[hi])
                                                 or block[lo] > block[hi]):
                        raise ValueError("Invalid evidence bounds")
                previous_end = block["end"]
            if state["candidate"] is not None:
                candidate = state["candidate"]
                if (candidate["kind"] not in ("baseline", "reference") or candidate["generation"] != state["generation"]
                        or len(candidate["windows"]) > 4 or len(candidate["bins"]) > 21):
                    raise ValueError("Invalid candidate")
        except (KeyError, TypeError, OverflowError) as error:
            raise ValueError("Malformed diagnostic storage") from error


def source_timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    raise ValueError("Missing source timestamp")


class DiagnosticStore:
    """Atomic JSON checkpoints outside the HACS-installed source directory."""

    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        if self.path.stat().st_size > 8 * 1024 * 1024: raise ValueError("Diagnostic storage exceeds size bound")
        return json.loads(self.path.read_text(),
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite")))

    def save(self, state):
        payload = json.dumps(state, allow_nan=False, separators=(",", ":"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            if os.path.exists(name): os.unlink(name)


class MoistureForecast:
    """Read-only elapsed-time forecast. No access to controller or observer state."""

    RHO = 1.041  # Site dry-air approximation in kg/m³, shared with the control model.
    PRESSURE = 88.6
    WINDOW = 1800
    MINIMUM_SECONDS = 60
    DEFAULTS = dict(volume_m3=1060.5, uptake=12.0, leakage_m3_h=51.0, exchange_h=3.0)
    ACTIVE = {"ACTIVE_CRUISE", "TURBO_PENDING", "ACTIVE_TURBO"}
    PAUSED = {"STANDBY", "HYGIENIC_PURGE", "DUCT_HOLD", "DUCT_LIMITED"}

    def __init__(self, settings=None):
        settings = settings if isinstance(settings, dict) else {}
        self.building = {k: settings.get(k, v) for k, v in self.DEFAULTS.items()}
        raw_min = settings.get("minimum_seconds", self.MINIMUM_SECONDS)
        self.minimum_seconds = (
            float(raw_min)
            if DeliveryObserver._finite(raw_min) and 0 < raw_min <= self.WINDOW
            else float(self.MINIMUM_SECONDS)
        )
        self._leakage_pinned = "leakage_m3_h" in settings
        self.rows = deque(maxlen=512)
        self.inputs = None

    @staticmethod
    def _ratio(celsius, rh=1.0):
        p = rh * 0.61121 * math.exp(17.625 * celsius / (243.04 + celsius))
        return 0.62198 * p / (MoistureForecast.PRESSURE - p)

    @classmethod
    def solve(cls, *, room_c, target_c, inlet_c, outside_c, flow_m3_h, delivery_kg_h,
              lower_kg_h, upper_kg_h, volume_m3, uptake, leakage_m3_h, duct_temp_c, exchange_h=3.0):
        """Solve the constant-input balance for air and a reversible material store."""
        invalid = dict(status="unavailable", eta_h=None)
        bounded = lower_kg_h is not None or upper_kg_h is not None
        temperatures = (room_c, target_c, inlet_c, outside_c, duct_temp_c)
        if (not all(DeliveryObserver._finite(t) and -80 <= t <= 70 for t in temperatures)
                or not all(DeliveryObserver._finite(x) for x in
                           (flow_m3_h, delivery_kg_h, volume_m3, uptake, leakage_m3_h, exchange_h))
                or not (20 <= flow_m3_h <= 10000 and 0 < volume_m3 <= 100000 and 1 <= uptake <= 100
                        and 0 <= leakage_m3_h <= 10000 and abs(delivery_kg_h) <= 100
                        and (exchange_h == 0 or 0.01 <= exchange_h <= 168))
                or bounded and not (DeliveryObserver._finite(lower_kg_h) and DeliveryObserver._finite(upper_kg_h)
                                    and -100 <= lower_kg_h <= delivery_kg_h <= upper_kg_h <= 100)):
            return invalid
        room, target, inlet, outside = map(cls._ratio, temperatures[:4])
        vent, leak = cls.RHO * flow_m3_h, cls.RHO * leakage_m3_h
        loss = vent * (room - inlet) + leak * (room - outside)
        needed = vent * (target - inlet) + leak * (target - outside)
        air_tau = volume_m3 / (flow_m3_h + leakage_m3_h)

        def equilibrium(rate):
            w = (rate + vent * inlet + leak * outside) / (vent + leak)
            if w <= 0:
                return None
            a = math.log(cls.PRESSURE * w / (0.62198 + w) / 0.61121)
            return 243.04 * a / (17.625 - a)

        def air_only_for(rate, target_needed):
            return air_tau * math.log1p((target_needed - loss) / (rate - target_needed))

        def arrival_for(rate, target_needed):
            # Both stores start at room humidity. The step response has two
            # decay rates. Bracket the crossing by air-only and instantaneous
            # uptake, and use the product of the roots to avoid cancellation.
            left = air_only_for(rate, target_needed)
            right = left * uptake
            if exchange_h == 0 or uptake == 1:
                return right
            a = 1 / air_tau
            total = a + uptake / exchange_h
            fast = (total + math.sqrt(max(0.0, total * total - 4 * a / exchange_h))) / 2
            slow = a / (exchange_h * fast)
            weight = (a - slow) / (fast - slow)
            fraction = (target_needed - loss) / (rate - loss)
            for _ in range(40):
                mid = (left + right) / 2
                rise = -weight * math.expm1(-fast * mid) - (1 - weight) * math.expm1(-slow * mid)
                if rise < fraction:
                    left = mid
                else:
                    right = mid
            return right

        def air_only(rate):
            return air_only_for(rate, needed)

        def arrival(rate):
            return arrival_for(rate, needed)

        limit_c = equilibrium(delivery_kg_h)
        result = dict(eta_h=None, limit_c=limit_c, loss_kg_h=loss,
                      required_kg_h=needed, net_kg_h=delivery_kg_h - loss,
                      duct_headroom_kg_h=vent * (cls._ratio(duct_temp_c, 0.82) - inlet) - delivery_kg_h)
        if bounded:
            result.update(lower_c=equilibrium(lower_kg_h), upper_c=equilibrium(upper_kg_h))
        if room_c >= target_c:
            result.update(status="reached", eta_h=0.0)
        elif bounded and needed > upper_kg_h + 1e-9:
            result["status"] = "unreachable"
        elif bounded and needed >= lower_kg_h - 1e-9:
            result["status"] = "uncertain"
        elif delivery_kg_h <= needed + 1e-9:
            result["status"] = "above_estimate"
        else:
            eta = arrival(delivery_kg_h)
            if eta > 72:
                return {**result, "status": "beyond_horizon"}
            air_time = air_only(delivery_kg_h)
            result.update(status="eta", eta_h=eta, air_only_h=air_time, instant_storage_h=air_time * uptake)
            if bounded:
                result.update(earliest_h=arrival(upper_kg_h), latest_h=arrival(lower_kg_h))
        if result["status"] in ("above_estimate", "unreachable", "uncertain") and delivery_kg_h <= needed + 1e-9:
            result["target_shortfall_kg_h"] = max(0.0, needed - delivery_kg_h)
            approach_eta_h = None
            approach_dp_c = None
            if limit_c is not None and (delivery_kg_h - loss) > 0.02 and (limit_c - room_c) >= 0.25:
                cand_c = room_c + 0.85 * (limit_c - room_c)
                cand_w = cls._ratio(cand_c)
                cand_needed = vent * (cand_w - inlet) + leak * (cand_w - outside)
                if cand_needed > loss + 1e-9 and delivery_kg_h > cand_needed + 1e-9:
                    t_app = arrival_for(delivery_kg_h, cand_needed)
                    if DeliveryObserver._finite(t_app) and 0.0 < t_app <= 72.0:
                        approach_eta_h = t_app
                        approach_dp_c = cand_c
            result["approach_eta_h"] = approach_eta_h
            result["approach_dp_c"] = approach_dp_c
        return result

    def invalidate(self):
        self.inputs = None
        self.rows.clear()
        return dict(status="unavailable", eta_h=None)

    def observe(self, packet, now, *, measurement=None, reference_upper=None, generation=None):
        """Accumulate completed intervals only. Never bridge a dropout or a change of basis."""
        self.inputs = None
        try:
            return self._observe(packet, now, measurement or {}, reference_upper, generation)
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            return self.invalidate()

    def _observe(self, packet, now, measurement, reference_upper, generation):
        finite = DeliveryObserver._finite
        stamp = packet["published_at"]
        state, volts = packet["fsm"]["state"], packet["io"]["steam_volts"]
        air = packet["psychrometrics"]
        flow = air["supply_flow_m3_h"]
        if (not finite(stamp) or not 0 <= now - stamp <= 15 or state not in self.ACTIVE | self.PAUSED
                or not finite(volts) or not 0 <= volts <= 10 or not finite(flow) or not 20 <= flow <= 10000
                or air["inputs_current"] is not True or air["duct_temp_fallback_active"] is not False
                or measurement.get("reason") == "MEASUREMENT_MISMATCH"):
            return self.invalidate()

        def c(value):
            if not finite(value) or not -112 <= value <= 158:
                raise ValueError("Invalid dew point")
            return (value - 32) / 1.8

        building = dict(self.building)
        physics = packet.get("physics") if isinstance(packet.get("physics"), dict) else {}
        leakage_source = "configured" if self._leakage_pinned else "prior"
        if not self._leakage_pinned:
            dyn_leak = physics.get("leakage_m3_h")
            if finite(dyn_leak) and 0 <= dyn_leak <= 10000:
                building["leakage_m3_h"] = float(dyn_leak)
                src = physics.get("leakage_source")
                leakage_source = src if isinstance(src, str) and src else "adaptive"
        raw_windows = physics.get("leakage_windows", 0)
        leakage_windows = raw_windows if type(raw_windows) is int and raw_windows >= 0 else 0
        raw_fan = packet.get("fan_optimizer")
        fan_optimizer = None
        if isinstance(raw_fan, dict) and isinstance(raw_fan.get("recommended"), str):
            net_lo = raw_fan.get("net_low_lb_h")
            net_med = raw_fan.get("net_medium_lb_h")
            net_hi = raw_fan.get("net_high_lb_h")
            if finite(net_lo) and finite(net_med):
                fan_optimizer = dict(
                    enabled=bool(raw_fan.get("enabled", False)),
                    recommended=raw_fan["recommended"],
                    net_low_lb_h=float(net_lo),
                    net_medium_lb_h=float(net_med),
                    reason=str(raw_fan.get("reason", "UNKNOWN")),
                )
                if finite(net_hi):
                    fan_optimizer["net_high_lb_h"] = float(net_hi)
                if "owned_high" in raw_fan:
                    fan_optimizer["owned_high"] = bool(raw_fan.get("owned_high", False))

        process = packet["process"]
        user_target_f = process["user_target"]
        eff_raw = process.get("effective_target")
        eco_active = bool(process.get("eco_target_active", False)) and finite(eff_raw)
        active_target_f = float(eff_raw) if eco_active else float(user_target_f)
        target_mode = "eco" if eco_active else "goal"

        context = dict(room_c=c(air["room_dp"]), target_c=c(active_target_f),
                       inlet_c=c(air["pre_steam_dp"]), outside_c=c(air["outdoor_dp"]),
                       duct_temp_c=air["duct_temp_c"], flow_m3_h=flow, **building)
        if not finite(context["duct_temp_c"]) or not -80 <= context["duct_temp_c"] <= 70:
            return self.invalidate()
        w_room = self._ratio(context["room_c"])
        w_target = self._ratio(context["target_c"])
        w_goal = self._ratio(c(user_target_f))
        w_inlet = self._ratio(context["inlet_c"])
        w_outside = self._ratio(context["outside_c"])
        vent_rate = self.RHO * flow
        leak_rate = self.RHO * context["leakage_m3_h"]
        erv_loss = vent_rate * (w_room - w_inlet)
        leak_loss = leak_rate * (w_room - w_outside)
        loss_now = erv_loss + leak_loss
        required_now = vent_rate * (w_target - w_inlet) + leak_rate * (w_target - w_outside)
        goal_required_now = vent_rate * (w_goal - w_inlet) + leak_rate * (w_goal - w_outside)
        paused = state in self.PAUSED or volts == 0
        corrected = (generation is not None and measurement.get("eligible") is True
                     and measurement.get("reason") == "OK" and measurement.get("status") == "valid"
                     and finite(measurement.get("flow")) and abs(measurement["flow"] / flow - 1) <= 0.10)
        if corrected:
            rate, lo, hi = (measurement[k] for k in ("corrected_kg_h", "lower_kg_h", "upper_kg_h"))
            if not all(finite(x) for x in (rate, lo, hi)) or not lo <= rate <= hi:
                return self.invalidate()
            source = "baseline_corrected"
        else:
            rate = self.RHO * flow * (self._ratio(c(air["post_steam_dp"])) - self._ratio(context["inlet_c"]))
            lo = hi = rate
            source = "duct_estimate"
        # A stopped command contributes elapsed time but no assumed ongoing
        # production. Under power retain negative sensor differences.
        if volts == 0:
            rate = lo = hi = 0.0
        basis = (source, generation if corrected else None)
        if self.rows:
            gap = stamp - self.rows[-1][0]
            if gap < 0 or gap > 15 or self.rows[-1][1] != basis or abs(flow / self.rows[0][2] - 1) > 0.10:
                self.rows.clear()
        if not self.rows or stamp > self.rows[-1][0]:
            self.rows.append((stamp, basis, flow, rate, lo, hi, volts >= 9.5 and not paused, paused))
        cutoff = stamp - self.WINDOW
        while len(self.rows) > 1 and self.rows[1][0] <= cutoff:
            self.rows.popleft()
        seconds = stamp - max(cutoff, self.rows[0][0])
        paused_seconds = 0.0
        previous = self.rows[0]
        for row in self.rows:
            duration = row[0] - max(cutoff, previous[0])
            if previous[7]:
                paused_seconds += duration
            previous = row
        breakdown = dict(
            erv_loss_kg_h=erv_loss,
            leak_loss_kg_h=leak_loss,
            leakage_m3_h=context["leakage_m3_h"],
            leakage_source=leakage_source,
            leakage_windows=leakage_windows,
            current_delivery_kg_h=rate,
            paused_seconds=round(paused_seconds, 1),
            target_mode=target_mode,
            target_dp_f=round(active_target_f, 1),
            goal_dp_f=round(float(user_target_f), 1),
            goal_required_kg_h=goal_required_now,
        )
        if fan_optimizer is not None:
            breakdown["fan_optimizer"] = fan_optimizer
        result = dict(source=source, seconds=round(seconds, 1), eta_h=None, status="collecting")
        reached = context["room_c"] >= context["target_c"]
        if reached and seconds < self.minimum_seconds:
            return {**result, **breakdown, "status": "reached", "eta_h": 0.0,
                    "loss_kg_h": loss_now, "required_kg_h": required_now}
        if not reached:
            if paused:
                return {**result, **breakdown, "status": "paused"}
            if seconds < self.minimum_seconds:
                return {**result, **breakdown, "loss_kg_h": loss_now, "required_kg_h": required_now}

        totals = [0.0, 0.0, 0.0]
        at_max = volts >= 9.5
        previous = self.rows[0]
        for row in self.rows:
            duration = row[0] - max(cutoff, previous[0])
            for i in range(3):
                totals[i] += duration * previous[3 + i]
            at_max = at_max and previous[6]
            previous = row
        delivery = totals[0] / seconds
        lower = upper = None
        if corrected and at_max and seconds >= self.WINDOW and finite(reference_upper) and reference_upper > 0:
            lower = totals[1] / seconds
            upper = max(totals[2] / seconds, reference_upper)
        inputs = dict(**context, delivery_kg_h=delivery, lower_kg_h=lower, upper_kg_h=upper)
        solution = self.solve(**inputs)
        if solution["status"] == "unavailable":
            return self.invalidate()
        self.inputs = inputs
        return {**result, **solution, **breakdown, "delivery_kg_h": delivery, "lower_kg_h": lower, "upper_kg_h": upper}


class HapsicDiagnostics(hass.Hass):
    """Separately scheduled AppDaemon observer, with no actuator dependency.

    MQTT event/service API: https://appdaemon.readthedocs.io/en/latest/MQTT_API_REFERENCE.html
    Configure pin_app: true so callbacks serialize; only immutable persistence
    snapshots cross to the single I/O worker. Work queue is bounded to one save.
    """

    SOURCES = {
        "upstream_t": "sensor.zehnder_comfoair_q_a4cb9c_supply_air_temperature",
        "upstream_rh": "sensor.zehnder_comfoair_q_a4cb9c_supply_air_humidity",
        "downstream_t": "sensor.shelly0110dimg3_28372f3e866c_temperature_2",
        "downstream_rh": "sensor.shelly0110dimg3_28372f3e866c_input_100_analog",
        "flow": "sensor.zehnder_comfoair_q_a4cb9c_supply_fan_flow",
        "pressure": "sensor.gw1200b_absolute_pressure",
    }

    def initialize(self):
        self.boot_id = str(uuid4())
        self.connection_revision = 0
        self.mqtt_online = None
        self.sequence = 0
        self.producer = self.args.get("producer_id", "hapsic-python")
        self.mqtt_namespace = self.args.get("mqtt_namespace", "mqtt")
        self.topic = self.args.get("diagnostics_topic", "hapsic/telemetry/diagnostics")
        self.control_topic = self.args.get("control_topic", "hapsic/telemetry/state")
        self.sources = {key: {"entity": entity, **self.args.get("sources", {}).get(key, {})}
                        for key, entity in self.SOURCES.items()}
        self.observer = DeliveryObserver({**self.args.get("diagnostic_config", {}), "sources": self.sources})
        base_path = Path(self.args.get("data_path", "/config/hapsic-data/diagnostics-v1.json"))
        # A changed binding/policy never overwrites the previous configuration's history.
        self.store = DiagnosticStore(base_path.with_name(
            f"{base_path.stem}-{self.observer.config_id}{base_path.suffix}"))
        self.commands = queue.Queue(maxsize=16)
        self.requests = deque(maxlen=64)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hapsic-diagnostic-storage")
        self.pending_save = None
        self.pending_acks = deque(maxlen=16)
        self.last_checkpoint = time.monotonic()
        self.control = None
        self.forecast = MoistureForecast(self.args.get("forecast"))
        self.forecast_packet = None
        self.storage_error = None
        try:
            state = self.store.load()
            self.observer.restore(state)
            self.requests.extend(state.get("requests", []))
        except FileNotFoundError:
            pass
        except Exception as error:
            self.storage_error = type(error).__name__
            self.log(f"Diagnostic storage rejected: {type(error).__name__}; commissioning required", level="WARNING")
        try:
            self.listen_event(self.diagnostic_connectivity, "MQTT_MESSAGE", namespace=self.mqtt_namespace)
        except Exception as error:
            self.log(f"Diagnostic connection events unavailable: {type(error).__name__}", level="WARNING")
        for topic in (self.control_topic, self.topic + "/command"):
            try:
                self.call_service("mqtt/subscribe", namespace=self.mqtt_namespace, topic=topic)
                self.listen_event(self.diagnostic_message, "MQTT_MESSAGE", namespace=self.mqtt_namespace, topic=topic)
            except Exception as error:
                self.log(f"Diagnostic MQTT unavailable: {type(error).__name__}", level="WARNING")
        self.run_every(self.diagnostic_tick, "now", 5)

    def diagnostic_connectivity(self, event, data, kwargs):
        state = data.get("state")
        if state not in ("Connected", "Disconnected"): return
        self.mqtt_online = state == "Connected"
        self.control = None
        self.forecast_packet = None
        self.forecast.invalidate()
        self.observer.zero_since = self.observer.demand_since = self.observer.last_demand_mono = None
        self.observer.interrupt("MQTT_CONNECTION_CHANGED")
        if self.mqtt_online:
            self.connection_revision += 1
            for topic in (self.control_topic, self.topic + "/command"):
                try:
                    self.call_service("mqtt/subscribe", namespace=self.mqtt_namespace, topic=topic)
                except Exception as error:
                    self.log(f"Diagnostic resubscribe failed: {type(error).__name__}", level="WARNING")

    def diagnostic_message(self, event, data, kwargs):
        try:
            if data.get("retain", False): return
            payload = data.get("payload", "")
            if len(payload) > 32768: raise ValueError("Oversized diagnostic message")
            payload = json.loads(payload)
            if data["topic"] == self.control_topic:
                voltage = payload["io"]["steam_volts"]
                state = payload["fsm"]["state"]
                if state not in {"INITIALIZING", "STANDBY", "ACTIVE_CRUISE", "TURBO_PENDING", "ACTIVE_TURBO",
                                 "HYGIENIC_PURGE", "FAULT", "MAINTENANCE_LOCKOUT", "DUCT_HOLD", "DUCT_LIMITED"}:
                    raise ValueError("Unknown controller state")
                fault = state == "FAULT"
                if not DeliveryObserver._finite(voltage) or not 0 <= voltage <= 10: raise ValueError("Invalid command")
                if fault:
                    self.observer.zero_since = self.observer.demand_since = self.observer.last_demand_mono = None
                elif voltage == 0:
                    self.observer.demand_since = self.observer.last_demand_mono = None
                if self.control and (fault or voltage != self.control["value"]):
                    values = [r["commanded_voltage"] for r in self.observer.window] + [voltage, self.control["value"]]
                    if (fault or (voltage == 0) != (self.control["value"] == 0)
                            or max(values) - min(values) > self.observer.config["command_range"] + 1e-9):
                        self.observer.interrupt("COMMAND_EVENT")
                self.control = dict(value=voltage, unit="V", source=self.control_topic, verified=True,
                                    report_id=str(time.monotonic_ns()), reported_at=time.time(), fault=fault,
                                    controller_state=state)
                self.forecast_packet = payload
            else:
                if (payload.get("schema_version") != 1 or payload.get("producer_id") != self.producer
                        or not isinstance(payload.get("request_id"), str) or len(payload["request_id"]) > 128):
                    raise ValueError("Invalid diagnostic command envelope")
                if payload["request_id"] in self.requests:
                    self._ack(dict(schema_version=1, producer_id=self.producer,
                                   request_id=payload["request_id"], status="accepted"))
                    return
                if (not payload["request_id"] or "\0" in payload["request_id"]
                        or not DeliveryObserver._finite(payload.get("issued_at"))
                        or not -5 <= time.time() - payload["issued_at"] <= 30):
                    raise ValueError("Expired command")
                self.commands.put_nowait((time.monotonic(), payload))
        except (ValueError, TypeError, KeyError, queue.Full, RecursionError):
            if data.get("topic") == self.control_topic:
                self.control = None
                self.forecast_packet = None
                self.observer.zero_since = self.observer.demand_since = self.observer.last_demand_mono = None
            self.observer.interrupt("MESSAGE_REJECTED")

    def _snapshot(self):
        snapshot = {}
        for key, binding in self.sources.items():
            state = self.get_state(binding["entity"], attribute="all")
            if not isinstance(state, dict): continue
            attrs = state.get("attributes", {})
            field = binding.get("timestamp_field", "last_reported")
            timestamp = attrs.get(field, state.get(field))
            try:
                value = float(state["state"])
                if not math.isfinite(value): continue
                unit = attrs.get("unit_of_measurement", binding.get("unit"))
                snapshot[key] = dict(value=value, unit=unit, reported_at=source_timestamp(timestamp),
                                     report_id=str(timestamp), source=binding["entity"],
                                     verified=binding.get("reporting_verified", False),
                                     accuracy=binding.get("accuracy"))
            except (ValueError, TypeError, KeyError):
                continue
        if self.control: snapshot["command"] = deepcopy(self.control)
        return snapshot

    def _publish(self, topic, payload):
        if self.mqtt_online is False: raise RuntimeError("Diagnostic MQTT disconnected")
        self.call_service("mqtt/publish", namespace=self.mqtt_namespace, topic=topic, retain=False, qos=0,
                          payload=json.dumps(payload, allow_nan=False, separators=(",", ":")))

    def _save_completed(self):
        if self.pending_save is None or not self.pending_save[0].done(): return
        future, replacement, ack = self.pending_save
        self.pending_save = None
        try:
            future.result()
        except Exception as error:
            self.storage_error = type(error).__name__
            self.observer.interrupt("STORAGE_ERROR")
            if ack: self._ack({**ack, "status": "rejected", "reason": "STORAGE_ERROR"})
            return
        self.storage_error = None
        if replacement is not None:
            self.observer = replacement
            self.requests.append(ack["request_id"])
        if ack: self._ack({**ack, "status": "accepted"})

    def _ack(self, payload):
        try:
            self._publish(self.topic + "/ack", payload)
        except Exception:
            self.pending_acks.append(payload)

    def _forecast(self, payload, now, accepting):
        if accepting or self.storage_error or not self.control:
            return self.forecast.invalidate()
        measurement = payload["measurement"]
        # A valid sensor reading prior to baseline acceptance is still raw.
        baseline = self.observer.baseline
        generation = self.observer.generation if baseline and baseline["uncertainty_known"] else None
        reference = None
        if generation and measurement.get("status") == "valid" and payload["qualification"]["stable"]:
            reference = self.observer._reference_rate(9.5, measurement["flow"])
        return self.forecast.observe(self.forecast_packet, now, measurement=measurement,
                                     generation=generation, reference_upper=reference and reference["upper"])

    def diagnostic_tick(self, kwargs):
        try:
            self._save_completed()
            if self.pending_acks:
                self._ack(self.pending_acks.popleft())
            if self.pending_save is None and not self.commands.empty():
                received, action = self.commands.get_nowait()
                ack = dict(request_id=action["request_id"], producer_id=self.producer, schema_version=1)
                try:
                    if time.monotonic() - received > 30 or action["request_id"] in self.requests:
                        raise ValueError("Expired or duplicate request")
                    replacement = DeliveryObserver(self.observer.config)
                    replacement.restore(self.observer.export_state())
                    replacement.command(action["action"], action.get("revision"), healthy=action.get("healthy") is True)
                    state = replacement.export_state()
                    state["requests"] = (list(self.requests) + [action["request_id"]])[-64:]
                    self.pending_save = (self.worker.submit(self.store.save, state), replacement, ack)
                    self.observer.interrupt("STORAGE_PENDING")
                except (ValueError, KeyError):
                    self._publish(self.topic + "/ack", {**ack, "status": "rejected", "reason": "INVALID_ACTION"})
            now, mono = time.time(), time.monotonic()
            snapshot = self._snapshot()
            self.sequence += 1
            accepting = self.pending_save is not None and self.pending_save[1] is not None
            if accepting:
                payload = self.observer.telemetry(now)
            else:
                payload = self.observer.observe(snapshot, mono, now,
                                                synced=self.args.get("clock_verified", False))
            try:
                payload["qualification"]["forecast"] = self._forecast(payload, now, accepting)
            except Exception as error:
                payload["qualification"]["forecast"] = self.forecast.invalidate()
                self.log(f"Forecast unavailable: {type(error).__name__}", level="WARNING")
            self._publish(self.topic + "/inputs", dict(
                schema_version=1, producer_id=self.producer, boot_id=self.boot_id,
                sequence=self.sequence, connection_id=f"{self.boot_id}:{self.connection_revision}",
                published_at=now, samples=snapshot, forecast_input=self.forecast.inputs))
            if self.pending_save is None and mono - self.last_checkpoint >= 300:
                state = self.observer.export_state()
                state["requests"] = list(self.requests)
                self.pending_save = (self.worker.submit(self.store.save, state), None, None)
                self.last_checkpoint = mono
            payload.update(producer_id=self.producer, boot_id=self.boot_id, sequence=self.sequence,
                           published_at=now, storage_error=self.storage_error)
            self._publish(self.topic, payload)
        except Exception as error:
            self.observer.zero_since = self.observer.demand_since = self.observer.last_demand_mono = None
            self.observer.interrupt("OBSERVER_ERROR")
            self.log(f"Diagnostic tick failed: {type(error).__name__}", level="WARNING")

    def terminate(self):
        self.worker.shutdown(wait=False, cancel_futures=True)


def airflow_shadow(samples, now, flow, rh, applied):
    """Observation only: propose a preemptive stop for a wet duct during a rapid flow decline."""
    while samples and samples[0][0] < now - 60:
        samples.popleft()
    if not math.isfinite(flow) or flow <= 0 or not math.isfinite(rh):
        return None
    samples.append((now, flow))
    peak = max(value for _, value in samples)
    return 0.0 if rh >= 82 and flow <= 0.9 * peak else applied


class DuctRecovery:
    """Deterministic post-trip guard. Times are monotonic seconds in one clock domain."""

    def __init__(self, state="NORMAL", reference=0.0, now=0.0):
        if state not in ("NORMAL", "DRYING", "MINIMUM_FIRE", "AIRFLOW_HOLD", "LIMITED_FIRE", "RETRY_BACKOFF"):
            raise ValueError("Invalid duct recovery state")
        needs_flow = state not in ("NORMAL", "DRYING")
        if type(reference) not in (float, int) or not math.isfinite(reference) or reference < 0:
            raise ValueError("Invalid recovery airflow")
        if needs_flow and not reference:
            raise ValueError("Invalid recovery airflow")
        self.state = state
        self.reference = reference
        cooldown = 1800 if state == "RETRY_BACKOFF" else 300
        self.deadline = now + cooldown if state != "NORMAL" else 0
        self.was_high = False
        self.last_tick = self.last_report = math.nan
        self.dry_since = self.lift_since = self.run_since = self.lifted_run_since = None
        self.cap = 9.5 if state == "NORMAL" else 0.0
        self.reason = "NORMAL" if state == "NORMAL" else "RESTART_HOLD"
        self.remaining = max(0, self.deadline - now) + (300 if state == "AIRFLOW_HOLD" else 0)

    def step(self, now, rh, flow, report, enabled, demand, ceiling, was_firing):
        """report is the older of the latest RH and flow observations. NaN means unavailable."""
        if not (0 <= now - self.last_tick <= 30 and 0 <= report - self.last_report <= 30):
            self.dry_since = self.lift_since = self.run_since = self.lifted_run_since = None
        self.last_tick, self.last_report = now, report
        fresh = 0 <= now - report <= 30 and 0 <= rh <= 100 and math.isfinite(flow) and flow >= 20
        high = rh >= 88
        limited = self.state == "LIMITED_FIRE"
        # Count a sustained high reading as one trip, including the steam tail.
        if high and (limited or (self.state == "AIRFLOW_HOLD" and not self.was_high)):
            self.state = "RETRY_BACKOFF"
        self.was_high = high
        if high:
            self.deadline = now + (1800 if self.state == "RETRY_BACKOFF" else 300)
            if self.state == "NORMAL":
                self.state = "DRYING"
        trial = self.state in ("MINIMUM_FIRE", "LIMITED_FIRE")
        interrupted = not (enabled and fresh and demand and ceiling >= 3.5)
        if trial and (high or (was_firing and ceiling < 3.5) or (limited and (rh >= 80 or interrupted))):
            self.state = "AIRFLOW_HOLD"
            if math.isfinite(flow) and flow >= 20:
                self.reference = flow
            self.deadline = now + 300
        elif self.state == "MINIMUM_FIRE" and was_firing and interrupted:
            # A firing minimum-fire trial that stops must re-enter DRYING rather than leaving
            # MINIMUM_FIRE open for an immediate next-tick restart without cooldown or dry RH.
            self.state = "DRYING"
            self.reference = 0.0
            self.deadline = max(self.deadline, now + 300)
            self.dry_since = self.run_since = self.lifted_run_since = None

        def since(start, condition):
            if not condition:
                return None
            return now if start is None else start

        dry = enabled and fresh and rh < 80
        lifted = enabled and fresh and self.reference > 0 and flow * 100 >= self.reference * 115
        self.dry_since = since(self.dry_since, dry)
        self.lift_since = since(self.lift_since, lifted)
        running = dry and was_firing and demand and ceiling >= 3.5 and trial
        self.run_since = since(self.run_since, running)
        self.lifted_run_since = since(self.lifted_run_since, running and lifted)

        def qualified(start, seconds=60):
            return start is not None and report - start >= seconds

        # Extra cooling time replaces the airflow increase at unchanged flow.
        same_flow = self.state == "AIRFLOW_HOLD" and not qualified(self.lift_since)
        self.remaining = max(0.0, self.deadline + (300 if same_flow else 0) - now)
        self.cap = 0.0
        self.reason = self.state
        if self.state == "NORMAL":
            self.cap = 9.5
            return
        if not enabled or not fresh:
            self.reason = "INTERLOCK" if not enabled else "STALE_INPUT"
            return
        if self.remaining:
            self.reason = "RETRY_TIMER" if same_flow or self.state == "RETRY_BACKOFF" else "DRYING_TIMER"
            return
        if not demand or not ceiling >= 3.5:
            self.reason = "DEMAND_OR_CEILING"
            return
        if self.state in ("DRYING", "AIRFLOW_HOLD", "RETRY_BACKOFF"):
            if not qualified(self.dry_since):
                self.reason = "DRY_RH_REQUIRED"
                return
            if self.state == "DRYING":
                self.reference = flow
            self.state = "LIMITED_FIRE" if same_flow or self.state == "RETRY_BACKOFF" else "MINIMUM_FIRE"
        if qualified(self.lifted_run_since) or qualified(self.run_since, 300):
            self.state = "NORMAL"
            self.reference = 0.0
        # Hand control back at the applied voltage on the release tick.
        self.cap = 3.5
        self.reason = "LIMITED_FIRE" if self.state == "LIMITED_FIRE" else "MINIMUM_FIRE"


class OutputCommandTracker:
    """Single-owner bookkeeping; callback threads must enqueue acknowledgements.

    Service acceptance is not device execution. Reports must retain their source
    identity and a validated original timestamp mapped to the monotonic clock.
    """

    def __init__(self, clock):
        self.clock = clock
        self.generation = 0
        self.requested_brightness = 0
        self.reported_brightness = None
        self.pending_on = {}
        self.completed_on = set()
        self.last_device_completion_at = None
        self.oldest_on_at = None
        self.last_send_at = None
        self.last_off_at = None
        self.last_on_ack_at = None
        self.off_since = None
        self.uncertain = False
        self.report_id = None
        self.report_at = None

    def poll(self):
        now = self.clock()
        if self.oldest_on_at is not None and now - self.oldest_on_at >= 15:
            self.uncertain = True
        if self.report_at is None or now - self.report_at > 60:
            self.off_since = None

    def sent(self, brightness):
        self.poll()
        if type(brightness) is not int or not 0 <= brightness <= 255:
            raise ValueError("Invalid output command")
        if brightness and self.uncertain:
            raise ValueError("Output delivery uncertain; ON inhibited")
        now = self.clock()
        self.generation += 1
        self.requested_brightness = brightness
        self.last_send_at = now
        self.off_since = None
        if brightness:
            self.pending_on[self.generation] = False
            if self.oldest_on_at is None:
                self.oldest_on_at = now
        else:
            self.last_off_at = now
        return self.generation

    def acknowledge(self, generation, success):
        self.poll()
        if generation not in self.pending_on:
            return
        if success is not True:
            # An error/timeout cannot prove the integration never sent the ON.
            self.uncertain = True
            return
        self.pending_on[generation] = True
        self.last_on_ack_at = self.clock()

    def device_completed(self, generation):
        """Record qualified, command-correlated completion, never HA acceptance.

        The transport adapter must bind this generation to this tracker/session
        and exact device/component. A timeout, reconnect, or uncorrelated state
        report cannot call this method. Completion does not prove physical OFF.
        """
        self.poll()
        if type(generation) is not int or generation not in self.pending_on:
            return
        if generation in self.completed_on:
            return
        self.completed_on.add(generation)
        self.last_device_completion_at = self.clock()

    def observe(self, brightness, report_id, reported_at):
        self.poll()
        now = self.clock()
        if report_id == self.report_id:
            return
        if (not report_id or type(brightness) is not int or not 0 <= brightness <= 255
                or not isinstance(reported_at, (int, float)) or not math.isfinite(reported_at)
                or not 0 <= now - reported_at <= 60):
            self.reported_brightness = None
            self.off_since = None
            return
        if self.report_at is not None and reported_at <= self.report_at:
            return
        self.report_id = report_id
        self.report_at = reported_at
        self.reported_brightness = brightness
        if brightness:
            self.off_since = None
            if self.requested_brightness == 0:
                self.uncertain = True
        after_send = self.last_send_at is not None and reported_at > self.last_send_at
        # All outstanding commands need separate qualified completion evidence.
        # The subsequent report checks the final target, not physical shutdown.
        completed = self.pending_on.keys() <= self.completed_on
        after_completion = (self.last_device_completion_at is None
                            or reported_at > self.last_device_completion_at)
        if brightness == self.requested_brightness and completed and after_completion and after_send:
            self.pending_on.clear()
            self.completed_on.clear()
            self.oldest_on_at = None
            if brightness == 0 and self.last_off_at is not None and reported_at > self.last_off_at:
                if self.off_since is None:
                    self.off_since = now

    def rearm(self, *, healthy_seconds):
        self.poll()
        if (type(healthy_seconds) not in (int, float) or not math.isfinite(healthy_seconds)
                or healthy_seconds < 60 or self.pending_on or self.off_since is None):
            return False
        self.uncertain = False
        return True


class HapsicController(hass.Hass):
    SHELLY_LIGHT_ENTITY = "light.shelly0110dimg3_28372f3e866c"
    SAMPLED_DUCT_RH_ENTITY = "sensor.hapsic_sampled_duct_rh"
    SHELLY_DUCT_RH_ENTITY = "sensor.shelly0110dimg3_28372f3e866c_input_100_analog"
    HAPSIC_DUCT_TEMP_ENTITY = "sensor.hapsic_cleansed_post_steam_temp"
    HAPSIC_DUCT_RH_ENTITY = "sensor.hapsic_cleansed_post_steam_rh"
    SHELLY_OFFLINE_FAULT_SECONDS = 60.0
    SHELLY_WATCHDOG_REFRESH_SECONDS = 60.0
    SENSOR_LOSS_GRACE_SECONDS = 60.0
    ADAPTIVE_LEAKAGE_DEFAULT_CFM = 30.0
    ADAPTIVE_LEAKAGE_MIN_M3H = 20.0
    ADAPTIVE_LEAKAGE_MAX_M3H = 200.0
    ADAPTIVE_LEAKAGE_SCHEMA_VERSION = 2
    ADAPTIVE_LEAKAGE_WINDOW_H = 2.0
    ADAPTIVE_LEAKAGE_TAU_H = 72.0
    ADAPTIVE_LEAKAGE_VOLUME_M3 = 1060.5
    ADAPTIVE_LEAKAGE_RHO_SI = 1.041
    ADAPTIVE_LEAKAGE_U_EFF = 1.0 + 11.0 * (1.0 - math.exp(-2.0 / 3.0))
    ADAPTIVE_LEAKAGE_MIN_GRAD = 1.041 * 0.0012
    ADAPTIVE_LEAKAGE_MIN_STEAM_KG_H = 0.30
    ADAPTIVE_LEAKAGE_WIN_CLIP_LO = 0.0
    ADAPTIVE_LEAKAGE_WIN_CLIP_HI = 260.0
    ADAPTIVE_LEAKAGE_PRIOR_GRAD = 0.004
    ADAPTIVE_LEAKAGE_PARTIAL_CHECKPOINT_SEC = 600.0
    ADAPTIVE_LEAKAGE_PARTIAL_MAX_AGE_SEC = 900.0
    BOILER_CURVE_RAMP_UP_SETTLE_SEC = 300.0     # 5 min after OFF/stasis or upward bin step
    BOILER_CURVE_STEP_DOWN_SETTLE_SEC = 1800.0  # 30 min after downward bin step (electrode boil-down)
    STASIS_MIN_IGNITION_VOLTS = 4.5
    WARM_RESTART_STEAM_LB_H = 1.0               # Live duct steam confirming boiler is already hot on reload
    WARM_RESTART_MIN_DUCT_RH = 45.0             # Minimum duct RH before accepting warm-restart bypass
    LOW_DOWNSHIFT_MAX_DUCT_DERIV_F = 1.0        # Block Med->Low downshift while plume rises >=1.0 F/min
    IGNITION_FAN_SETTLE_TICKS = 24              # 120s post-shatter / warm-restart Medium settle before Low
    REFILL_DIP_STEP_RH = 4.0                    # Single-tick raw RH plunge indicating cold fill water
    REFILL_DIP_DROP_RH = 6.0                    # Drop from recent cruising peak while firing
    REFILL_FREEZE_TICKS = 24                    # Up to 120s initial freeze across fill + re-boil recovery
    REFILL_DRAIN_MAX_TICKS = 72                 # Hard 360s cap for full canister drain + cold refill + re-boil
    REFILL_COLLAPSED_STEAM_LB_H = 0.60          # Live raw steam threshold confirming deep drain/fill quench
    REFILL_REBOUND_GRACE_TICKS = 18             # 90s post-refill grace damping quantized re-boil steps <80% RH
    REFILL_REBOUND_MIN_RH = 77.5                # Skip slope projection below 77.5% RH during refill recovery
    REFILL_REBOUND_SLOPE_RH = 80.0              # Skip <=1.5% quantized slope amplification below 80.0% in grace
    BOILER_CURVE_REFILL_SETTLE_SEC = 180.0      # 3 min post-refill thermal re-settle gate before curve updates
    QUANTIZED_RH_STEP_MAX = 1.5                 # Max report-on-change RH step normalized over unchanged dwell
    UP_SLEW_TICKS = 9                           # 45s per +0.5 V step below 74% RH (matches boiler+duct lag)
    NEAR_CEILING_RH = 74.0                      # Slow upward slew & bound integrator near 78% RH cap
    NEAR_CEILING_UP_SLEW_TICKS = 36             # 180s per +0.5 V step in [74%, 76.5%) RH (preserves 300s bin learning)
    CEILING_HOLD_UP_RH = 76.5                   # Hold upward voltage slew once >=76.5% RH under 78% cap
    DOWN_SLEW_TICKS = 4                         # 20s per -0.5 V downward modulation step
    CEILING_TRIM_DEADBAND_F = 0.3               # Tight +/-0.3F deadband above 78% cap (and while unwinding <0 trim)
    PHYSICS_ROLLING_TICKS = 24                  # 2-minute (24 * 5s) rolling smoothed physics window
    ECO_TARGET_MARGIN_F = 0.0                   # Target max_achievable_dp directly (already duty-discounted)
    ECO_TARGET_FLOOR_F = 35.0                   # Safety floor (wood/instruments)
    ECO_TARGET_STEP_HYSTERESIS_F = 0.5          # Minimum move before adjusting active eco target
    ECO_TARGET_ENGAGE_TICKS = 60                # 5 min sustained infeasibility before shedding target
    ECO_TARGET_REVERT_TICKS = 60                # 5 min sustained feasibility before restoring user goal
    ECO_TARGET_HIGH_INFIL_M3H = 90.0            # Threshold to attribute shedding to high infiltration
    ECO_ANTI_DRYOUT_MARGIN_F = 1.1              # Anti-dryout floor above room_dp while below goal (>1.0F deadband)
    SUSTAINED_DUTY_FACTOR = 0.90                # Canister drain/refill & 78% RH backoff allowance (~10% dead-time)
    DUTY_OBS_MIN_TICKS = 360                    # 30 min of demand-saturated cruising before discounting duty below 0.90
    DUTY_OBS_WINDOW_TICKS = 720                 # 60 min rolling window (5s ticks) for observed canister duty cycle
    DUTY_OBS_MIN_FACTOR = 0.65                  # Lower bound on observed duty factor
    DUTY_IDLE_RESET_TICKS = 180                 # 15 min non-demanding resets stale observed duty back to 0.90
    DUTY_REHEAT_PAUSE_TICKS = 12                # >=60s pause at 0 V triggers post-0V warm-reheat settle window
    DUTY_REHEAT_SETTLE_SEC = 180.0              # 180s post-0V settle window before sampling observed duty factor
    FAN_HANDBACK_MAX_RETRIES = 12               # 60s bounded retry window when waiting for Boost/spin-down exit
    WIND_STACK_CS = 0.0299                      # ASHRAE 2-story shelter class 3 stack coeff (CFM^2 / in^4 / F)
    WIND_STACK_CW = 0.0086                      # ASHRAE 2-story shelter class 3 wind coeff (CFM^2 / in^4 / mph^2)
    WIND_STACK_REF_DT_F = 25.0                  # Calm reference indoor-outdoor delta-T (F)
    WIND_STACK_REF_WIND_MPH = 5.0               # Calm reference wind speed (mph)
    WIND_SPEED_MAX_VALID_MPH = 150.0            # Physical sanity ceiling (rejects corrupt wind sensor spikes)
    WIND_FACTOR_MIN = 0.55                      # Lower clamp on Sherman-Grimsrud weather multiplier
    WIND_FACTOR_MAX = 2.50                      # Upper clamp on Sherman-Grimsrud weather multiplier
    VELOCITY_SAMPLE_INTERVAL_SEC = 60.0         # 1-minute downsampled cadence for structure velocity OLS
    VELOCITY_MIN_SAMPLES = 15                   # Require >=15 min of history before reporting non-zero slope
    VELOCITY_MIN_SPAN_SEC = 840.0               # Require >=14 min true elapsed span before reporting non-zero slope
    VELOCITY_WINDOW_SEC = 3600.0                # 60-minute monotonic OLS window (eliminates refill-dip noise)
    VELOCITY_MAX_SAMPLES = 64                   # Ring buffer capacity covering 60-minute window
    ERV_ETA_L_DEFAULT = 0.55                    # Fallback ERV latent recovery effectiveness when gradient <= 1.5 g/kg
    ERV_ETA_L_MIN = 0.35                        # Lower clamp on live ERV latent effectiveness (enthalpy/ERV core)
    ERV_ETA_L_MAX = 0.70                        # Upper clamp on live ERV latent effectiveness (enthalpy/ERV core)
    ERV_ETA_L_MIN_GRAD_GR_LB = 10.5             # 1.5 g/kg * 7.0 gr/lb per g/kg minimum indoor-outdoor gradient

    def _restore_learning(self, restore=True):
        """Restore counted learning; never infer training from a positive rate."""
        self.learning_write_ready = False
        raw = self.get_state("input_text.hapsic_boiler_curve")
        if raw == "":
            self.learning_write_ready = True
            return
        if raw in (None, "unknown", "unavailable"):
            return
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                if len(data) != 4 or any(
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0 for value in data
                ):
                    raise ValueError("Invalid legacy learning array")
                # Preserve the original payload durably before any v2 overwrite.
                path = Path(self.args.get("learning_backup_path", "/config/hapsic-data/legacy-curve-v1.json"))
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with path.open("x", encoding="utf-8") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    directory = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                except FileExistsError:
                    pass
                if path.read_text() != raw:
                    raise ValueError("Legacy learning backup differs; refusing overwrite")
                # A prior directory-sync failure may have left a matching file.
                # Re-establish both durability barriers before authorizing overwrite.
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                # Historical rates have no trustworthy counts. Requalify them.
            elif isinstance(data, dict) and data.get("v") == 2:
                rates, counts = data["curve"], data["counts"]
                if len(rates) != 4 or len(counts) != 4:
                    raise ValueError("Expected four learning bins")
                for rate, count in zip(rates, counts):
                    if (isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate)
                            or type(count) is not int or not 0 <= count <= 0xffffffff
                            or (count == 0 and rate != 0) or (count > 0 and rate <= 0)):
                        raise ValueError("Invalid learning rate/count")
                if restore:
                    self.boiler_curve, self.boiler_curve_counts = list(rates), list(counts)
            else:
                raise ValueError("Unsupported learning record")
            self.learning_write_ready = True
        except (ValueError, TypeError, KeyError, OSError) as error:
            self.log(f"Learning restore/migration blocked: {error}", level="WARNING")

    def _checkpoint_learning(self):
        if not self.learning_write_ready:
            # A helper restored after AppDaemon startup must not permanently
            # disable checkpoints or discard the fresh in-memory observations.
            self._restore_learning(restore=False)
        if not self.learning_write_ready:
            return
        try:
            payload = json.dumps(dict(v=2, curve=self.boiler_curve, counts=self.boiler_curve_counts),
                                 separators=(",", ":"), allow_nan=False)
            limit = self.get_state("input_text.hapsic_boiler_curve", attribute="max")
            if not isinstance(limit, (int, float)) or not math.isfinite(limit) or not 1 <= limit <= 255:
                raise ValueError("Learning helper maximum length unavailable")
            if len(payload) > limit:
                raise ValueError("Learning checkpoint exceeds helper limit")
            self.call_service("input_number/set_value", entity_id="input_number.hapsic_chi_ema",
                              value=round(self.chi_ema, 3))
            self.call_service("input_text/set_value", entity_id="input_text.hapsic_boiler_curve", value=payload)
        except Exception as error:
            self.log(f"Learning checkpoint failed: {error}", level="WARNING")

    def _invalidate_current_diagnostics(self):
        self.chi_instant = 0.0
        self.chi_eligible = False
        self._last_measured_steam = 0.0
        self.calc_flux = math.nan
        self.calc_loss_vent = math.nan
        self.boil_status = "UNKNOWN" if self.fsm_state == "FAULT" else "COLD"
        if self.fsm_state == "FAULT":
            if hasattr(self, "_physics_rolling"):
                self._physics_rolling.clear()
            self._reset_observed_duty_factor()
            self._reset_refill_and_slope_state(clear_curve_recover=True)
            self._reset_adaptive_leakage_window(clear_persisted_partial=True)

    @staticmethod
    def _quantize_half_volt(volts):
        scaled = volts * 2.0
        q = math.floor(scaled + 0.5) if scaled >= 0.0 else -math.floor(-scaled + 0.5)
        return q / 2.0

    def _reset_refill_and_slope_state(self, clear_curve_recover=True):
        self.last_raw_duct_rh = math.nan
        self.raw_rh_unchanged_sec = 0.0
        self.refill_peak_rh = math.nan
        self.refill_min_rh = math.nan
        self.refill_freeze_ticks = 0
        self.refill_total_ticks = 0
        self.refill_deep_drain = False
        self.refill_rebound_grace_ticks = 0
        if clear_curve_recover:
            self._curve_refill_recover_sec = 0.0

    def _reset_adaptive_leakage_window(self, clear_persisted_partial=False):
        had_partial = getattr(self, "_leak_last_checkpoint_sec", 0.0) > 0.0
        self._leak_window_sec = 0.0
        self._leak_w_start = None
        self._leak_int_steam_kg = 0.0
        self._leak_int_vent_kg = 0.0
        self._leak_int_grad = 0.0
        self._leak_int_grad_wf = 0.0
        self._leak_last_checkpoint_sec = 0.0
        if clear_persisted_partial and had_partial:
            self._save_adaptive_leakage(include_partial=False)

    def _restore_adaptive_leakage(self):
        if not getattr(self, "adaptive_leakage_enabled", False):
            return
        try:
            record = self.leakage_store.load()
            if not isinstance(record, dict) or record.get("v") != self.ADAPTIVE_LEAKAGE_SCHEMA_VERSION:
                if isinstance(record, dict) and record.get("v") == 1:
                    self.log(
                        "Ignoring legacy v1 adaptive leakage checkpoint (unnormalized effective leakage); "
                        "recalibrating weather-normalized v2 baseline.",
                        level="INFO",
                    )
                return
            leak_m3h = float(record["leakage_m3_h"])
            ema_num = float(record["ema_num"])
            ema_grad = float(record["ema_grad"])
            windows = int(record.get("windows", 0))
            if (
                all(math.isfinite(x) for x in (leak_m3h, ema_num, ema_grad))
                and self.ADAPTIVE_LEAKAGE_MIN_M3H <= leak_m3h <= self.ADAPTIVE_LEAKAGE_MAX_M3H
                and ema_grad > 1e-6
                and windows >= 0
            ):
                self.leakage_m3_h = leak_m3h
                self.natural_infiltration_cfm = leak_m3h * 0.5886
                self.effective_leakage_m3_h = self._effective_leakage_m3_h()
                self.ema_leak_num = ema_num
                self.ema_leak_grad = ema_grad
                self.adaptive_leakage_windows = windows
                partial = record.get("partial")
                if isinstance(partial, dict):
                    saved_ts = float(partial["saved_ts"])
                    win_sec = float(partial["window_sec"])
                    w_start = float(partial["w_start"])
                    int_steam = float(partial["int_steam_kg"])
                    int_vent = float(partial["int_vent_kg"])
                    int_grad = float(partial["int_grad"])
                    age = time.time() - saved_ts
                    max_sec = self.ADAPTIVE_LEAKAGE_WINDOW_H * 3600.0
                    if (
                        all(math.isfinite(x) for x in (saved_ts, win_sec, w_start, int_steam, int_vent, int_grad))
                        and -60.0 <= age <= self.ADAPTIVE_LEAKAGE_PARTIAL_MAX_AGE_SEC
                        and 0.0 < win_sec < max_sec
                        and 0.0 < w_start < 0.1
                        and int_steam >= 0.0
                    ):
                        self._leak_window_sec = win_sec
                        self._leak_w_start = w_start
                        self._leak_int_steam_kg = int_steam
                        self._leak_int_vent_kg = int_vent
                        self._leak_int_grad = int_grad
                        raw_gwf = partial.get("int_grad_wf")
                        if raw_gwf is not None and not isinstance(raw_gwf, bool):
                            try:
                                gwf_val = float(raw_gwf)
                                self._leak_int_grad_wf = (
                                    gwf_val if math.isfinite(gwf_val) and gwf_val > 0.0 else int_grad
                                )
                            except (ValueError, TypeError):
                                self._leak_int_grad_wf = int_grad
                        else:
                            self._leak_int_grad_wf = int_grad
                        self._leak_last_checkpoint_sec = win_sec
        except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
            pass

    def _save_adaptive_leakage(self, include_partial=False):
        store = getattr(self, "leakage_store", None)
        if store is None:
            return
        payload = dict(
            v=self.ADAPTIVE_LEAKAGE_SCHEMA_VERSION,
            leakage_m3_h=round(self.leakage_m3_h, 3),
            ema_num=self.ema_leak_num,
            ema_grad=self.ema_leak_grad,
            windows=self.adaptive_leakage_windows,
        )
        if (
            include_partial
            and getattr(self, "_leak_window_sec", 0.0) > 0.0
            and getattr(self, "_leak_w_start", None) is not None
        ):
            payload["partial"] = dict(
                saved_ts=time.time(),
                window_sec=self._leak_window_sec,
                w_start=self._leak_w_start,
                int_steam_kg=self._leak_int_steam_kg,
                int_vent_kg=self._leak_int_vent_kg,
                int_grad=self._leak_int_grad,
                int_grad_wf=getattr(self, "_leak_int_grad_wf", self._leak_int_grad),
            )
        try:
            store.save(payload)
        except OSError as error:
            self.log(f"Adaptive leakage checkpoint failed: {error}", level="WARNING")

    def _read_wind_speed_mph(self):
        entity = getattr(self, "wind_weather_entity", "weather.kama")
        if not entity:
            return math.nan
        try:
            state = self.get_state(entity)
        except (TypeError, ValueError):
            return math.nan
        if self.is_invalid_state(state):
            return math.nan
        try:
            raw = self.get_state(entity, attribute="wind_speed")
        except (TypeError, ValueError):
            return math.nan
        if raw is None or isinstance(raw, bool):
            return math.nan
        try:
            speed = float(raw)
        except (ValueError, TypeError):
            return math.nan
        if not math.isfinite(speed) or speed < 0.0:
            return math.nan
        unit = ""
        try:
            raw_unit = self.get_state(entity, attribute="wind_speed_unit")
            if isinstance(raw_unit, str):
                unit = raw_unit.strip().lower()
        except (TypeError, ValueError):
            unit = ""
        if unit in ("", "mph", "mi/h"):
            pass
        elif unit in ("km/h", "kmh", "kph"):
            speed *= 0.621371
        elif unit in ("m/s", "mps"):
            speed *= 2.23694
        elif unit in ("kn", "kt", "kts", "knots"):
            speed *= 1.15078
        elif unit in ("ft/s", "fps"):
            speed *= 0.681818
        else:
            return math.nan
        if not math.isfinite(speed) or speed < 0.0 or speed > self.WIND_SPEED_MAX_VALID_MPH:
            return math.nan
        return speed

    @classmethod
    def _calc_wind_leakage_factor(cls, wind_mph, room_t_f, outdoor_t_f):
        if (
            not math.isfinite(wind_mph)
            or wind_mph < 0.0
            or wind_mph > cls.WIND_SPEED_MAX_VALID_MPH
            or not math.isfinite(room_t_f)
            or not math.isfinite(outdoor_t_f)
        ):
            return 1.0
        dt_f = min(150.0, abs(room_t_f - outdoor_t_f))
        ref = math.sqrt(
            cls.WIND_STACK_CS * cls.WIND_STACK_REF_DT_F
            + cls.WIND_STACK_CW * (cls.WIND_STACK_REF_WIND_MPH ** 2)
        )
        cur = math.sqrt(cls.WIND_STACK_CS * dt_f + cls.WIND_STACK_CW * (wind_mph ** 2))
        if ref <= 0.0:
            return 1.0
        return max(cls.WIND_FACTOR_MIN, min(cls.WIND_FACTOR_MAX, cur / ref))

    def _effective_leakage_m3_h(self):
        base_m3h = max(0.0, getattr(self, "natural_infiltration_cfm", 30.0) / 0.5886)
        if getattr(self, "adaptive_leakage_pinned", False):
            return base_m3h
        wind_mph = getattr(self, "wind_speed_mph", math.nan)
        if not math.isfinite(wind_mph) or wind_mph < 0.0 or base_m3h <= 0.0:
            return base_m3h
        factor = getattr(self, "leakage_wind_factor", 1.0)
        if not math.isfinite(factor) or factor <= 0.0:
            factor = 1.0
        max_eff = self.ADAPTIVE_LEAKAGE_MAX_M3H * self.WIND_FACTOR_MAX
        return max(self.ADAPTIVE_LEAKAGE_MIN_M3H, min(max_eff, base_m3h * factor))

    def _effective_infiltration_cfm(self):
        return self._effective_leakage_m3_h() * 0.5886

    def _expected_steam_at_voltage(self, voltage):
        if not math.isfinite(voltage) or voltage < 3.5:
            return 0.0
        trained = [
            (self.BOILER_CURVE_BANDS[i][1], float(self.boiler_curve[i]))
            for i in range(self.BOILER_CURVE_BINS)
            if (
                i < len(self.boiler_curve_counts)
                and i < len(self.boiler_curve)
                and self.boiler_curve_counts[i] >= self.BOILER_CURVE_MIN_SAMPLES
                and math.isfinite(self.boiler_curve[i])
                and self.boiler_curve[i] > 0.0
            )
        ]
        if not trained:
            cap = self.get_effective_max_capacity()
            return max(0.0, (voltage / 10.0) * cap) if math.isfinite(cap) else 0.0
        v_clamped = min(9.5, float(voltage))
        if v_clamped <= trained[0][0]:
            return max(0.0, (v_clamped / trained[0][0]) * trained[0][1])
        for idx in range(1, len(trained)):
            v_hi, r_hi = trained[idx]
            if v_clamped <= v_hi:
                v_lo, r_lo = trained[idx - 1]
                frac = (v_clamped - v_lo) / (v_hi - v_lo)
                return max(0.0, r_lo + frac * (r_hi - r_lo))
        v_last, r_last = trained[-1]
        scaled = r_last * (v_clamped / v_last)
        eff_cap = self.get_effective_max_capacity()
        nameplate = float(getattr(self, "MAX_CAPACITY", 0.0))
        max_cap = max(
            nameplate if math.isfinite(nameplate) else 0.0,
            eff_cap if math.isfinite(eff_cap) else 0.0,
        )
        if max_cap > 0.0:
            scaled = min(scaled, max_cap)
        return max(0.0, scaled)

    def _reset_observed_duty_factor(self):
        if hasattr(self, "_duty_ratios"):
            self._duty_ratios.clear()
        self._duty_idle_ticks = 0
        self._duty_last_volts = 0.0
        self._duty_zero_ticks = 0
        self._duty_reheat_settle_sec = 0.0
        self.effective_duty_factor = self.SUSTAINED_DUTY_FACTOR

    def _update_observed_duty_factor(self):
        """Track rolling 60-minute voltage-normalized canister duty factor during active demand.
        Compares live measured steam against expected delivery at the current commanded voltage
        so legitimate 78% duct-RH step-downs stay at 1.0 while canister refill dips reduce duty."""
        if not hasattr(self, "_duty_ratios"):
            self._duty_ratios = deque(maxlen=self.DUTY_OBS_WINDOW_TICKS)
        if not hasattr(self, "_duty_idle_ticks"):
            self._duty_idle_ticks = 0

        if self.fsm_state == "FAULT":
            self._reset_observed_duty_factor()
            return

        volts = float(getattr(self, "steam_voltage", 0.0))
        if not math.isfinite(volts) or volts < 0.0:
            volts = 0.0
        last_volts = float(getattr(self, "_duty_last_volts", 0.0))
        if volts < 3.5:
            self._duty_zero_ticks = int(getattr(self, "_duty_zero_ticks", 0)) + 1
            self._duty_reheat_settle_sec = 0.0
        elif last_volts < 3.5:
            paused_ticks = max(
                int(getattr(self, "_duty_zero_ticks", 0)),
                int(getattr(self, "zero_volt_ticks", 0)),
            )
            if paused_ticks >= self.DUTY_REHEAT_PAUSE_TICKS:
                self._duty_reheat_settle_sec = self.DUTY_REHEAT_SETTLE_SEC
            self._duty_zero_ticks = 0
        self._duty_last_volts = volts

        dt_s = float(getattr(self, "dt", 5.0))
        if not math.isfinite(dt_s) or dt_s <= 0.0 or dt_s > 120.0:
            dt_s = 5.0

        rec = getattr(self, "recovery", None)
        recovery_normal = rec is None or getattr(rec, "state", "NORMAL") == "NORMAL"
        demanding = (
            self.fsm_state in ("ACTIVE_CRUISE", "ACTIVE_TURBO")
            and recovery_normal
            and bool(getattr(self, "boil_achieved", False))
            and not bool(getattr(self, "stasis_active", False))
            and not bool(getattr(self, "duct_temp_fallback_active", False))
            and math.isfinite(getattr(self, "supply_flow", math.nan))
            and self.supply_flow >= 20.0
            and math.isfinite(getattr(self, "steam_voltage", math.nan))
            and self.steam_voltage >= 3.5
            and math.isfinite(getattr(self, "room_dp", math.nan))
            and math.isfinite(getattr(self, "target_room_dp", math.nan))
            and self.room_dp < (self.target_room_dp - 0.5)
        )
        if volts >= 3.5 and getattr(self, "_duty_reheat_settle_sec", 0.0) > 0.0:
            self._duty_reheat_settle_sec = max(0.0, self._duty_reheat_settle_sec - dt_s)
            if not demanding:
                if self.fsm_state in ("STANDBY", "HYGIENIC_PURGE"):
                    self._duty_idle_ticks += 1
                    if self._duty_idle_ticks >= self.DUTY_IDLE_RESET_TICKS:
                        self._reset_observed_duty_factor()
                return
            self._duty_idle_ticks = 0
            return

        if not demanding:
            if self.fsm_state in ("STANDBY", "HYGIENIC_PURGE"):
                self._duty_idle_ticks += 1
                if self._duty_idle_ticks >= self.DUTY_IDLE_RESET_TICKS:
                    self._reset_observed_duty_factor()
            return

        self._duty_idle_ticks = 0
        max_cap_lb_h = float(getattr(self, "MAX_CAPACITY", 0.0))
        theo_grains = ((volts / 10.0) * max_cap_lb_h) * (7000.0 / 60.0)
        if not math.isfinite(theo_grains) or theo_grains <= 100.0:
            return
        expected = self._expected_steam_at_voltage(self.steam_voltage)
        if not math.isfinite(expected) or expected < 0.5:
            return
        meas = float(getattr(self, "_last_measured_steam", 0.0))
        if not math.isfinite(meas) or meas < 0.0:
            meas = 0.0
        ratio = max(0.0, min(1.0, meas / expected))
        self._duty_ratios.append(ratio)
        if len(self._duty_ratios) >= self.DUTY_OBS_MIN_TICKS:
            avg_ratio = sum(self._duty_ratios) / len(self._duty_ratios)
            self.effective_duty_factor = max(
                self.DUTY_OBS_MIN_FACTOR,
                min(self.SUSTAINED_DUTY_FACTOR, avg_ratio),
            )
        else:
            self.effective_duty_factor = self.SUSTAINED_DUTY_FACTOR

    def _record_velocity_sample(self, room_dp, now_sec=None):
        """Record timestamped (monotonic_sec, room_dp) at >=60s intervals into a 60-min window."""
        if not math.isfinite(room_dp):
            return
        if not hasattr(self, "_room_dp_vel_samples"):
            self._room_dp_vel_samples = deque(maxlen=self.VELOCITY_MAX_SAMPLES)
        ts = float(time.monotonic() if now_sec is None else now_sec)
        if not math.isfinite(ts):
            return
        if self._room_dp_vel_samples and ts < self._room_dp_vel_samples[-1][0]:
            self._room_dp_vel_samples.clear()
        cutoff = ts - self.VELOCITY_WINDOW_SEC
        while self._room_dp_vel_samples and self._room_dp_vel_samples[0][0] < cutoff:
            self._room_dp_vel_samples.popleft()
        if (
            not self._room_dp_vel_samples
            or (ts - self._room_dp_vel_samples[-1][0]) >= self.VELOCITY_SAMPLE_INTERVAL_SEC - 1e-6
        ):
            self._room_dp_vel_samples.append((ts, float(room_dp)))

    def calc_structure_velocity(self):
        """Return timestamped 60-minute OLS slope in degF/hr (0.0 until >=15 samples & >=14 min span)."""
        samples = getattr(self, "_room_dp_vel_samples", None)
        if not samples or len(samples) < self.VELOCITY_MIN_SAMPLES:
            return 0.0
        t0 = samples[0][0]
        span = samples[-1][0] - t0
        if span < self.VELOCITY_MIN_SPAN_SEC:
            return 0.0
        n = len(samples)
        sum_x = 0.0
        sum_x2 = 0.0
        sum_y = 0.0
        sum_xy = 0.0
        for ts, y in samples:
            x = (ts - t0) / 60.0
            sum_x += x
            sum_x2 += x * x
            sum_y += y
            sum_xy += x * y
        denom = n * sum_x2 - sum_x * sum_x
        if denom <= 1e-9:
            return 0.0
        return ((n * sum_xy - sum_x * sum_y) / denom) * 60.0

    def _adaptive_leakage_steam_lb_h(self):
        """Return actual physical steam entering the duct (never phantom preheat/nameplate)."""
        if self.steam_voltage <= 0.0:
            return 0.0
        if self.boil_achieved and not self.stasis_active and self._last_measured_steam > 0.0:
            return self._last_measured_steam
        if not all(math.isfinite(v) for v in (self.duct_w, self.supply_w, self.supply_flow)) or self.supply_flow <= 0:
            return math.nan
        dry_air_mass_lbs_hr = (self.supply_flow * 0.5886) * 60.0 * self.RHO
        return max(0.0, (self.duct_w - self.supply_w) * dry_air_mass_lbs_hr / 7000.0)

    def _update_adaptive_leakage(self):
        """Self-calibrate envelope infiltration over 2-hour mass-balance windows."""
        if not getattr(self, "adaptive_leakage_enabled", False):
            return
        now_ts = time.time()
        last_ts = getattr(self, "_leak_last_ts", None)
        dt = getattr(self, "dt", 0.0)
        if self.fsm_state != "FAULT" and (
            (math.isfinite(dt) and dt <= 0.0)
            or (last_ts is not None and math.isfinite(last_ts) and math.isfinite(now_ts) and now_ts < last_ts)
        ):
            self._leak_last_ts = now_ts
            return
        self._leak_last_ts = now_ts
        steam_lb_h = self._adaptive_leakage_steam_lb_h()
        if (
            self.fsm_state == "FAULT"
            or not math.isfinite(dt)
            or dt <= 0.0
            or dt > 120.0
            or getattr(self, "supply_flow", 0.0) < 20.0
            or getattr(self, "bypass_state", 0.0) > 5.0
            or not all(
                math.isfinite(v)
                for v in (self.room_w, self.supply_w, self.outdoor_w, steam_lb_h)
            )
        ):
            self._reset_adaptive_leakage_window(clear_persisted_partial=True)
            return

        w_room = self.room_w / 7000.0
        w_supply = self.supply_w / 7000.0
        w_outdoor = self.outdoor_w / 7000.0
        if self._leak_w_start is None:
            self._leak_w_start = w_room

        elapsed_h = dt / 3600.0
        self._leak_int_steam_kg += (steam_lb_h * 0.45359237) * elapsed_h
        self._leak_int_vent_kg += (
            self.ADAPTIVE_LEAKAGE_RHO_SI * self.supply_flow * (w_room - w_supply)
        ) * elapsed_h
        grad_step = self.ADAPTIVE_LEAKAGE_RHO_SI * (w_room - w_outdoor)
        self._leak_int_grad += grad_step * elapsed_h
        cur_wf = getattr(self, "leakage_wind_factor", 1.0)
        if not math.isfinite(cur_wf) or cur_wf <= 0.0:
            cur_wf = 1.0
        self._leak_int_grad_wf = getattr(self, "_leak_int_grad_wf", 0.0) + (grad_step * cur_wf) * elapsed_h
        self._leak_window_sec += dt

        if self._leak_window_sec < (self.ADAPTIVE_LEAKAGE_WINDOW_H * 3600.0) - 0.01:
            if (
                self._leak_window_sec - getattr(self, "_leak_last_checkpoint_sec", 0.0)
                >= self.ADAPTIVE_LEAKAGE_PARTIAL_CHECKPOINT_SEC
            ):
                self._leak_last_checkpoint_sec = self._leak_window_sec
                self._save_adaptive_leakage(include_partial=True)
            return

        window_h = self._leak_window_sec / 3600.0
        dw = w_room - self._leak_w_start
        d_store_kg = (
            self.ADAPTIVE_LEAKAGE_VOLUME_M3
            * self.ADAPTIVE_LEAKAGE_RHO_SI
            * self.ADAPTIVE_LEAKAGE_U_EFF
            * dw
        )
        leak_kg = self._leak_int_steam_kg - self._leak_int_vent_kg - d_store_kg
        mean_steam = self._leak_int_steam_kg / window_h
        mean_grad = self._leak_int_grad / window_h
        int_gwf = getattr(self, "_leak_int_grad_wf", 0.0)
        mean_grad_wf = (int_gwf / window_h) if (math.isfinite(int_gwf) and window_h > 0.0) else math.nan

        if (
            math.isfinite(leak_kg)
            and math.isfinite(mean_steam)
            and math.isfinite(mean_grad)
            and math.isfinite(mean_grad_wf)
            and mean_steam >= self.ADAPTIVE_LEAKAGE_MIN_STEAM_KG_H
            and mean_grad >= self.ADAPTIVE_LEAKAGE_MIN_GRAD
            and mean_grad_wf >= (self.ADAPTIVE_LEAKAGE_MIN_GRAD * self.WIND_FACTOR_MIN)
        ):
            denom_gwf = int_gwf
            raw_q_base = leak_kg / denom_gwf
            q_win = max(
                self.ADAPTIVE_LEAKAGE_WIN_CLIP_LO,
                min(self.ADAPTIVE_LEAKAGE_WIN_CLIP_HI, raw_q_base),
            )
            alpha_steady = min(1.0, window_h / self.ADAPTIVE_LEAKAGE_TAU_H)
            alpha = max(alpha_steady, 1.0 / (self.adaptive_leakage_windows + 4))
            self.ema_leak_num = (1.0 - alpha) * self.ema_leak_num + alpha * (q_win * mean_grad)
            self.ema_leak_grad = (1.0 - alpha) * self.ema_leak_grad + alpha * mean_grad
            if self.ema_leak_grad > 1e-6:
                est_m3h = max(
                    self.ADAPTIVE_LEAKAGE_MIN_M3H,
                    min(self.ADAPTIVE_LEAKAGE_MAX_M3H, self.ema_leak_num / self.ema_leak_grad),
                )
                self.leakage_m3_h = est_m3h
                self.natural_infiltration_cfm = est_m3h * 0.5886
                self.adaptive_leakage_windows += 1
                self._save_adaptive_leakage(include_partial=False)
        elif getattr(self, "_leak_last_checkpoint_sec", 0.0) > 0.0:
            self._save_adaptive_leakage(include_partial=False)

        self._reset_adaptive_leakage_window()
        self._leak_w_start = w_room

    def initialize(self):
        if not hasattr(self, "_output_lock"):
            self._output_lock = threading.RLock()
        with self._output_lock:
            self._initialize_locked()

    def _initialize_locked(self):
        if not hasattr(self, "output_commands"):
            self.output_commands = OutputCommandTracker(time.monotonic)
            self._output_results = queue.SimpleQueue()
        elif self.output_commands.pending_on:
            self.output_commands.uncertain = True
        self._initialization_failed = False
        self._park_before_starting_control({})

    def _park_before_starting_control(self, kwargs):
        off = self.request_output_off()
        parked = self.park_ventilation()
        if not (off and parked):
            self.run_in(self._park_before_starting_control, 5)
            return
        try:
            self._initialize_state()
        except Exception as error:
            self._initialization_failed = True
            self.trigger_fault(f"Initialization failed ({type(error).__name__})")
        finally:
            self.run_every(self.master_tick, "now", 5)

    def _initialize_state(self):
        """
        HAPSIC 2.19.1
        Includes:
        1. Absolute Dew Point Setpoint Paradigm.
        2. Real-time Building Physics Mass Balance (1380 CFM50 / 17.0 N-Factor).
        3. 60-Minute Monotonic OLS Window for Structure Velocity.
        4. Loop A Feasibility Clamp & Loop B Sliding Safety Ceiling.
        5. Smart V_FF Cold-Start Jump & Derivative Boil-Detect Release.
        6. State-Based Asymmetric Batch Manager (Fast Down / Slow Up).
        7. [v2.2.4] Paradox Resolved: Loop A evaluates raw User Target.
        8. [v2.2.4] Thermodynamic Memory & 10.0V Ignition Strike.
        9. [v2.2.4] Bumpless Handoff Prime & Universal Directional Freezing.
        10. [v2.3.0] Native Notification Blueprints Integration Support.
        """
        # --- 2.1 Environmental Constants ---
        self.P_ATM = 88.6               # kPa (Hardcoded for stability)
        self.RHO = 0.065                # lbs/ft^3

        try:
            self.MAX_CAPACITY = float(self.get_state("input_number.humidifier_max_capacity"))
        except (ValueError, TypeError):
            self.MAX_CAPACITY = 4.61    # Fallback default from learned boiler curve peak

        self.MAX_DUCT_DP = 60.0         # °F
        self.MAX_VOLTAGE = 10.0         # V

        # --- State & Memory ---
        self.fsm_state = "STANDBY"
        self.steam_voltage = 0.0
        self.integrator_a = 0.0
        self.integrator_b = 0.0
        self.last_tick_ts = time.time()
        self._recorded_last_tick_ts = self.last_tick_ts
        self.last_mono_ts = time.monotonic()
        self.startup_ts = time.time()
        self._room_dp_vel_samples = deque(maxlen=self.VELOCITY_MAX_SAMPLES)
        self.duct_dp_buffer = []        # 60-second rolling ring-buffer

        # --- 2.2 Signal Conditioning Memory (EMA) ---
        self.ema_alpha = 0.1
        self.ema_sensors = {
            "round_room": {"t": None, "rh": None},
            "kitchen": {"t": None, "rh": None},
            "element": {"t": None, "rh": None}
        }
        # Duct Plume Filter
        self.duct_ema_t = None
        self.duct_ema_rh = None

        # --- Operational Variables ---
        self.target_duct_dp = 0.0
        self.room_dp = 0.0
        self.target_room_dp = 0.0
        self.room_temp_avg = 0.0
        self.room_rh_avg = 0.0
        self.outdoor_dp = 0.0
        self.outdoor_w = 0.0
        self.room_w = 0.0
        self.supply_t = 0.0
        self.supply_rh = 0.0
        self.supply_w = 0.0
        self.supply_dp = 0.0
        self.duct_dp = 0.0
        self.duct_w = 0.0
        self.bypass_state = 0.0
        self.last_valid_room_dp_time = 0
        self.last_valid_supply_w_time = 0
        self.last_valid_outdoor_time = 0
        self.last_valid_duct_time = 0
        self.last_valid_flow_time = 0
        self.shelly_offline_since = 0
        self.sensor_value_cache = {}
        self.pending_fault_reason = None
        self.duct_temp_fallback_active = False
        self.duct_rh_cached = False

        self.purge_ticks = 0
        self.turbo_wait_ticks = 0
        self.tick_counter = 0
        self.last_brightness = -1
        self.last_output_dispatch_mono = None
        self.turbo_lockout_ticks = 0
        self.fault_clear_ticks = 0
        self.fault_reason = "NONE"
        self.clogged_filter_ticks = 0

        # --- Batch Manager & Thermodynamic Memory ---
        self.stasis_active = False
        self.stasis_timer = 0
        self.stasis_voltage = 9.5
        self.duct_derivative = 0.0
        self.upward_rate_ticks = 0
        self.downward_rate_ticks = 0
        self.boil_achieved = False
        self.zero_volt_ticks = 0
        self.ever_fired = False
        self._boot_steaming_checked = False
        self._warm_boot_pending = False
        self.last_raw_duct_rh = math.nan
        self.raw_rh_unchanged_sec = 0.0
        self.refill_peak_rh = math.nan
        self.refill_min_rh = math.nan
        self.refill_freeze_ticks = 0
        self.refill_total_ticks = 0
        self.refill_deep_drain = False
        self.refill_rebound_grace_ticks = 0
        self.anti_cycle_run_ticks = 0
        self.anti_cycle_braked = False
        self.startup_pulse_lb_h = 0.0
        self.startup_screen_blocked = False
        self._curve_last_bin = -1
        self._curve_bin_dwell_sec = 0.0
        self._curve_settle_required_sec = 0.0
        self._curve_refill_recover_sec = 0.0

        # --- Built-in Low(290) <-> Medium(355) <-> High(547) Mass-Balance Fan Optimizer ---
        cfg = self.args if isinstance(getattr(self, "args", None), dict) else {}
        self.fan_optimizer_enabled = bool(cfg.get("fan_optimizer", True))
        self.fan_low_m3h = float(cfg.get("fan_low_m3h", 290.0))
        self.fan_medium_m3h = float(cfg.get("fan_medium_m3h", 355.0))
        self.fan_high_m3h = float(cfg.get("fan_high_m3h", 547.0))
        self.fan_high_enabled = bool(cfg.get("fan_high_enabled", True))
        self.fan_optimizer_margin_lb_h = float(cfg.get("fan_optimizer_margin_lb_h", 0.15))
        self.fan_optimizer_dwell_ticks = int(cfg.get("fan_optimizer_dwell_ticks", 180))  # 15 min @ 5s
        self.fan_optimizer_last_switch_ticks = -self.fan_optimizer_dwell_ticks
        self.fan_low_brake_cap_lb_h = -1.0
        self.fan_medium_brake_cap_lb_h = -1.0
        self.fan_ignition_settle_until_ticks = -1
        self.fan_optimizer_recommended = "Medium"
        self.fan_net_low_lb_h = 0.0
        self.fan_net_medium_lb_h = 0.0
        self.fan_net_high_lb_h = 0.0
        self.fan_low_cap_lb_h = 0.0
        self.fan_medium_cap_lb_h = 0.0
        self.fan_optimizer_owned_high = False
        self.fan_optimizer_pre_high_speed = "Medium"
        self.fan_optimizer_reason = "UNINITIALIZED"
        self._fan_handback_retry_ticks = 0
        self._fan_handback_last_retry_tick = None
        self._pending_auto_ventilation_on = False
        # Empirically calibrated net envelope infiltration (51 m3/h = 30 CFM prior), self-calibrating over 2h windows.
        self.adaptive_leakage_pinned = "natural_infiltration_cfm" in cfg
        self.adaptive_leakage_enabled = (not self.adaptive_leakage_pinned) and bool(cfg.get("adaptive_leakage", True))
        self.natural_infiltration_cfm = float(cfg.get("natural_infiltration_cfm", self.ADAPTIVE_LEAKAGE_DEFAULT_CFM))
        self.leakage_m3_h = self.natural_infiltration_cfm / 0.5886
        self.wind_weather_entity = cfg.get("wind_weather_entity", "weather.kama")
        self.wind_speed_mph = math.nan
        self.leakage_wind_factor = 1.0
        self.effective_leakage_m3_h = self.leakage_m3_h
        self.effective_duty_factor = self.SUSTAINED_DUTY_FACTOR
        self._duty_ratios = deque(maxlen=self.DUTY_OBS_WINDOW_TICKS)
        self._duty_idle_ticks = 0
        self._duty_last_volts = 0.0
        self._duty_zero_ticks = 0
        self._duty_reheat_settle_sec = 0.0
        self._leak_last_ts = None
        self.ema_leak_grad = self.ADAPTIVE_LEAKAGE_PRIOR_GRAD
        self.ema_leak_num = self.leakage_m3_h * self.ema_leak_grad
        self.adaptive_leakage_windows = 0
        self._reset_adaptive_leakage_window()
        self.leakage_store = DiagnosticStore(cfg.get(
            "leakage_path", "/config/hapsic-data/envelope-leakage-v1.json"))
        self._restore_adaptive_leakage()
        self._physics_rolling = deque(maxlen=self.PHYSICS_ROLLING_TICKS)

        # --- SCADA & Diagnostics Memory ---
        self.active_cruise_ticks = 0
        self.calc_steam_mass = 0.0
        self.calc_effective_steam = 0.0
        self.calc_loss_vent = 0.0
        self.calc_loss_infil = 0.0
        self.calc_flux = 0.0
        self.max_achievable_dp = 0.0
        self.is_target_infeasible = False
        self._last_boiler_max_lb_h = math.nan
        self._last_duct_cap_78_lb_h = math.nan
        self.eco_auto_target_enabled = bool(cfg.get("eco_auto_target_enabled", False))
        self.effective_target_dp = 0.0
        self.eco_target_active = False
        self.eco_target_reason = "NONE"
        self.eco_target_last_transition = "NONE"
        self.eco_target_prev_dp = None
        self.eco_infeasible_ticks = 0
        self.eco_feasible_ticks = 0
        self.chi_instant = 0.0

        # --- Economy Advisory (observe-only; never changes target) ---
        self.economy_negative_streak_sec = 0.0
        self.economy_severe_streak_sec = 0.0
        self.economy_recovery_streak_sec = 0.0
        self.economy_advisory_active = False
        self.economy_advisory_severe = False
        self.economy_steaming_active = False
        self.economy_useful_demand = False
        self.economy_passive_import_lbs_hr = 0.0
        self.economy_passive_export_lbs_hr = 0.0
        self.economy_passive_import_candidate = False
        self.economy_advisory_reason = "CLEAR"
        self.economy_advisory_target_delta = 0.0

        # Restore CHI EMA from persistent storage
        try:
            stored_chi = float(self.get_state("input_number.hapsic_chi_ema"))
            self.chi_ema = stored_chi if math.isfinite(stored_chi) and 0 <= stored_chi <= 2 else 1.0
        except (ValueError, TypeError):
            self.chi_ema = 1.0

        self.chi_alpha = 0.00006

        # --- Online Boiler Characterization Curve ---
        # Each stores EMA of measured steam delivery in lbs/hr
        self.BOILER_CURVE_BINS = len(self.BOILER_CURVE_BANDS)
        self.BOILER_CURVE_MIN_SAMPLES = 50  # Gate: don't use until 50 data points
        self.boiler_curve_alpha = 0.002   # ~6 min half-life at 5s ticks
        self.boiler_curve_counts = [0] * self.BOILER_CURVE_BINS
        self.boiler_curve = [0.0] * self.BOILER_CURVE_BINS

        self.recovery_store = DiagnosticStore(getattr(self, "args", {}).get(
            "recovery_path", "/config/hapsic-data/duct-recovery-v1.json"))
        self.recovery_error = False
        try:
            record = self.recovery_store.load()
            mode = record["state"]
            # An interrupted trial has no known outcome.
            self.recovery = DuctRecovery("AIRFLOW_HOLD" if mode in ("MINIMUM_FIRE", "LIMITED_FIRE") else mode,
                                         record["reference"], time.monotonic())
        except FileNotFoundError:
            self.recovery = DuctRecovery()
        except (ValueError, TypeError, KeyError, OSError) as error:
            self.recovery = DuctRecovery("DRYING", now=time.monotonic())
            self.recovery_error = True
            self.log(f"Duct recovery checkpoint unreadable: {error}", level="ERROR")
        self.recovery_reports = {}
        self.shadow_flow_samples = deque(maxlen=13)
        self.recovery_saved = (self.recovery.state, self.recovery.reference)
        self.recovery_demand = self.recovery_firing = False
        self._restore_learning()
        self._invalidate_current_diagnostics()

        # --- 3. RESTART HANDLING (Safety Park) ---
        self.safe_log("HAPSIC 2.19.1 startup park requested. Physical shutdown is unverified.")

    def safe_log(self, message, level="INFO"):
        try:
            self.log(message, level=level)
        except Exception:
            # Logging must never prevent an actuator shutdown or its next retry.
            pass

    def dispatch_output(self, brightness):
        with self._output_lock:
            self._dispatch_output_locked(brightness)

    def _dispatch_output_locked(self, brightness):
        # The installed HA light service has no command-correlated device receipt.
        if brightness:
            self.call_service("light/turn_on", entity_id=self.SHELLY_LIGHT_ENTITY, brightness=brightness)
        else:
            self.call_service("light/turn_off", entity_id=self.SHELLY_LIGHT_ENTITY)

    def reconcile_output(self):
        """Transport-specific extension point for devices with qualified receipts."""

    def request_output_off(self):
        with self._output_lock:
            return self._request_output_off()

    def _request_output_off(self):
        self.steam_voltage = 0.0
        try:
            self.dispatch_output(0)
        except Exception as error:
            self._off_dispatch_failed = True
            self.safe_log(f"OFF dispatch failed ({type(error).__name__}); retry required", level="ERROR")
            return False
        self._off_dispatch_failed = False
        self.last_brightness = 0
        self.last_output_dispatch_mono = None
        return True

    def park_ventilation(self):
        parked = True
        for service, entity in (
            ("button/press", "button.zehnder_comfoair_q_a4cb9c_boost_off"),
            ("switch/turn_on", "switch.zehnder_comfoair_q_a4cb9c_auto_ventilation"),
        ):
            try:
                self.call_service(service, entity_id=entity)
            except Exception as error:
                parked = False
                self.safe_log(f"Ventilation park failed ({type(error).__name__})", level="ERROR")
        return parked

    # =========================================================================
    # 2.3 EQUATION 4 (MAGNUS-TETENS) & REVERSE
    # =========================================================================

    def calc_psychrometrics(self, temp_f, rh):
        if temp_f is None or rh is None: return None, None
        if (not all(math.isfinite(value) for value in (temp_f, rh, self.P_ATM))
                or not 0 <= rh <= 100 or self.P_ATM <= 0):
            return None, None

        temp_c = (temp_f - 32) * (5/9)
        if temp_c <= -243.04:
            return None, None
        es = 0.61121 * math.exp((17.625 * temp_c) / (temp_c + 243.04))
        ea = es * (rh / 100.0)
        if not math.isfinite(ea) or ea >= self.P_ATM:
            return None, None

        if ea <= 0.001:
            dp_f = -40.0
        else:
            alpha = math.log(ea / 0.61121)
            if 17.625 - alpha == 0:
                return None, None
            dp_c = (243.04 * alpha) / (17.625 - alpha)
            dp_f = (dp_c * 9/5) + 32

        w = 0.62198 * (ea / (self.P_ATM - ea)) * 7000.0
        if not math.isfinite(dp_f) or not math.isfinite(w) or w < 0:
            return None, None
        return dp_f, w

    def calc_dp_from_w(self, w_grains):
        if w_grains <= 0: return -40.0

        k = w_grains / 4353.86
        ea = (k * self.P_ATM) / (1.0 + k)

        if ea <= 0.001: return -40.0

        alpha = math.log(ea / 0.61121)
        dp_c = (243.04 * alpha) / (17.625 - alpha)
        return (dp_c * 9/5) + 32

    def get_saturation_vapor_pressure(self, temp_c):
        return 0.61121 * math.exp((17.625 * temp_c) / (temp_c + 243.04))

    # =========================================================================
    # 2. HAL & THERMODYNAMICS
    # =========================================================================

    def update_ema(self, key, raw_t, raw_rh):
        try:
            val_t = float(raw_t)
            val_rh = float(raw_rh)
        except (ValueError, TypeError):
            return None, None

        current = self.ema_sensors[key]
        if current["t"] is None:
            current["t"] = val_t
            current["rh"] = val_rh
        else:
            current["t"] = (self.ema_alpha * val_t) + ((1 - self.ema_alpha) * current["t"])
            current["rh"] = (self.ema_alpha * val_rh) + ((1 - self.ema_alpha) * current["rh"])
        return current["t"], current["rh"]

    @staticmethod
    def is_invalid_state(value):
        if value is None:
            return True
        return str(value).strip().lower() in {"unavailable", "unknown", "none", ""}

    @staticmethod
    def parse_sensor_float(value):
        if isinstance(value, bool) or HapsicController.is_invalid_state(value):
            return None
        try:
            parsed = float(value)
        except (ValueError, TypeError):
            return None
        return parsed if math.isfinite(parsed) else None

    def cached_sensor_float(self, entity_id, now_time, *, humidity=False):
        raw_value = self.get_state(entity_id)
        parsed = self.parse_sensor_float(raw_value)
        if humidity and parsed is not None and not 0 <= parsed <= 100:
            # A fresh impossible RH value is not missing data. Never hide it
            # behind a previous valid sample or admit it to a smoothing filter.
            raise ValueError("Relative humidity outside 0..100 percent")
        cache = self.sensor_value_cache.setdefault(
            entity_id,
            {"value": None, "last_valid": 0.0, "missing_since": 0.0},
        )

        if parsed is not None:
            cache["value"] = parsed
            cache["last_valid"] = now_time
            cache["missing_since"] = 0.0
            return parsed, raw_value, False

        if cache["missing_since"] == 0.0:
            cache["missing_since"] = now_time

        last_valid_age = now_time - cache["last_valid"] if cache["last_valid"] > 0.0 else math.inf
        if cache["value"] is not None and last_valid_age < self.SENSOR_LOSS_GRACE_SECONDS:
            return cache["value"], raw_value, True

        return None, raw_value, False

    def check_shelly_availability(self, now_time):
        control_dependencies = {
            self.SHELLY_LIGHT_ENTITY: self.get_state(self.SHELLY_LIGHT_ENTITY),
        }
        duct_rh_dependencies = {}
        self.shelly_high_limit = False
        for entity_id in (self.SHELLY_DUCT_RH_ENTITY, self.HAPSIC_DUCT_RH_ENTITY):
            value, raw_state, from_cache = self.cached_sensor_float(entity_id, now_time, humidity=True)
            if entity_id == self.SHELLY_DUCT_RH_ENTITY and value is not None and value >= 88:
                self.shelly_high_limit = True
            if value is None:
                cache = self.sensor_value_cache[entity_id]
                loss_age = now_time - cache["missing_since"]
                if loss_age < self.SENSOR_LOSS_GRACE_SECONDS:
                    self.log(
                        f"HAL ALERT: {entity_id} unavailable for {loss_age:.0f}s "
                        f"({raw_state!r}). Waiting for recovery.",
                        level="WARNING",
                    )
                else:
                    duct_rh_dependencies[entity_id] = raw_state
            elif from_cache:
                self.log(
                    f"HAL ALERT: {entity_id} unavailable ({raw_state!r}); "
                    f"using cached value for up to {self.SENSOR_LOSS_GRACE_SECONDS:.0f}s.",
                    level="WARNING",
                )
        control_offline = {
            entity_id: state
            for entity_id, state in control_dependencies.items()
            if self.is_invalid_state(state)
        }
        duct_rh_offline = {
            entity_id: state
            for entity_id, state in duct_rh_dependencies.items()
            if self.is_invalid_state(state)
        }
        offline = {**control_offline, **duct_rh_offline}

        if not offline:
            if self.shelly_offline_since != 0:
                # Force an immediate watchdog keepalive after recovering from a transient blip.
                self.last_output_dispatch_mono = None
            self.shelly_offline_since = 0
            self.pending_fault_reason = None
            return True

        if duct_rh_offline:
            offline_detail = ", ".join(
                f"{entity_id}={state!r}" for entity_id, state in duct_rh_offline.items()
            )
            self.pending_fault_reason = "Duct RH Sensor Failure"
            self.log(
                f"HAL CRITICAL: Duct RH dependency unavailable ({offline_detail}).",
                level="ERROR",
            )
            return False

        if self.shelly_offline_since == 0:
            self.shelly_offline_since = now_time

        offline_age = now_time - self.shelly_offline_since
        offline_detail = ", ".join(
            f"{entity_id}={state!r}" for entity_id, state in offline.items()
        )
        if offline_age < self.SHELLY_OFFLINE_FAULT_SECONDS:
            self.log(
                f"HAL ALERT: Shelly dependency offline for {offline_age:.0f}s "
                f"({offline_detail}). Waiting for recovery.",
                level="WARNING",
            )
            return True

        self.pending_fault_reason = "Shelly Offline"
        self.log(
            f"HAL CRITICAL: Shelly dependency offline for {offline_age:.0f}s "
            f"({offline_detail}).",
            level="ERROR",
        )
        return False

    def read_and_validate_sensors(self):
        self.forecast_inputs_current = False
        try:
            now_time = time.time()

            def safe_sensor(entity_id, *, humidity=False):
                return self.cached_sensor_float(entity_id, now_time, humidity=humidity)

            def safe_parse(t_entity, rh_entity):
                parsed_t, raw_t, cached_t = safe_sensor(t_entity)
                parsed_rh, raw_rh, cached_rh = safe_sensor(rh_entity, humidity=True)
                if parsed_t is None or parsed_rh is None:
                    return None, None, raw_t, raw_rh, cached_t or cached_rh
                return parsed_t, parsed_rh, raw_t, raw_rh, cached_t or cached_rh

            # --- Inside Conditions (Primary: House HA, Fallback: Extract CAN, Cache 30m) ---
            h_t_entity = "sensor.hapsic_room_average_temp"
            h_rh_entity = "sensor.hapsic_room_average_rh"
            e_t_entity = "sensor.hapsic_cleansed_inside_temp"
            e_rh_entity = "sensor.hapsic_cleansed_inside_rh"
            h_t = self.get_state(h_t_entity)
            h_rh = self.get_state(h_rh_entity)
            e_t = self.get_state(e_t_entity)
            e_rh = self.get_state(e_rh_entity)
            fallback_rh = self.parse_sensor_float(e_rh)
            if fallback_rh is not None and not 0 <= fallback_rh <= 100:
                return False
            self.log(
                f"HAL DEBUG: room_avg_t={h_t!r}, room_avg_rh={h_rh!r}, "
                f"extract_t={e_t!r}, extract_rh={e_rh!r}",
                level="DEBUG",
            )

            effective_room_t, effective_room_rh, _, _, room_cached = safe_parse(h_t_entity, h_rh_entity)
            if effective_room_t is None:
                self.log("HAL DEBUG: Primary room sensors invalid, falling back to extract CAN.", level="DEBUG")
                effective_room_t, effective_room_rh, _, _, room_cached = safe_parse(e_t_entity, e_rh_entity)

            if effective_room_t is not None and not math.isnan(effective_room_t):
                if room_cached:
                    self.log("HAL ALERT: Inside sensor loss debounced with cached value.", level="WARNING")
                dp, mixing_ratio = self.calc_psychrometrics(effective_room_t, effective_room_rh)
                if dp is None:
                    return False
                self.room_dp, self.room_w = dp, mixing_ratio
                self.room_temp_avg = effective_room_t
                self.room_rh_avg = effective_room_rh
                self.last_valid_room_dp_time = now_time
            else:
                cache_age = now_time - self.last_valid_room_dp_time
                if self.last_valid_room_dp_time > 0 and cache_age < 1800:
                    self.log(
                        f"HAL ALERT: Inside sensors offline (h_t={h_t!r}, "
                        f"h_rh={h_rh!r}, e_t={e_t!r}, e_rh={e_rh!r}). "
                        f"Using cached DP {self.room_dp:.1f}F",
                        level="WARNING",
                    )
                else:
                    self.log(
                        f"HAL CRITICAL: Inside sensors failed (h_t={h_t!r}, "
                        f"h_rh={h_rh!r}, e_t={e_t!r}, e_rh={e_rh!r}) "
                        f"and cache expired (>30m).",
                        level="ERROR",
                    )
                    return False

            # Configuration must be independently valid before any division.
            target_entity = "input_number.target_dew_point"
            max_cap_entity = "input_number.humidifier_max_capacity"
            cfg_target = self.parse_sensor_float(self.get_state(target_entity))
            cfg_max_cap = self.parse_sensor_float(self.get_state(max_cap_entity))
            if cfg_target is None or cfg_target > 104 or cfg_max_cap is None or cfg_max_cap <= 0:
                self.pending_fault_reason = "Invalid target or nameplate capacity"
                return False
            self.target_room_dp = cfg_target
            self.MAX_CAPACITY = cfg_max_cap

            # --- Outdoor Data (with safe fallback + 30m cache) ---
            out_t_entity = "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_temperature"
            out_rh_entity = "sensor.zehnder_comfoair_q_a4cb9c_outdoor_air_humidity"
            effective_out_t, effective_out_rh, raw_out_t, raw_out_rh, out_cached = safe_parse(
                out_t_entity,
                out_rh_entity,
            )

            if effective_out_t is not None and not math.isnan(effective_out_t):
                if out_cached:
                    self.log("HAL ALERT: Outdoor sensor loss debounced with cached value.", level="WARNING")
                dp, mixing_ratio = self.calc_psychrometrics(effective_out_t, effective_out_rh)
                if dp is None:
                    return False
                self.outdoor_dp, self.outdoor_w = dp, mixing_ratio
                self.outdoor_t = effective_out_t
                self.last_valid_outdoor_time = now_time
            else:
                cache_age = now_time - self.last_valid_outdoor_time
                if self.last_valid_outdoor_time > 0 and cache_age < 1800:
                    self.log(
                        f"HAL ALERT: Outdoor sensors offline "
                        f"(t={raw_out_t!r}, rh={raw_out_rh!r}). "
                        f"Using cached DP {self.outdoor_dp:.1f}F",
                        level="WARNING",
                    )
                else:
                    self.log(
                        f"HAL CRITICAL: Outdoor sensors failed "
                        f"(t={raw_out_t!r}, rh={raw_out_rh!r}) "
                        f"and cache expired.",
                        level="ERROR",
                    )
                    return False

            # --- Supply / Pre-Steam (CLEANSED) ---
            s_t_entity = "sensor.hapsic_cleansed_supply_temp"
            s_rh_entity = "sensor.hapsic_cleansed_supply_rh"

            effective_sup_t, effective_sup_rh, s_t, s_rh, sup_cached = safe_parse(s_t_entity, s_rh_entity)

            if effective_sup_t is not None and not math.isnan(effective_sup_t):
                if sup_cached:
                    self.log("HAL ALERT: Supply sensor loss debounced with cached value.", level="WARNING")
                self.supply_t = effective_sup_t
                self.supply_rh = effective_sup_rh
                dp, mixing_ratio = self.calc_psychrometrics(self.supply_t, self.supply_rh)
                if dp is None:
                    return False
                self.supply_dp, self.supply_w = dp, mixing_ratio
                self.last_valid_supply_w_time = now_time
            else:
                cache_age = now_time - self.last_valid_supply_w_time
                if self.last_valid_supply_w_time > 0 and cache_age < 1800:
                    self.log(
                        f"HAL ALERT: Supply sensors offline "
                        f"(t={s_t!r}, rh={s_rh!r}). "
                        f"Using cached W {self.supply_w:.1f}",
                        level="WARNING",
                    )
                else:
                    self.log(
                        f"HAL CRITICAL: Supply sensors failed "
                        f"(t={s_t!r}, rh={s_rh!r}) and cache expired.",
                        level="ERROR",
                    )
                    return False

            # --- Post-Steam (Duct) with EMA Filter (with safe fallback + 30m cache) ---
            effective_duct_t, raw_duct_t_str, duct_t_cached = safe_sensor(self.HAPSIC_DUCT_TEMP_ENTITY)
            effective_duct_rh, raw_duct_rh_str, duct_rh_cached = safe_sensor(self.HAPSIC_DUCT_RH_ENTITY, humidity=True)
            self.duct_rh_cached = bool(duct_rh_cached)

            if effective_duct_rh is None:
                self.pending_fault_reason = "Duct RH Sensor Failure"
                self.log(
                    f"HAL CRITICAL: Duct RH sensor failed "
                    f"(t={raw_duct_t_str!r}, rh={raw_duct_rh_str!r}).",
                    level="ERROR",
                )
                return False
            if duct_rh_cached:
                self.log("HAL ALERT: Duct RH sensor loss debounced with cached value.", level="WARNING")

            if effective_duct_t is None:
                fallback_candidates = [
                    getattr(self, "duct_t", None),
                    self.duct_ema_t,
                    self.supply_t,
                    self.room_temp_avg,
                    70.0,
                ]
                effective_duct_t = max(
                    value
                    for value in fallback_candidates
                    if value is not None and not math.isnan(value)
                )
                self.duct_temp_fallback_active = True
                self.log(
                    f"HAL ALERT: Duct temp unavailable (t={raw_duct_t_str!r}); "
                    f"using conservative fallback {effective_duct_t:.1f}F with RH {effective_duct_rh:.1f}%.",
                    level="WARNING",
                )
            else:
                self.duct_temp_fallback_active = False
                if duct_t_cached:
                    self.log("HAL ALERT: Duct temp sensor loss debounced with cached value.", level="WARNING")

            if effective_duct_t is not None and not math.isnan(effective_duct_t):
                if self.calc_psychrometrics(effective_duct_t, effective_duct_rh)[0] is None:
                    return False
                self.raw_duct_rh = effective_duct_rh

                duct_alpha = 0.2
                if self.duct_temp_fallback_active:
                    self.duct_ema_t = max(self.duct_ema_t or effective_duct_t, effective_duct_t)
                    if self.duct_ema_rh is None:
                        self.duct_ema_rh = effective_duct_rh
                    else:
                        self.duct_ema_rh = (duct_alpha * effective_duct_rh) + ((1 - duct_alpha) * self.duct_ema_rh)
                    self.duct_t = effective_duct_t
                else:
                    if self.duct_ema_t is None:
                        self.duct_ema_t = effective_duct_t
                        self.duct_ema_rh = effective_duct_rh
                    else:
                        self.duct_ema_t = (duct_alpha * effective_duct_t) + ((1 - duct_alpha) * self.duct_ema_t)
                        self.duct_ema_rh = (duct_alpha * effective_duct_rh) + ((1 - duct_alpha) * self.duct_ema_rh)
                    self.duct_t = self.duct_ema_t

                self.duct_rh = self.duct_ema_rh
                dp, mixing_ratio = self.calc_psychrometrics(self.duct_t, self.duct_rh)
                if dp is None:
                    return False
                self.duct_dp, self.duct_w = dp, mixing_ratio
                self.last_valid_duct_time = now_time
            else:
                cache_age = now_time - self.last_valid_duct_time
                if self.last_valid_duct_time > 0 and cache_age < 1800:
                    self.log(
                        f"HAL ALERT: Duct sensors offline "
                        f"(t={raw_duct_t_str!r}, rh={raw_duct_rh_str!r}). "
                        f"Using cached DP {self.duct_dp:.1f}F",
                        level="WARNING",
                    )
                else:
                    self.log(
                        f"HAL CRITICAL: Duct sensors failed "
                        f"(t={raw_duct_t_str!r}, rh={raw_duct_rh_str!r}) "
                        f"and cache expired.",
                        level="ERROR",
                    )
                    return False

            # Each critical value stands alone; no group or 30-minute fallback.
            eff_sf, _, flow_cached = safe_sensor("sensor.hapsic_supply_flow")
            eff_ef, _, _ = safe_sensor("sensor.hapsic_extract_flow")
            eff_bp, _, _ = safe_sensor("sensor.zehnder_comfoair_q_a4cb9c_bypass_state")
            if eff_sf is not None:
                self.supply_flow = eff_sf
            if eff_ef is not None:
                self.exhaust_flow = eff_ef
            if eff_bp is not None:
                self.bypass_state = eff_bp
            if eff_sf is not None and eff_sf < 20:
                self.pending_fault_reason = "Zero Flow"
                return False
            if eff_bp is not None and (eff_bp < 0 or eff_bp > 5):
                self.pending_fault_reason = "Unsafe Economizer Bypass"
                return False
            if eff_sf is None or eff_ef is None or eff_bp is None or eff_ef < 0:
                self.pending_fault_reason = "Flow or bypass sensor unavailable"
                return False

            # --- 2.4 Mass Balance & Feasibility Horizon Engine ---
            self.wind_speed_mph = self._read_wind_speed_mph()
            if getattr(self, "adaptive_leakage_pinned", False):
                self.leakage_wind_factor = 1.0
            else:
                self.leakage_wind_factor = self._calc_wind_leakage_factor(
                    self.wind_speed_mph,
                    getattr(self, "room_temp_avg", math.nan),
                    getattr(self, "outdoor_t", math.nan),
                )
            self.effective_leakage_m3_h = self._effective_leakage_m3_h()
            cfm_nat = self.effective_leakage_m3_h * 0.5886
            vent_mass_factor = ((self.supply_flow * 0.5886) * 60 * self.RHO) / 7000.0
            infil_mass_factor = (cfm_nat * 60 * self.RHO) / 7000.0
            total_mass_factor = vent_mass_factor + infil_mass_factor
            duty_factor = getattr(self, "effective_duty_factor", self.SUSTAINED_DUTY_FACTOR)
            if not math.isfinite(duty_factor) or duty_factor <= 0.0:
                duty_factor = self.SUSTAINED_DUTY_FACTOR

            if total_mass_factor > 0:
                # Estimate live ERV latent recovery effectiveness (eta_l) so steady-state equilibrium
                # is solved directly from exogenous outdoor_w and stays invariant to room_w drift in STANDBY.
                if (
                    math.isfinite(self.room_w)
                    and math.isfinite(self.outdoor_w)
                    and math.isfinite(self.supply_w)
                    and (self.room_w - self.outdoor_w) > self.ERV_ETA_L_MIN_GRAD_GR_LB
                ):
                    eta_l = max(
                        self.ERV_ETA_L_MIN,
                        min(self.ERV_ETA_L_MAX, (self.supply_w - self.outdoor_w) / (self.room_w - self.outdoor_w)),
                    )
                else:
                    eta_l = self.ERV_ETA_L_DEFAULT

                eff_loss_factor = vent_mass_factor * (1.0 - eta_l) + infil_mass_factor
                boiler_max = self.get_effective_max_capacity()
                sustained_boiler = boiler_max * duty_factor
                max_room_w = self.outdoor_w + (sustained_boiler / eff_loss_factor)

                duct_cap_78 = math.nan
                if math.isfinite(self.supply_t):
                    duct_t_est = self.supply_t + 1.5
                    if self.duct_ema_t is not None and math.isfinite(self.duct_ema_t):
                        duct_t_est = max(self.duct_ema_t, duct_t_est)
                    w_78 = self.calc_psychrometrics(duct_t_est, 78.0)[1]
                    if w_78 is not None and math.isfinite(w_78):
                        # Closed-form steady-state equilibrium under 78%-RH duct cap at sustained duty D
                        duct_denom = (
                            vent_mass_factor * (1.0 - (1.0 - duty_factor) * eta_l)
                            + infil_mass_factor
                        )
                        max_room_w_duct = self.outdoor_w + (
                            duty_factor * vent_mass_factor * max(0.0, w_78 - self.outdoor_w)
                        ) / duct_denom
                        duct_cap_78 = (
                            eff_loss_factor * max(0.0, max_room_w_duct - self.outdoor_w)
                        ) / duty_factor
                        max_room_w = min(max_room_w, max_room_w_duct)

                self._last_boiler_max_lb_h = boiler_max
                self._last_duct_cap_78_lb_h = duct_cap_78
                self.max_achievable_dp = self.calc_dp_from_w(max_room_w)
            else:
                self._last_boiler_max_lb_h = math.nan
                self._last_duct_cap_78_lb_h = math.nan
                self.max_achievable_dp = self.supply_dp

            # Evaluated strictly for Telemetry & Windup protection
            # Hysteresis: SET at +1.0°F, CLEAR at -0.5°F (deadband prevents chatter)
            if self.target_room_dp > (self.max_achievable_dp + 1.0):
                self.is_target_infeasible = True
            elif self.target_room_dp < (self.max_achievable_dp - 0.5):
                self.is_target_infeasible = False
            if not getattr(self, "eco_target_active", False):
                self.effective_target_dp = self.target_room_dp

            # The control loop can debounce missing values. Reusing those
            # cached readings would invent new intervals of steam delivery.
            self.forecast_inputs_current = not (
                room_cached or out_cached or sup_cached or duct_t_cached or duct_rh_cached or flow_cached
                or effective_room_t is None or effective_out_t is None or effective_sup_t is None
                or self.duct_temp_fallback_active
            )
            return True

        except (ValueError, TypeError) as e:
            tb_lines = traceback.format_exc().splitlines()
            relevant_tb = " | ".join(tb_lines[-4:])
            self.log(
                f"HAL ALERT: Critical Sensor Read Failed. "
                f"Type: {type(e).__name__}, Error: {e} "
                f"| Traceback: {relevant_tb}",
                level="ERROR",
            )
            return False

    # =========================================================================
    # 3. MASTER SCHEDULER
    # =========================================================================

    def _recovery_observation(self, entity, now):
        try:
            meta = self.get_state(entity, attribute="all")
        except Exception:
            # Missing report metadata inhibits recovery even when an old scalar is still readable.
            return math.nan, math.nan
        if isinstance(meta, dict):
            try:
                value = float(meta["state"])
                if entity == self.SAMPLED_DUCT_RH_ENTITY:
                    stamp = source_timestamp((meta.get("attributes") or {}).get("sampled_at"))
                    if not 0 <= value <= 100:
                        return math.nan, math.nan
                else:
                    stamp = source_timestamp(meta.get("last_reported") or meta["last_updated"])
                age = time.time() - stamp
                if 0 <= age <= 30 and math.isfinite(value):
                    saved = self.recovery_reports.get(entity)
                    if saved is None or stamp != saved[0]:
                        saved = (stamp, now - age)
                        self.recovery_reports[entity] = saved
                    if 0 <= now - saved[1] <= 30:
                        return value, saved[1]
            except (ValueError, KeyError, TypeError, OverflowError):
                pass
        return math.nan, math.nan

    def _apply_recovery(self, enabled):
        guard = self.recovery
        now = time.monotonic()
        rh = getattr(self, "raw_duct_rh", math.nan)
        flow = getattr(self, "supply_flow", math.nan)
        report = math.nan
        raw, rh_time = self._recovery_observation(self.SAMPLED_DUCT_RH_ENTITY, now)
        if math.isfinite(raw):
            rh = max(raw, rh) if rh >= 88 else raw
        # A dry sampled or cleansed reading must never mask the raw hardware trip.
        if getattr(self, "shelly_high_limit", False):
            rh = 88.0
        if guard.state != "NORMAL" or rh >= 88:
            live_flow, flow_time = self._recovery_observation("sensor.hapsic_supply_flow", now)
            if math.isfinite(live_flow):
                flow = live_flow
            if math.isfinite(rh_time) and math.isfinite(flow_time):
                report = min(rh_time, flow_time)
        previous, previous_flow = guard.state, guard.reference
        ceiling = 9.5 - (getattr(self, "duct_rh", math.nan) - 82) * 1.6
        recovery_demand = self.recovery_demand
        if (
            getattr(self, "ever_fired", False)
            and not self.recovery_firing
            and recovery_demand
            and guard.state in ("DRYING", "AIRFLOW_HOLD", "RETRY_BACKOFF")
            and guard.remaining <= 0
            and self._startup_plume_saturates()
        ):
            recovery_demand = False
            self.startup_screen_blocked = True
        elif guard.state != "NORMAL":
            self.startup_screen_blocked = False
        guard.step(now, rh, flow, report, enabled, recovery_demand, ceiling, self.recovery_firing)
        guarded = previous != "NORMAL" or guard.state != "NORMAL"
        if guarded:
            self.stasis_active = False
            self.stasis_timer = self.upward_rate_ticks = self.downward_rate_ticks = 0
            self.steam_voltage = guard.cap if enabled and recovery_demand else 0.0
        key = (guard.state, guard.reference)
        if key != self.recovery_saved and not self.recovery_error:
            # De-energize before synchronous checkpoint I/O on a trip.
            if guard.cap == 0:
                self.request_output_off()
            try:
                self.recovery_store.save(dict(state=key[0], reference=key[1]))
                self.recovery_saved = key
            except OSError as error:
                if guard.state == "NORMAL":
                    self.recovery = guard = DuctRecovery("AIRFLOW_HOLD", previous_flow, now)
                guard.cap = self.steam_voltage = 0.0
                guard.reason = "CHECKPOINT_FAILED"
                self.log(f"Duct recovery checkpoint failed: {error}", level="ERROR")
        if self.recovery_error:
            guard.cap = self.steam_voltage = 0.0
            guard.reason = "CHECKPOINT_UNREADABLE"

    def master_tick(self, kwargs):
        with self._output_lock:
            self.reconcile_output()
            if self._initialization_failed or self._off_dispatch_failed:
                self.request_output_off()
                return
            if self.output_commands.uncertain:
                self.trigger_fault("Output command delivery uncertain; manual re-arm required")
                return
            self._guarded_control_tick(kwargs)

    def _guarded_control_tick(self, kwargs):
        if self._initialization_failed or self._off_dispatch_failed:
            self.request_output_off()
            return
        try:
            self._control_tick(kwargs)
        except Exception as error:
            self.trigger_fault(f"Control exception ({type(error).__name__})")

    def _control_tick(self, kwargs):
        self.recovery_demand = False
        self.recovery_firing = self.steam_voltage >= 3.5
        self._invalidate_current_diagnostics()
        now = time.time()
        now_mono = time.monotonic()
        wall_dt = now - self.last_tick_ts
        prev_recorded_ts = getattr(self, "_recorded_last_tick_ts", self.last_tick_ts)
        last_mono = getattr(self, "last_mono_ts", None)
        mono_dt = (now_mono - last_mono) if (last_mono is not None and math.isfinite(last_mono)) else wall_dt
        if self.last_tick_ts != prev_recorded_ts and mono_dt < 0.5:
            watchdog_dt = wall_dt
        else:
            watchdog_dt = mono_dt
        self.dt = wall_dt
        self.last_tick_ts = now
        self._recorded_last_tick_ts = now
        self.last_mono_ts = now_mono

        # Deadman Watchdog Interlock
        if watchdog_dt > 120.0 and self.tick_counter > 0:
            self.trigger_fault(f"Deadman Watchdog: Telemetry Stale > 120s ({watchdog_dt:.1f}s)")
            self.publish_telemetry()
            return

        if not math.isfinite(self.dt) or self.dt <= 0.0 or self.dt > 10.0:
            self.dt = 5.0

        self.tick_counter += 1
        if self.turbo_lockout_ticks > 0: self.turbo_lockout_ticks -= 1

        if not self.check_shelly_availability(now):
            self.trigger_fault(self.pending_fault_reason or "Shelly Offline")
            self.publish_telemetry()
            return

        valid_sensors = self.read_and_validate_sensors()
        if not valid_sensors:
            self._reset_adaptive_leakage_window()
            startup_age = now - self.startup_ts
            if startup_age < 90.0:
                self.request_output_off()
                self._apply_recovery(False)
                self.stasis_active = False
                if self.fsm_state != "FAULT":
                    self.fsm_state = "STANDBY"
                self.log(
                    f"HAL: Sensors not ready ({startup_age:.0f}s "
                    f"since startup). Waiting in STANDBY.",
                    level="WARNING",
                )
                self.publish_telemetry()
                return
            self.trigger_fault(self.pending_fault_reason or "Sensor Failure")
            self.publish_telemetry()
            return

        if not getattr(self, "_boot_steaming_checked", False):
            self._boot_steaming_checked = True
            rec_state = getattr(getattr(self, "recovery", None), "state", "NORMAL")
            boot_ceiling = max(0.0, 9.5 - ((self.duct_rh - 82.0) * 1.6))
            if (
                rec_state == "NORMAL"
                and boot_ceiling >= 3.5
                and not getattr(self, "ever_fired", False)
                and not getattr(self, "boil_achieved", False)
                and self._duct_is_already_steaming()
            ):
                self.boil_achieved = True
                self.ever_fired = True
                self._warm_boot_pending = True

        self._record_velocity_sample(self.room_dp)

        # 60-Second Duct EMA Rolling Buffer for Boil-Detect Derivative
        self.duct_dp_buffer.append(self.duct_dp)
        if len(self.duct_dp_buffer) > 13:
            self.duct_dp_buffer.pop(0)

        if len(self.duct_dp_buffer) >= 13:
            self.duct_derivative = self.duct_dp - self.duct_dp_buffer[0]
        else:
            self.duct_derivative = 0.0

        # Thermodynamic Memory Tracking (15-Minute Cooldown)
        if self.steam_voltage == 0.0:
            self.zero_volt_ticks += 1
        else:
            self.zero_volt_ticks = 0

        if self.zero_volt_ticks >= 180:
            self.boil_achieved = False
            self._warm_boot_pending = False

        # --- PRIORITY 0 INTERLOCKS ---
        if self.supply_flow < 20.0:
            self.trigger_fault(f"Zero Flow ({self.supply_flow} m3/h)")
            self.publish_telemetry()
            return

        imbalance = self.exhaust_flow - self.supply_flow
        if imbalance > 50.0:
            self.clogged_filter_ticks += 1
            if self.clogged_filter_ticks > 2880:
                 self.trigger_fault("CLOGGED FILTER (Requires Reboot)")
                 self.publish_telemetry()
                 return
            self.trigger_fault(f"Defrost Active (Delta: {imbalance:.1f})")
            self.publish_telemetry()
            return
        else:
            if self.fault_reason != "CLOGGED FILTER (Requires Reboot)":
                self.clogged_filter_ticks = 0

        if self.bypass_state > 5.0:
            self.trigger_fault(f"Economizer Bypass Active ({self.bypass_state}%)")
            self.publish_telemetry()
            return

        self._update_eco_target()
        self.evaluate_fsm()

        if self.tick_counter % 12 == 0:
            self.execute_loop_a()

        if self.fsm_state in ["ACTIVE_CRUISE", "ACTIVE_TURBO", "TURBO_PENDING"]:
            self.execute_loop_b()
        else:
            self.steam_voltage = 0.0
            self.stasis_active = False
            self.stasis_timer = 0
            self.upward_rate_ticks = 0
            self.downward_rate_ticks = 0
            self.startup_screen_blocked = False
            self.fan_low_brake_cap_lb_h = -1.0
            self.fan_medium_brake_cap_lb_h = -1.0
            if self.fsm_state == "FAULT" or self.zero_volt_ticks >= 180:
                self.boil_achieved = False
                self._warm_boot_pending = False
            self._reset_refill_and_slope_state(clear_curve_recover=True)

        self._apply_recovery(self.fsm_state in ("ACTIVE_CRUISE", "ACTIVE_TURBO", "TURBO_PENDING"))
        self._update_anti_cycle_state(self.recovery_firing)
        self._run_fan_optimizer()

        self.write_output()
        self.run_diagnostics()
        self._update_observed_duty_factor()
        self.update_economy_advisory()
        self.publish_telemetry()

        # --- HEARTBEAT ---
        if self.tick_counter % 2 == 0:
            self.log(
                f"[HEARTBEAT] FSM: {self.reported_state()} | Recovery: {self.recovery.reason} | "
                f"Room DP: {self.room_dp:.1f}F | "
                f"Target DP: {self.target_room_dp:.1f}F | "
                f"Duct DP: {self.duct_dp:.1f}F | "
                f"d(DuctDP)/dt: {self.duct_derivative:.2f}F/m | "
                f"Duct RH: {self.duct_rh:.1f}% | "
                f"Out: {self.steam_voltage:.1f}V | "
                f"EcoAdv: {self.economy_advisory_reason} "
                f"neg={self.economy_negative_streak_sec / 60.0:.0f}m "
                f"severe={self.economy_severe_streak_sec / 60.0:.0f}m "
                f"delta={self.economy_advisory_target_delta:.1f}F",
                level="INFO"
            )

    # =========================================================================
    # 5. FINITE STATE MACHINE
    # =========================================================================

    def _classify_eco_target_reason(self):
        boiler_max = getattr(self, "_last_boiler_max_lb_h", math.nan)
        duct_cap = getattr(self, "_last_duct_cap_78_lb_h", math.nan)
        duct_limited = (
            math.isfinite(duct_cap)
            and math.isfinite(boiler_max)
            and (duct_cap + 0.05) < boiler_max
        )
        leak_m3h = self._effective_leakage_m3_h()
        high_infil = math.isfinite(leak_m3h) and leak_m3h >= self.ECO_TARGET_HIGH_INFIL_M3H
        if duct_limited and high_infil:
            return "COLD_SUPPLY_AND_INFILTRATION"
        if duct_limited:
            return "COLD_SUPPLY_DUCT_CAP"
        if high_infil:
            return "HIGH_INFILTRATION"
        return "BOILER_CAPACITY"

    def _update_eco_target(self):
        """Transiently shed effective dew-point target during sustained infeasible conditions
        and automatically revert to the human's goal once conditions recover.
        Never mutates self.target_room_dp (the human's input_number goal).
        """
        if (
            not getattr(self, "eco_auto_target_enabled", False)
            or not math.isfinite(self.target_room_dp)
            or not math.isfinite(self.max_achievable_dp)
        ):
            if getattr(self, "eco_target_active", False):
                self.eco_target_prev_dp = self.effective_target_dp
                self.eco_target_active = False
                self.eco_target_last_transition = "DISABLED"
            self.effective_target_dp = self.target_room_dp
            self.eco_target_reason = "NONE"
            self.eco_infeasible_ticks = 0
            self.eco_feasible_ticks = 0
            return

        base_proposed = min(
            self.target_room_dp,
            round(
                max(
                    self.ECO_TARGET_FLOOR_F,
                    min(self.target_room_dp, self.max_achievable_dp - self.ECO_TARGET_MARGIN_F),
                ),
                1,
            ),
        )
        # Hard anti-dryout floor: never allow eco shedding to drop effective_target_dp below
        # room_dp + ECO_ANTI_DRYOUT_MARGIN_F (smoothly saturates at target_room_dp when satisfied).
        anti_dryout_floor = base_proposed
        if math.isfinite(self.room_dp):
            anti_dryout_floor = min(
                self.target_room_dp,
                round(min(self.target_room_dp, self.room_dp + self.ECO_ANTI_DRYOUT_MARGIN_F), 1),
            )
        proposed = max(base_proposed, anti_dryout_floor)

        # If the user manually lowers their goal to or below the active eco target, revert cleanly.
        if self.eco_target_active and self.target_room_dp <= self.effective_target_dp:
            self.eco_target_prev_dp = self.effective_target_dp
            self.eco_target_active = False
            self.effective_target_dp = self.target_room_dp
            self.eco_target_reason = "NONE"
            self.eco_target_last_transition = "REVERTED"
            self.eco_infeasible_ticks = 0
            self.eco_feasible_ticks = 0
            self.log(
                f"ECO TARGET REVERTED: User lowered goal to {self.target_room_dp:.1f}F "
                f"(was eco {self.eco_target_prev_dp:.1f}F).",
                level="INFO",
            )
            return

        if not self.eco_target_active:
            self.effective_target_dp = self.target_room_dp
            self.eco_target_reason = "NONE"
            self.eco_feasible_ticks = 0
            if self.is_target_infeasible and proposed < (self.target_room_dp - 0.1):
                self.eco_infeasible_ticks += 1
                if self.eco_infeasible_ticks >= self.ECO_TARGET_ENGAGE_TICKS:
                    self.eco_target_active = True
                    self.eco_target_prev_dp = self.target_room_dp
                    self.effective_target_dp = proposed
                    self.eco_target_reason = self._classify_eco_target_reason()
                    self.eco_target_last_transition = "REDUCED"
                    self.eco_infeasible_ticks = 0
                    self.eco_feasible_ticks = 0
                    self.log(
                        f"ECO TARGET ENGAGED: Goal {self.target_room_dp:.1f}F -> Eco {self.effective_target_dp:.1f}F "
                        f"(reason={self.eco_target_reason}, max_ach={self.max_achievable_dp:.1f}F).",
                        level="INFO",
                    )
            else:
                self.eco_infeasible_ticks = 0
            return

        # Currently active: check for sustained feasibility to auto-revert.
        self.eco_infeasible_ticks = 0
        if not self.is_target_infeasible:
            self.eco_feasible_ticks += 1
            if self.eco_feasible_ticks >= self.ECO_TARGET_REVERT_TICKS:
                self.eco_target_prev_dp = self.effective_target_dp
                self.eco_target_active = False
                self.effective_target_dp = self.target_room_dp
                self.eco_target_reason = "NONE"
                self.eco_target_last_transition = "REVERTED"
                self.eco_feasible_ticks = 0
                self.log(
                    f"ECO TARGET REVERTED: Restored human goal {self.target_room_dp:.1f}F "
                    f"(was eco {self.eco_target_prev_dp:.1f}F, max_ach={self.max_achievable_dp:.1f}F).",
                    level="INFO",
                )
                return
        else:
            self.eco_feasible_ticks = 0

        self.eco_target_reason = self._classify_eco_target_reason()
        anti_dryout_lift = math.isfinite(self.room_dp) and self.effective_target_dp < (anti_dryout_floor - 0.01)
        new_target = None
        if self.is_target_infeasible and abs(proposed - self.effective_target_dp) >= self.ECO_TARGET_STEP_HYSTERESIS_F:
            new_target = proposed
        elif anti_dryout_lift:
            # During revert debounce (not is_target_infeasible), lift only to anti_dryout_floor
            # so a small humidity bump cannot bypass the 5-minute revert debounce.
            new_target = proposed if self.is_target_infeasible else anti_dryout_floor

        if new_target is not None:
            if new_target >= (self.target_room_dp - 0.05):
                self.eco_target_prev_dp = self.effective_target_dp
                self.eco_target_active = False
                self.effective_target_dp = self.target_room_dp
                self.eco_target_reason = "NONE"
                self.eco_target_last_transition = "REVERTED"
                self.eco_infeasible_ticks = 0
                self.eco_feasible_ticks = 0
                self.log(
                    f"ECO TARGET REVERTED: Anti-dryout floor reached human goal {self.target_room_dp:.1f}F "
                    f"(was eco {self.eco_target_prev_dp:.1f}F).",
                    level="INFO",
                )
            else:
                self.effective_target_dp = new_target

    def evaluate_fsm(self):
        if self.fsm_state in ["ACTIVE_CRUISE", "ACTIVE_TURBO"]:
            self.active_cruise_ticks += 1
        else:
            self.active_cruise_ticks = 0

        if self.fsm_state == "FAULT":
            self.fault_clear_ticks += 1
            if self.fault_clear_ticks >= 12:
                self.log("FSM: Plant stable (60s). Auto-clearing FAULT -> STANDBY.", level="INFO")
                self.fsm_state = "STANDBY"
                self.fault_reason = "NONE"
                self.boil_achieved = False
            return

        active_target_dp = getattr(self, "effective_target_dp", self.target_room_dp)
        if not math.isfinite(active_target_dp) or active_target_dp <= 0.0:
            active_target_dp = self.target_room_dp

        if self.fsm_state == "STANDBY":
            if self.room_dp < (active_target_dp - 1.0):
                deficit = active_target_dp - self.room_dp
                self.log(f"FSM TRANSITION: STANDBY -> ACTIVE_CRUISE. Deficit {deficit:.2f}F", level="INFO")
                self.fsm_state = "ACTIVE_CRUISE"
                self._pending_auto_ventilation_on = False
                self._fan_handback_retry_ticks = 0
                self._fan_handback_last_retry_tick = None
                self.integrator_a = 0.0
                self.integrator_b = 0.0
                self.startup_screen_blocked = False
                self.fan_low_brake_cap_lb_h = -1.0
                self.fan_medium_brake_cap_lb_h = -1.0
                self.call_service("switch/turn_off", entity_id="switch.zehnder_comfoair_q_a4cb9c_auto_ventilation")
                self.call_service(
                    "select/select_option",
                    entity_id="select.zehnder_comfoair_q_a4cb9c_fan_speed",
                    option="Medium",
                )
                old_tick = self.tick_counter
                self.tick_counter = 1
                if hasattr(self, "fan_optimizer_last_switch_ticks"):
                    elapsed = max(0, old_tick - self.fan_optimizer_last_switch_ticks)
                    self.fan_optimizer_last_switch_ticks = self.tick_counter - elapsed
                if hasattr(self, "fan_ignition_settle_until_ticks"):
                    remaining_ign = self.fan_ignition_settle_until_ticks - old_tick
                    self.fan_ignition_settle_until_ticks = (
                        (self.tick_counter + remaining_ign) if remaining_ign > 0 else -1
                    )
                self.execute_loop_a()

        elif self.fsm_state == "ACTIVE_CRUISE":
            # Safety guardrail: HYGIENIC_PURGE always checks the human goal (never a shed eco target)
            # and never initiates a purge boost when outdoor air is wetter than room air (Swamp Trap).
            if self.room_dp >= (self.target_room_dp + 1.0) and self.outdoor_dp <= self.room_dp:
                self.log("FSM TRANSITION: ACTIVE_CRUISE -> HYGIENIC_PURGE.", level="INFO")
                self.fsm_state = "HYGIENIC_PURGE"
                self.purge_ticks = 0
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_15_min")
                return

            room_deficit = active_target_dp - self.room_dp

            # Target Met: Room DP at or above effective setpoint → coast to STANDBY
            if room_deficit <= 0.0:
                self.log(
                    f"FSM TRANSITION: ACTIVE_CRUISE -> STANDBY (Target Met: "
                    f"room={self.room_dp:.1f}F >= target={active_target_dp:.1f}F).",
                    level="INFO",
                )
                self.fsm_state = "STANDBY"
                self._enter_standby_with_fan_handback()
                return

            # Satisfaction Coasting: Nearly satisfied AND voltage already wound down
            if self.steam_voltage == 0.0 and room_deficit < 0.5:
                self.log("FSM TRANSITION: ACTIVE_CRUISE -> STANDBY (Satisfaction Coasting).", level="INFO")
                self.fsm_state = "STANDBY"
                self._enter_standby_with_fan_handback()
                return

            if (self.steam_voltage > 9.5 and
                self.duct_rh > 82.0 and
                room_deficit > 3.0 and
                self.turbo_lockout_ticks == 0):

                self.log("FSM TRANSITION: ACTIVE_CRUISE -> TURBO_PENDING.", level="INFO")
                self.fsm_state = "TURBO_PENDING"
                self.turbo_wait_ticks = 0
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_60_min")

        elif self.fsm_state == "TURBO_PENDING":
            self.turbo_wait_ticks += 1
            if self.supply_flow > 200.0:
                self.log(f"FSM TRANSITION: TURBO_PENDING -> ACTIVE_TURBO. Flow {self.supply_flow}", level="INFO")
                self.fsm_state = "ACTIVE_TURBO"
            elif self.turbo_wait_ticks > 12:
                self.log("FSM WARNING: Turbo Boost Failed. Lockout 30m.", level="WARNING")
                self.fsm_state = "ACTIVE_CRUISE"
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_off")
                self.turbo_lockout_ticks = 360

        elif self.fsm_state == "ACTIVE_TURBO":
            if (active_target_dp - self.room_dp) < 1.0:
                self.log("FSM TRANSITION: ACTIVE_TURBO -> ACTIVE_CRUISE.", level="INFO")
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_off")
                self.fsm_state = "ACTIVE_CRUISE"

        elif self.fsm_state == "HYGIENIC_PURGE":
            self.purge_ticks += 1
            if self.outdoor_dp > self.room_dp:
                self.log(f"FSM SAFETY: Outdoor air wet ({self.outdoor_dp:.1f}F). Aborting Purge.", level="WARNING")
                self.fsm_state = "STANDBY"
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_off")
                self._enter_standby_with_fan_handback()
                return

            room_deficit = self.target_room_dp - self.room_dp
            if self.purge_ticks >= 120 or room_deficit > 2.0:
                self.log("FSM TRANSITION: HYGIENIC_PURGE -> STANDBY.", level="INFO")
                self.fsm_state = "STANDBY"
                self.call_service("button/press", entity_id="button.zehnder_comfoair_q_a4cb9c_boost_off")
                self._enter_standby_with_fan_handback()

    def trigger_fault(self, reason):
        entering_fault = getattr(self, "fsm_state", None) != "FAULT"
        self.fsm_state = "FAULT"
        self.fault_reason = reason
        self.steam_voltage = 0.0
        self.integrator_a = 0.0
        self.integrator_b = 0.0
        self.fault_clear_ticks = 0
        self.stasis_active = False
        self.stasis_timer = 0
        self.boil_achieved = False
        self._warm_boot_pending = False
        self._pending_auto_ventilation_on = False
        self.upward_rate_ticks = 0
        self.downward_rate_ticks = 0
        self.startup_screen_blocked = False
        self.fan_low_brake_cap_lb_h = -1.0
        self.fan_medium_brake_cap_lb_h = -1.0
        self.request_output_off()
        self._reset_observed_duty_factor()
        self._reset_refill_and_slope_state(clear_curve_recover=True)
        self._release_owned_high("FAULT_HANDBACK")
        if hasattr(self, "recovery"):
            self._apply_recovery(False)
        if entering_fault:
            self.safe_log(f"FSM: FAULT TRIGGERED - {reason}", level="ERROR")
            self.park_ventilation()

    # =========================================================================
    # 6. PID LOOPS
    # =========================================================================

    def execute_loop_a(self):
        if self.fsm_state not in ["ACTIVE_CRUISE", "ACTIVE_TURBO", "TURBO_PENDING"]: return

        dt_factor = (self.dt * 12.0) / 60.0

        # Loop A tracks the transient eco effective target when active, otherwise the human goal.
        active_target_dp = getattr(self, "effective_target_dp", self.target_room_dp)
        if not math.isfinite(active_target_dp) or active_target_dp <= 0.0:
            active_target_dp = self.target_room_dp

        error = active_target_dp - self.room_dp
        Kp, Ki = 2.0, 0.1

        # Calculate ideal output prior to limits
        ideal_output = active_target_dp + (Kp * error) + (Ki * (self.integrator_a + (error * dt_factor)))

        min_clamp = max(30.0, self.supply_dp)
        max_clamp = self.MAX_DUCT_DP

        # Strict Directional Freezing (Physical Saturation & Hardware Clamps)
        # Freeze positive windup only when physically saturated (hardware max_clamp,
        # warmed-duct 78% RH cap, or max 9.5 V boiler output) — never freeze solely
        # because is_target_infeasible is True while the boiler/duct still has headroom.
        freeze_integrator = False

        duct_ema_t = getattr(self, "duct_ema_t", None)
        cap_dp_78 = None
        if duct_ema_t is not None and math.isfinite(duct_ema_t):
            cap_dp_78 = self.calc_psychrometrics(duct_ema_t, 78.0)[0]
        effective_upper = (
            min(max_clamp, cap_dp_78)
            if (cap_dp_78 is not None and math.isfinite(cap_dp_78))
            else max_clamp
        )
        physically_saturated_high = (
            ideal_output >= effective_upper
            or self.steam_voltage >= 9.5
        )

        if physically_saturated_high and error > 0:
            freeze_integrator = True
        elif ideal_output < min_clamp and error < 0:
            freeze_integrator = True

        if not freeze_integrator and self.recovery.state == "NORMAL":
            self.integrator_a += (error * dt_factor)

        output_dp = active_target_dp + (Kp * error) + (Ki * self.integrator_a)

        self.target_duct_dp = max(min_clamp, min(max_clamp, output_dp))

    def _startup_pulse_hardware_cap(self):
        """Physical hardware ceiling (lb/h) for startup plume bounds even when only lower curve bins are trained."""
        eff_cap = self.get_effective_max_capacity()
        nameplate = float(getattr(self, "MAX_CAPACITY", 0.0))
        caps = [v for v in (eff_cap, nameplate) if math.isfinite(v) and v > 0.0]
        return max(caps) if caps else 0.0

    def baseline_startup_pulse(self):
        """Calibrated 3.5 V startup plume baseline (lb/h) anchored to learned min-fire output."""
        min_fire = self.get_min_fire_steam_rate()
        hw_cap = self._startup_pulse_hardware_cap()
        raw_base = max(2.0, min_fire * 1.15)
        if hw_cap > 0.0:
            return min(hw_cap, raw_base)
        return raw_base

    def _is_settled_steaming_cruise(self):
        """Return True only when active, un-depressed steaming is physically confirmed in the duct."""
        if (
            not getattr(self, "boil_achieved", False)
            or getattr(self, "stasis_active", False)
            or self.steam_voltage < 3.5
            or getattr(self, "refill_freeze_ticks", 0) > 0
            or getattr(self, "refill_rebound_grace_ticks", 0) > 0
            or bool(getattr(self, "duct_temp_fallback_active", False))
        ):
            return False
        duct_rh = getattr(self, "duct_rh", math.nan)
        raw_rh = getattr(self, "raw_duct_rh", math.nan)
        eff_rh = (
            max(duct_rh, raw_rh)
            if (math.isfinite(duct_rh) and math.isfinite(raw_rh))
            else (raw_rh if math.isfinite(raw_rh) else duct_rh)
        )
        duct_deriv = getattr(self, "duct_derivative", math.nan)
        if not (math.isfinite(eff_rh) and eff_rh < 74.0 and math.isfinite(duct_deriv) and abs(duct_deriv) < 0.5):
            return False
        duct_w = getattr(self, "duct_w", math.nan)
        supply_w = getattr(self, "supply_w", math.nan)
        flow = getattr(self, "supply_flow", math.nan)
        if not (
            math.isfinite(duct_w)
            and math.isfinite(supply_w)
            and math.isfinite(flow)
            and flow >= 20.0
            and duct_w > supply_w
        ):
            return False
        live_lb_h = (1.041 / 0.45359237) * flow * (duct_w - supply_w) / 7000.0
        return live_lb_h >= 0.75 * self.get_min_fire_steam_rate()

    def _startup_plume_saturates_at(self, flow_m3h):
        """Return True if an unheated startup plume at flow_m3h would reach >=100% RH."""
        supply_t = getattr(self, "supply_t", math.nan)
        supply_w = getattr(self, "supply_w", math.nan)
        if not (math.isfinite(flow_m3h) and flow_m3h >= 20.0 and math.isfinite(supply_t) and math.isfinite(supply_w)):
            return False
        pulse = max(self.baseline_startup_pulse(), getattr(self, "startup_pulse_lb_h", 0.0))
        temp_c = (supply_t - 32.0) * 5.0 / 9.0 - 0.25
        sat_vp = self.get_saturation_vapor_pressure(temp_c)
        if sat_vp <= 0:
            return False
        w_kg_kg = supply_w / 7000.0 + pulse * 0.45359237 / (1.041 * flow_m3h)
        vapor_p = self.P_ATM * w_kg_kg / (0.62198 + w_kg_kg)
        return (100.0 * vapor_p / sat_vp) >= 100.0

    def _startup_plume_saturates(self):
        """Return True if an unheated startup plume at current inlet air would reach >=100% RH."""
        return self._startup_plume_saturates_at(getattr(self, "supply_flow", math.nan))

    def get_min_fire_steam_rate(self):
        """Return actual minimum continuous steam output (lb/h) at the 3.5 V floor."""
        counts = getattr(self, "boiler_curve_counts", None)
        curve = getattr(self, "boiler_curve", None)
        min_samples = getattr(self, "BOILER_CURVE_MIN_SAMPLES", 50)
        if counts and curve and counts[0] >= min_samples and curve[0] > 0:
            return float(curve[0])
        return 0.35 * float(getattr(self, "MAX_CAPACITY", 4.61))

    def _duct_is_already_steaming(self):
        """Return True when live duct psychrometrics confirm active boiling (e.g. after HA/AppDaemon reload)."""
        if getattr(self, "duct_temp_fallback_active", False):
            return False
        q_cur = getattr(self, "supply_flow", math.nan)
        duct_w = getattr(self, "duct_w", math.nan)
        supply_w = getattr(self, "supply_w", math.nan)
        duct_rh = getattr(self, "duct_rh", math.nan)
        if (
            not all(math.isfinite(v) for v in (q_cur, duct_w, supply_w, duct_rh))
            or q_cur < 20.0
            or duct_rh < self.WARM_RESTART_MIN_DUCT_RH
            or duct_w <= supply_w
        ):
            return False
        live_lb_h = (1.041 / 0.45359237) * q_cur * (duct_w - supply_w) / 7000.0
        return live_lb_h >= self.WARM_RESTART_STEAM_LB_H

    def _stasis_ignition_voltage(self):
        """Soft-start Phase 1/2 voltage capped to warmed-duct 78%-RH capacity (floored at 4.5 V)."""
        q_cur = getattr(self, "supply_flow", math.nan)
        supply_t = getattr(self, "supply_t", math.nan)
        supply_w = getattr(self, "supply_w", math.nan)
        if not all(math.isfinite(v) for v in (q_cur, supply_t, supply_w)) or q_cur < 20.0:
            return 9.5
        duct_ema_t = getattr(self, "duct_ema_t", None)
        duct_t_est = supply_t + 1.5
        if duct_ema_t is not None and math.isfinite(duct_ema_t):
            duct_t_est = max(duct_ema_t, duct_t_est)
        w_78 = self.calc_psychrometrics(duct_t_est, 78.0)[1] / 7000.0
        w_in = supply_w / 7000.0
        duct_cap_78 = max(0.0, (1.041 / 0.45359237) * q_cur * max(0.0, w_78 - w_in))
        v_cap = self.voltage_for_steam_rate(duct_cap_78)
        if not math.isfinite(v_cap):
            return 9.5
        q_v = round(v_cap * 2.0) / 2.0
        return max(self.STASIS_MIN_IGNITION_VOLTS, min(9.5, q_v))

    def _finish_pending_auto_ventilation(self):
        if getattr(self, "_pending_auto_ventilation_on", False) and self.fsm_state == "STANDBY":
            self._pending_auto_ventilation_on = False
            self.call_service("switch/turn_on", entity_id="switch.zehnder_comfoair_q_a4cb9c_auto_ventilation")

    def _enter_standby_with_fan_handback(self):
        self._release_owned_high("HANDBACK")
        if getattr(self, "fan_optimizer_owned_high", False):
            self._pending_auto_ventilation_on = True
        else:
            self._pending_auto_ventilation_on = False
            self.call_service("switch/turn_on", entity_id="switch.zehnder_comfoair_q_a4cb9c_auto_ventilation")

    def _release_owned_high(self, reason="HANDBACK"):
        """Cleanly restore baseline fan speed if HAPSIC itself escalated to High."""
        if not getattr(self, "fan_optimizer_owned_high", False):
            return False
        speed = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_fan_level")
        mode = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_operating_mode")
        balance = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_balance_mode")
        policy = self.get_state("sensor.zehnder_occupancy_policy")
        in_ramp_grace = (self.tick_counter - self.fan_optimizer_last_switch_ticks) < 12
        if (
            (speed == "High" or (in_ramp_grace and speed in ("Low", "Medium")))
            and mode in ("Manual (limited)", "Manual (permanent)")
            and balance == "Balanced"
            and policy in (None, "unknown", "unavailable", "Manual")
        ):
            self.fan_optimizer_owned_high = False
            self._fan_handback_retry_ticks = 0
            self._fan_handback_last_retry_tick = None
            restore = getattr(self, "fan_optimizer_pre_high_speed", "Medium")
            if restore not in ("Low", "Medium"):
                restore = "Medium"
            self.call_service(
                "select/select_option",
                entity_id="select.zehnder_comfoair_q_a4cb9c_fan_speed",
                option=restore,
            )
            self.fan_optimizer_last_switch_ticks = self.tick_counter
            self.fan_optimizer_recommended = restore
            self.fan_optimizer_reason = reason
            self.log(f"FAN OPTIMIZER HANDBACK: High -> {restore} (reason={reason})", level="INFO")
            self._finish_pending_auto_ventilation()
            return True

        permanent_external_mode = mode not in (
            None,
            "unknown",
            "unavailable",
            "Manual (limited)",
            "Manual (permanent)",
            "Boost",
            "Bathroom Switch",
        )
        already_lowered = (
            not in_ramp_grace
            and speed in ("Low", "Medium")
            and mode in ("Manual (limited)", "Manual (permanent)")
            and balance == "Balanced"
            and policy in (None, "unknown", "unavailable", "Manual")
        )
        if permanent_external_mode or already_lowered:
            self.fan_optimizer_owned_high = False
            self._fan_handback_retry_ticks = 0
            self._fan_handback_last_retry_tick = None
            self._finish_pending_auto_ventilation()
            return False

        if getattr(self, "_fan_handback_last_retry_tick", None) != self.tick_counter:
            self._fan_handback_last_retry_tick = self.tick_counter
            self._fan_handback_retry_ticks = int(getattr(self, "_fan_handback_retry_ticks", 0)) + 1
        if self._fan_handback_retry_ticks >= self.FAN_HANDBACK_MAX_RETRIES:
            self.fan_optimizer_owned_high = False
            self._fan_handback_retry_ticks = 0
            self._fan_handback_last_retry_tick = None
            self._finish_pending_auto_ventilation()
        return False

    def evaluate_optimal_fan_speed(self, current_speed="Medium"):
        """Choose Low, Medium, or High by maximizing net house moisture (absorbable steam - ERV exhaust loss)."""
        k_lb_m3 = 1.041 / 0.45359237
        q_cur = getattr(self, "supply_flow", math.nan)
        supply_t = getattr(self, "supply_t", math.nan)
        w_in = getattr(self, "supply_w", math.nan) / 7000.0
        w_room = getattr(self, "room_w", math.nan) / 7000.0
        w_out = getattr(self, "outdoor_w", math.nan) / 7000.0
        if not all(math.isfinite(v) for v in (q_cur, supply_t, w_in, w_room, w_out)) or q_cur < 20.0:
            self.fan_optimizer_reason = "INVALID_INPUTS"
            return current_speed, 0.0, 0.0

        duct_ema_t = getattr(self, "duct_ema_t", None)
        duct_t_est = supply_t + 1.5
        if duct_ema_t is not None and math.isfinite(duct_ema_t):
            duct_t_est = max(duct_ema_t, duct_t_est)
        w_78 = self.calc_psychrometrics(duct_t_est, 78.0)[1] / 7000.0
        boiler_max = self.get_effective_max_capacity()

        # Estimate ERV latent recovery efficiency across speeds (Zehnder ComfoAir Q slope: -0.000527 / (m3/h)).
        delta_w = w_room - w_out
        eta_cur = max(0.0, min(0.90, (w_in - w_out) / delta_w)) if delta_w > 0.0005 else None

        def eval_at(q_target):
            if eta_cur is not None:
                eta_q = max(0.0, min(0.90, eta_cur - 0.000527 * (q_target - q_cur)))
                w_q = w_out + eta_q * delta_w
            else:
                w_q = w_in
            duct_cap = max(0.0, k_lb_m3 * q_target * max(0.0, w_78 - w_q))
            cap = min(boiler_max, duct_cap)
            loss = k_lb_m3 * q_target * max(0.0, w_room - w_q)
            return cap - loss, duct_cap

        net_lo, cap_lo_78 = eval_at(self.fan_low_m3h)
        net_med, cap_med_78 = eval_at(self.fan_medium_m3h)
        fan_high_m3h = getattr(self, "fan_high_m3h", 547.0)
        net_hi, cap_hi_78 = eval_at(fan_high_m3h)
        self.fan_net_low_lb_h = net_lo
        self.fan_net_medium_lb_h = net_med
        self.fan_net_high_lb_h = net_hi
        self.fan_low_cap_lb_h = cap_lo_78
        self.fan_medium_cap_lb_h = cap_med_78

        min_fire = self.get_min_fire_steam_rate()
        margin = self.fan_optimizer_margin_lb_h
        # Never select Low if Low cannot continuously absorb the boiler's 3.5 V minimum output
        # without crossing 78% RH (hysteresis band prevents chatter at the boundary).
        min_fire_threshold = (min_fire - margin) if current_speed == "Low" else min_fire
        low_choked = cap_lo_78 < min_fire_threshold

        # Consider High when enabled and strictly advantageous in duct-RH limited cold regimes,
        # or when Medium itself cannot absorb a learned 3.5 V min-fire without crossing 78% RH
        # (prevents High <-> Medium 15-min cold-duct ping-pong without skipping Medium from Low).
        high_enabled = getattr(self, "fan_high_enabled", False) and fan_high_m3h > self.fan_medium_m3h
        min_fire_learned = bool(
            getattr(self, "boiler_curve_counts", None)
            and self.boiler_curve_counts[0] >= getattr(self, "BOILER_CURVE_MIN_SAMPLES", 50)
            and getattr(self, "boiler_curve", None)
            and self.boiler_curve[0] > 0
        )
        if high_enabled:
            med_min_fire_threshold = (min_fire - margin) if current_speed == "Medium" else min_fire
            hi_min_fire_threshold = (min_fire - margin) if current_speed == "High" else min_fire
            med_choked = (
                min_fire_learned
                and current_speed in ("Medium", "High")
                and cap_med_78 < med_min_fire_threshold
                and cap_hi_78 >= hi_min_fire_threshold
            )
            if med_choked:
                self.fan_optimizer_recommended = "High"
                self.fan_optimizer_reason = "MED_MIN_FIRE_CHOKED"
                return "High", net_lo, net_med
            best_lower_net = net_med if low_choked else max(net_lo, net_med)
            if current_speed == "High":
                if net_hi > best_lower_net:
                    self.fan_optimizer_recommended = "High"
                    self.fan_optimizer_reason = "MASS_BALANCE"
                    return "High", net_lo, net_med
            elif net_hi > best_lower_net + margin:
                self.fan_optimizer_recommended = "High"
                self.fan_optimizer_reason = "MASS_BALANCE"
                return "High", net_lo, net_med

        if low_choked:
            self.fan_optimizer_recommended = "Medium"
            self.fan_optimizer_reason = "LOW_MIN_FIRE_CHOKED"
            return "Medium", net_lo, net_med

        if current_speed == "Low":
            choice = "Medium" if net_med > net_lo + margin else "Low"
        else:
            choice = "Low" if net_lo >= net_med - margin else "Medium"
        self.fan_optimizer_recommended = choice
        self.fan_optimizer_reason = "MASS_BALANCE"
        return choice, net_lo, net_med

    def _run_fan_optimizer(self):
        """Actuate Low <-> Medium <-> High during ACTIVE_CRUISE with year-round clean handback."""
        if not getattr(self, "fan_optimizer_enabled", False):
            self._release_owned_high("DISABLED")
            self.fan_low_brake_cap_lb_h = -1.0
            self.fan_medium_brake_cap_lb_h = -1.0
            self.fan_optimizer_reason = "DISABLED"
            return
        if self.fsm_state in ("HYGIENIC_PURGE", "TURBO_PENDING", "ACTIVE_TURBO"):
            # Preserve owned_high across Purge/Turbo boost so exit still hands back cleanly.
            self.fan_optimizer_reason = "NOT_CRUISING"
            return
        if self.fsm_state != "ACTIVE_CRUISE" or self.recovery.state != "NORMAL":
            if not self._release_owned_high("HANDBACK"):
                self.fan_optimizer_reason = "NOT_CRUISING"
            return
        if not (0.0 <= getattr(self, "bypass_state", 100.0) <= 5.0):
            if not self._release_owned_high("BYPASS_HANDBACK"):
                self.fan_optimizer_reason = "BYPASS_OPEN"
            return

        speed = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_fan_level")
        mode = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_operating_mode")
        balance = self.get_state("sensor.zehnder_comfoair_q_a4cb9c_balance_mode")
        policy = self.get_state("sensor.zehnder_occupancy_policy")

        if mode in ("Boost", "Bathroom Switch") or policy in ("Arrival Boost", "Humidity Boost"):
            self.fan_optimizer_reason = "BOOST_ACTIVE"
            return
        if speed == "High" and not getattr(self, "fan_optimizer_owned_high", False):
            self.fan_optimizer_reason = "OVERRIDE_ACTIVE"
            return
        # Allow a 60s (12-tick) ramp/poll grace window after escalating to High before assuming
        # a Low/Medium sensor reading means the user manually lowered the fan.
        if (
            speed in ("Low", "Medium")
            and getattr(self, "fan_optimizer_owned_high", False)
            and (self.tick_counter - self.fan_optimizer_last_switch_ticks) >= 12
        ):
            self.fan_optimizer_owned_high = False
        if (
            speed not in ("Low", "Medium", "High")
            or mode not in ("Manual (limited)", "Manual (permanent)")
            or balance != "Balanced"
            or (policy not in (None, "unknown", "unavailable", "Manual"))
        ):
            self.fan_optimizer_owned_high = False
            self.fan_optimizer_reason = "OVERRIDE_ACTIVE"
            return

        choice, net_lo, net_med = self.evaluate_optimal_fan_speed(speed)
        low_min_fire_choked = self.fan_optimizer_reason == "LOW_MIN_FIRE_CHOKED"
        med_min_fire_choked = self.fan_optimizer_reason == "MED_MIN_FIRE_CHOKED"
        fan_high_m3h = getattr(self, "fan_high_m3h", 547.0)
        high_enabled = getattr(self, "fan_high_enabled", False) and fan_high_m3h > self.fan_medium_m3h
        low_startup_blocked = (
            self.steam_voltage < 3.5
            and (getattr(self, "startup_screen_blocked", False) or self._startup_plume_saturates_at(self.fan_low_m3h))
        )
        med_startup_blocked = (
            high_enabled
            and self.steam_voltage < 3.5
            and (
                (speed == "Medium" and getattr(self, "startup_screen_blocked", False))
                or self._startup_plume_saturates_at(self.fan_medium_m3h)
            )
            and not self._startup_plume_saturates_at(fan_high_m3h)
        )
        low_braked = speed == "Low" and getattr(self, "anti_cycle_braked", False)
        med_braked = (
            speed == "Medium"
            and getattr(self, "anti_cycle_braked", False)
            and high_enabled
        )
        duct_rh = getattr(self, "duct_rh", 0.0)
        raw_rh = getattr(self, "raw_duct_rh", math.nan)
        effective_rh = max(duct_rh, raw_rh) if (math.isfinite(duct_rh) and math.isfinite(raw_rh)) else (
            raw_rh if math.isfinite(raw_rh) else duct_rh
        )

        def _live_min_fire_load_exceeds(cap_lb_h):
            if (
                0.0 < self.steam_voltage <= 3.5
                and getattr(self, "boil_achieved", False)
                and math.isfinite(getattr(self, "duct_w", math.nan))
                and math.isfinite(getattr(self, "supply_w", math.nan))
                and math.isfinite(getattr(self, "supply_flow", math.nan))
                and self.duct_w > self.supply_w
            ):
                live_lb_h = (1.041 / 0.45359237) * self.supply_flow * (self.duct_w - self.supply_w) / 7000.0
                return live_lb_h > cap_lb_h
            return False

        # Condition-based brake guard release (no fixed cooldown clocks):
        # clear a latched brake guard as soon as duct 78%-RH capacity gains >=0.30 lb/h
        # OR settled steaming cruise (with learned min-fire) proves >=0.50 lb/h headroom.
        min_fire = self.get_min_fire_steam_rate()
        min_fire_learned = bool(
            getattr(self, "boiler_curve_counts", None)
            and self.boiler_curve_counts[0] >= getattr(self, "BOILER_CURVE_MIN_SAMPLES", 50)
            and getattr(self, "boiler_curve", None)
            and self.boiler_curve[0] > 0
        )
        settled_cruise = min_fire_learned and self._is_settled_steaming_cruise()
        low_brake_cap = getattr(self, "fan_low_brake_cap_lb_h", -1.0)
        if low_brake_cap >= 0.0:
            cap_lo = getattr(self, "fan_low_cap_lb_h", 0.0)
            if cap_lo >= low_brake_cap + 0.30 or (
                settled_cruise
                and cap_lo >= min_fire + 0.50
                and not _live_min_fire_load_exceeds(cap_lo - 0.30)
            ):
                self.fan_low_brake_cap_lb_h = -1.0
        med_brake_cap = getattr(self, "fan_medium_brake_cap_lb_h", -1.0)
        if med_brake_cap >= 0.0:
            cap_med = getattr(self, "fan_medium_cap_lb_h", 0.0)
            if cap_med >= med_brake_cap + 0.30 or (
                settled_cruise
                and cap_med >= min_fire + 0.50
                and not _live_min_fire_load_exceeds(cap_med - 0.30)
            ):
                self.fan_medium_brake_cap_lb_h = -1.0

        def low_block_reason():
            if low_startup_blocked:
                return "HOLD_MED_FOR_START"
            if getattr(self, "fan_low_brake_cap_lb_h", -1.0) >= 0.0:
                return "LOW_BRAKE_GUARD"
            if getattr(self, "stasis_active", False) or self.tick_counter < getattr(
                self, "fan_ignition_settle_until_ticks", -1
            ):
                return "HOLD_MED_FOR_IGNITION"
            if self.steam_voltage >= 3.5 and math.isfinite(effective_rh) and effective_rh >= 78.0:
                return "HOLD_MED_HIGH_RH"
            if (
                self.steam_voltage >= 3.5
                and math.isfinite(getattr(self, "duct_derivative", 0.0))
                and self.duct_derivative >= self.LOW_DOWNSHIFT_MAX_DUCT_DERIV_F
            ):
                return "HOLD_MED_RISING_PLUME"
            if _live_min_fire_load_exceeds(getattr(self, "fan_low_cap_lb_h", 0.0)):
                return "HOLD_MED_LIVE_LOAD"
            return None

        def med_block_reason():
            if self.steam_voltage >= 3.5 and math.isfinite(effective_rh) and effective_rh >= 78.0:
                return "HOLD_HIGH_RH"
            if med_startup_blocked:
                return "HOLD_HIGH_FOR_START"
            if getattr(self, "fan_medium_brake_cap_lb_h", -1.0) >= 0.0:
                return "MED_BRAKE_GUARD"
            if _live_min_fire_load_exceeds(getattr(self, "fan_medium_cap_lb_h", 0.0)):
                return "HOLD_HIGH_LIVE_LOAD"
            return None

        urgent_reason = None
        if low_braked:
            choice = "Medium"
            self.fan_optimizer_recommended = "Medium"
            self.fan_low_brake_cap_lb_h = max(0.0, getattr(self, "fan_low_cap_lb_h", 0.0))
            urgent_reason = "LOW_EARLY_BRAKE"
        elif med_braked:
            choice = "High"
            self.fan_optimizer_recommended = "High"
            self.fan_medium_brake_cap_lb_h = max(0.0, getattr(self, "fan_medium_cap_lb_h", 0.0))
            urgent_reason = "MED_EARLY_BRAKE"
        elif speed == "Low" and low_startup_blocked:
            choice = "Medium"
            self.fan_optimizer_recommended = "Medium"
            urgent_reason = "LOW_STARTUP_BLOCKED"
        elif speed == "Medium" and med_startup_blocked:
            choice = "High"
            self.fan_optimizer_recommended = "High"
            urgent_reason = "MED_STARTUP_BLOCKED"
        elif (
            speed == "Low"
            and low_min_fire_choked
            and self.steam_voltage >= 3.5
            and math.isfinite(effective_rh)
            and effective_rh >= 76.0
        ):
            choice = "Medium"
            self.fan_optimizer_recommended = "Medium"
            urgent_reason = "LOW_MIN_FIRE_RESCUE"
        elif (
            speed == "Medium"
            and med_min_fire_choked
            and self.steam_voltage >= 3.5
            and math.isfinite(effective_rh)
            and effective_rh >= 76.0
        ):
            choice = "High"
            self.fan_optimizer_recommended = "High"
            urgent_reason = "MED_MIN_FIRE_RESCUE"
        elif speed == "High" and choice in ("Low", "Medium"):
            high_blocked = med_block_reason()
            if high_blocked is not None:
                choice = "High"
                self.fan_optimizer_recommended = "High"
                self.fan_optimizer_reason = high_blocked
            elif choice == "Low" and low_block_reason() is not None:
                choice = "Medium"
                self.fan_optimizer_recommended = "Medium"
        elif speed == "Medium" and choice == "Low":
            blocked = low_block_reason()
            if blocked is not None:
                choice = "Medium"
                self.fan_optimizer_recommended = "Medium"
                self.fan_optimizer_reason = blocked
        elif (
            speed == "Medium"
            and choice == "High"
            and med_min_fire_choked
            and self.steam_voltage < 3.5
            and self._startup_plume_saturates_at(fan_high_m3h)
        ):
            choice = "Medium"
            self.fan_optimizer_recommended = "Medium"
            self.fan_optimizer_reason = "HIGH_STARTUP_SATURATES"

        if choice == speed:
            return
        if (
            not urgent_reason
            and (self.tick_counter - self.fan_optimizer_last_switch_ticks) < self.fan_optimizer_dwell_ticks
        ):
            self.fan_optimizer_reason = "DWELL_HOLD"
            return

        # Downshifting while duct is already warm/moist: cap steam to minimum fire first.
        speed_rank = {"Low": 0, "Medium": 1, "High": 2}
        if (
            speed_rank.get(choice, 1) < speed_rank.get(speed, 1)
            and self.steam_voltage > 3.5
            and math.isfinite(effective_rh)
            and effective_rh >= 68.0
        ):
            self.steam_voltage = 3.5
            self.upward_rate_ticks = 0

        self.call_service(
            "select/select_option",
            entity_id="select.zehnder_comfoair_q_a4cb9c_fan_speed",
            option=choice,
        )
        if choice == "High":
            self.fan_optimizer_owned_high = True
            self.fan_optimizer_pre_high_speed = "Medium"
            self._fan_handback_retry_ticks = 0
            self._fan_handback_last_retry_tick = None
        else:
            self.fan_optimizer_owned_high = False
            self._fan_handback_retry_ticks = 0
            self._fan_handback_last_retry_tick = None
        self.fan_optimizer_last_switch_ticks = self.tick_counter
        self._reset_refill_and_slope_state(clear_curve_recover=False)
        self.fan_optimizer_reason = urgent_reason or f"SWITCHED_TO_{choice.upper()}"
        self.log(
            f"FAN OPTIMIZER: {speed} -> {choice} (net_low={net_lo:.2f} lb/h, net_med={net_med:.2f} lb/h, "
            f"net_high={getattr(self, 'fan_net_high_lb_h', 0.0):.2f} lb/h, reason={self.fan_optimizer_reason})",
            level="INFO",
        )

    def _update_anti_cycle_state(self, was_firing):
        """Adapt startup plume estimate from observed early-brake/wet stops vs settled/cold physics."""
        baseline = self.baseline_startup_pulse()
        hw_cap = self._startup_pulse_hardware_cap()
        max_pulse = baseline + 1.0
        if hw_cap > 0.0:
            max_pulse = min(hw_cap, max_pulse)
        pulse = max(baseline, getattr(self, "startup_pulse_lb_h", 0.0))
        if self.steam_voltage >= 3.5:
            self.ever_fired = True
            self.anti_cycle_run_ticks = getattr(self, "anti_cycle_run_ticks", 0) + 1
            if self._is_settled_steaming_cruise():
                pulse = baseline
        else:
            if was_firing:
                raw_rh = getattr(self, "raw_duct_rh", math.nan)
                if not math.isfinite(raw_rh):
                    raw_rh = getattr(self, "duct_rh", math.nan)
                early_wet_stop = getattr(self, "anti_cycle_braked", False) or (
                    getattr(self, "anti_cycle_run_ticks", 0) < 36
                    and math.isfinite(raw_rh)
                    and raw_rh >= 80.0
                )
                if early_wet_stop:
                    pulse = min(max_pulse, pulse + 0.35)
            elif not getattr(self, "boil_achieved", False) and (
                getattr(getattr(self, "recovery", None), "state", "NORMAL") == "NORMAL"
                or getattr(getattr(self, "recovery", None), "remaining", 0.0) <= 0.0
            ):
                # Cold canister has no residual hot-water startup slug -> reset to calibrated baseline.
                pulse = baseline
            self.anti_cycle_run_ticks = 0
        self.startup_pulse_lb_h = pulse

    def execute_loop_b(self):
        # 1. Calculate Psychrometrics & V_FF (with 78% warmed-duct RH cap in normal boiled cruise)
        effective_target_dp = self.target_duct_dp
        prev_voltage = self.steam_voltage
        pre_integrator_b = self.integrator_b
        pre_stasis = self.stasis_active
        duct_ema_t = getattr(self, "duct_ema_t", None)
        cap_78_active = False
        if (
            getattr(self, "fsm_state", None) == "ACTIVE_CRUISE"
            and self.recovery.state == "NORMAL"
            and self.boil_achieved
            and not self.stasis_active
            and prev_voltage >= 3.5
            and duct_ema_t is not None
            and math.isfinite(duct_ema_t)
        ):
            cap_dp_78 = self.calc_psychrometrics(duct_ema_t, 78.0)[0]
            if math.isfinite(cap_dp_78):
                cap_78_active = cap_dp_78 < effective_target_dp
                effective_target_dp = min(effective_target_dp, cap_dp_78)

        raw_rh = getattr(self, "raw_duct_rh", math.nan)
        if not math.isfinite(raw_rh):
            raw_rh = self.duct_rh
        last_raw = getattr(self, "last_raw_duct_rh", math.nan)
        dt_factor = self.dt / 5.0

        target_c = (effective_target_dp - 32) * 5 / 9
        target_vp = self.get_saturation_vapor_pressure(target_c)
        target_w = 0.62198 * (target_vp / (self.P_ATM - target_vp)) * 7000.0

        w_req_grains = max(0, target_w - self.supply_w)
        cfm = self.supply_flow * 0.5886
        lbs_hr_req = (w_req_grains * cfm * 60 * self.RHO) / 7000.0

        # Use learned boiler curve when trained, falls back to linear model
        v_ff = self.voltage_for_steam_rate(lbs_hr_req)

        Kp_b, Ki_b = 0.1, 0.02

        # 2. Continuous Ideal PID (with tight +/-0.3F ceiling-trim deadband above 78% cap
        # and ungated negative-trim unwind whenever integrator_b < 0.0)
        raw_error = effective_target_dp - self.duct_dp
        if self.integrator_b < 0.0 and (cap_78_active or raw_error > -1.5) and Ki_b > 1e-6:
            self.integrator_b = max(min(0.0, (3.5 - v_ff) / Ki_b), self.integrator_b)
            pre_integrator_b = self.integrator_b
        unwinding_neg_trim = False
        if cap_78_active and raw_error < -self.CEILING_TRIM_DEADBAND_F:
            error = raw_error
        elif pre_integrator_b < 0.0 and raw_error > self.CEILING_TRIM_DEADBAND_F:
            error = raw_error
            unwinding_neg_trim = True
        elif abs(raw_error) < 1.5:
            error = 0.0
        else:
            error = raw_error

        # Compute unclamped Ideal Voltage using CURRENT Integrator State
        v_trim = (Kp_b * error) + (Ki_b * self.integrator_b)
        raw_ideal = v_ff + v_trim
        quantized_target = self._quantize_half_volt(raw_ideal)
        self.recovery_demand = raw_ideal >= 3.5
        if self.recovery.state != "NORMAL":
            self._reset_refill_and_slope_state(clear_curve_recover=True)
            self.anti_cycle_braked = False
            return

        # Track canister cold-water refill dips (45-75s top-offs) and hourly full drain/refills (up to 360s
        # when live raw steam collapses < 0.60 lb/h and remains depressed) without synthetic fallback distortion.
        refill_peak = getattr(self, "refill_peak_rh", math.nan)
        refill_min = getattr(self, "refill_min_rh", math.nan)
        refill_freeze = getattr(self, "refill_freeze_ticks", 0)
        refill_total = getattr(self, "refill_total_ticks", 0)
        refill_deep = bool(getattr(self, "refill_deep_drain", False))
        rebound_grace = getattr(self, "refill_rebound_grace_ticks", 0)
        post_refill_grace_active = rebound_grace > 0
        raw_steam_valid = False
        raw_steam_lb_h = 0.0
        if (
            not bool(getattr(self, "duct_temp_fallback_active", False))
            and duct_ema_t is not None
            and math.isfinite(duct_ema_t)
            and math.isfinite(raw_rh)
            and math.isfinite(getattr(self, "supply_w", math.nan))
            and math.isfinite(getattr(self, "supply_flow", math.nan))
            and self.supply_flow > 0.0
        ):
            _, raw_w = self.calc_psychrometrics(duct_ema_t, raw_rh)
            if raw_w is not None and math.isfinite(raw_w):
                raw_steam_valid = True
                raw_steam_lb_h = max(
                    0.0,
                    (raw_w - self.supply_w) * (self.supply_flow * 0.5886 * 60.0 * self.RHO) / 7000.0,
                )
        raw_steam_collapsed = raw_steam_valid and raw_steam_lb_h < self.REFILL_COLLAPSED_STEAM_LB_H
        expected_at_prev = self._expected_steam_at_voltage(prev_voltage)
        raw_steam_still_depressed = raw_steam_valid and raw_steam_lb_h < max(
            self.REFILL_COLLAPSED_STEAM_LB_H, 0.75 * expected_at_prev
        )

        if prev_voltage >= 3.5 and self.boil_achieved and not self.stasis_active and math.isfinite(raw_rh):
            if refill_freeze > 0:
                refill_freeze -= 1
                refill_total += 1
                refill_min = min(refill_min, raw_rh) if math.isfinite(refill_min) else raw_rh
                if raw_steam_collapsed:
                    refill_deep = True
                recovered = (
                    math.isfinite(refill_peak)
                    and raw_rh >= (refill_peak - 2.0)
                    and (not math.isfinite(last_raw) or raw_rh >= last_raw)
                )
                if (
                    not recovered
                    and refill_freeze == 0
                    and refill_deep
                    and raw_steam_still_depressed
                    and refill_total < self.REFILL_DRAIN_MAX_TICKS
                ):
                    refill_freeze = min(
                        self.REFILL_FREEZE_TICKS,
                        self.REFILL_DRAIN_MAX_TICKS - refill_total,
                    )
                if recovered or refill_freeze == 0:
                    rising_on_exit = math.isfinite(last_raw) and raw_rh > last_raw
                    rebounded_from_trough = (
                        math.isfinite(refill_min)
                        and raw_rh >= (refill_min + 2.0)
                        and (not math.isfinite(last_raw) or raw_rh >= last_raw)
                    )
                    refill_freeze = 0
                    refill_total = 0
                    refill_deep = False
                    refill_peak = raw_rh
                    refill_min = math.nan
                    if recovered or rising_on_exit or rebounded_from_trough:
                        rebound_grace = self.REFILL_REBOUND_GRACE_TICKS
                        post_refill_grace_active = True
            else:
                refill_min = math.nan
                if rebound_grace > 0:
                    rebound_grace -= 1
                if math.isfinite(refill_peak):
                    refill_peak = max(raw_rh, refill_peak - 0.15 * max(0.0, dt_factor))
                else:
                    refill_peak = raw_rh
                sudden_plunge = math.isfinite(last_raw) and (last_raw - raw_rh) >= self.REFILL_DIP_STEP_RH
                peak_drop = (refill_peak - raw_rh) >= self.REFILL_DIP_DROP_RH
                if sudden_plunge or peak_drop:
                    refill_freeze = self.REFILL_FREEZE_TICKS
                    refill_total = 0
                    refill_deep = raw_steam_collapsed
                    refill_min = raw_rh
                    rebound_grace = 0
                    post_refill_grace_active = False
        else:
            refill_peak = math.nan
            refill_min = math.nan
            refill_freeze = 0
            refill_total = 0
            refill_deep = False
            rebound_grace = 0
            post_refill_grace_active = False
        self.refill_peak_rh = refill_peak
        self.refill_min_rh = refill_min
        self.refill_freeze_ticks = refill_freeze
        self.refill_total_ticks = refill_total
        self.refill_deep_drain = refill_deep
        self.refill_rebound_grace_ticks = rebound_grace
        refill_freeze_active = refill_freeze > 0
        if refill_freeze_active:
            self._curve_refill_recover_sec = self.BOILER_CURVE_REFILL_SETTLE_SEC

        next_voltage = prev_voltage
        shattered_this_tick = False
        warm_restarted_this_tick = False
        pre_boil = self.boil_achieved
        pre_stasis = bool(self.stasis_active)
        pre_warm_boot_pending = bool(getattr(self, "_warm_boot_pending", False))
        anti_short_cycle_active = False

        # =========================================================
        # 4. STATE-BASED GLIDE-PATH BATCH SEQUENCER
        # =========================================================

        # Universal 5-minute ASCT lockout after any prior firing (closes Phase 1 bypass)
        if prev_voltage == 0.0 and quantized_target >= 3.5:
            if (getattr(self, "_warm_boot_pending", False) and self.boil_achieved) or (
                not self.boil_achieved
                and not getattr(self, "ever_fired", False)
                and self._duct_is_already_steaming()
            ):
                # Warm reload while canister is already boiling: resume gently at min fire
                # instead of cold-blasting 9.5 V ignition into a hot canister.
                self._warm_boot_pending = False
                next_voltage = 3.5
                self.stasis_active = False
                self.stasis_timer = 0
                self.boil_achieved = True
                shattered_this_tick = True
                warm_restarted_this_tick = True
                self.integrator_b = max(0.0, (3.5 - v_ff - (Kp_b * error)) / Ki_b)
                self.upward_rate_ticks = 0
                self.downward_rate_ticks = 0
                self._curve_last_bin = 0
                self._curve_bin_dwell_sec = 0.0
                self._curve_settle_required_sec = self.BOILER_CURVE_STEP_DOWN_SETTLE_SEC
                self.fan_ignition_settle_until_ticks = self.tick_counter + self.IGNITION_FAN_SETTLE_TICKS
            elif getattr(self, "ever_fired", False) and self.zero_volt_ticks < 60:
                anti_short_cycle_active = True
                next_voltage = 0.0
            elif not self.boil_achieved:
                # Phase 1: Soft-Start Ignition (capped to warmed-duct 78%-RH capacity, >=4.5 V)
                self.stasis_voltage = self._stasis_ignition_voltage()
                next_voltage = self.stasis_voltage
                self.stasis_active = True
                self.stasis_timer = 180
                self.upward_rate_ticks = 0
                self.downward_rate_ticks = 0
            elif self.zero_volt_ticks >= 60:
                # Phase 3 warm restart
                self._warm_boot_pending = False
                next_voltage = 3.5
                self.upward_rate_ticks = 0
                self.downward_rate_ticks = 0
            else:
                anti_short_cycle_active = True
                next_voltage = 0.0
        # Phase 2: Thermodynamic State Release (Dynamic Stasis Shatter)
        elif self.stasis_active:
            self.stasis_timer -= 1
            self.integrator_b = 0.0  # Rigidly force to 0.0 to prevent windup
            stasis_v = getattr(self, "stasis_voltage", 9.5)
            next_voltage = stasis_v

            # Shatter Condition
            if self.duct_derivative >= 1.0 or self.stasis_timer <= 0:
                self.stasis_active = False
                self.boil_achieved = True
                shattered_this_tick = True
                # BUMPLESS HANDOFF PRIME: Seed the PID instantly using the stasis ignition voltage
                self.integrator_b = max(0.0, (stasis_v - v_ff - (Kp_b * error)) / Ki_b)
                self.fan_ignition_settle_until_ticks = self.tick_counter + self.IGNITION_FAN_SETTLE_TICKS
        # Phase 3: Glide-Path Asymmetric Limiting (Modulation Phase)
        elif prev_voltage != quantized_target:
            if refill_freeze_active:
                self.upward_rate_ticks = 0
                self.downward_rate_ticks = 0
            elif quantized_target > prev_voltage:
                self.downward_rate_ticks = 0
                eff_rh = max(self.duct_rh, raw_rh) if math.isfinite(raw_rh) else self.duct_rh
                if (
                    cap_78_active
                    and self.boil_achieved
                    and math.isfinite(eff_rh)
                    and eff_rh >= self.CEILING_HOLD_UP_RH
                ):
                    self.upward_rate_ticks = 0
                else:
                    up_ticks_req = (
                        self.NEAR_CEILING_UP_SLEW_TICKS
                        if (self.boil_achieved and math.isfinite(eff_rh) and eff_rh >= self.NEAR_CEILING_RH)
                        else self.UP_SLEW_TICKS
                    )
                    self.upward_rate_ticks += 1
                    if self.upward_rate_ticks >= up_ticks_req:
                        next_voltage = prev_voltage + 0.5
                        self.upward_rate_ticks = 0
            elif quantized_target < prev_voltage:
                self.upward_rate_ticks = 0
                eff_rh = max(self.duct_rh, raw_rh) if math.isfinite(raw_rh) else self.duct_rh
                active_room_target = getattr(self, "effective_target_dp", self.target_room_dp)
                if active_room_target is None or not math.isfinite(active_room_target) or active_room_target <= 0.0:
                    active_room_target = self.target_room_dp
                room_needs_moisture = (
                    self.room_dp is not None
                    and active_room_target is not None
                    and math.isfinite(self.room_dp)
                    and math.isfinite(active_room_target)
                    and self.room_dp < (active_room_target - 0.1)
                )
                duct_safe_for_min_fire = math.isfinite(eff_rh) and eff_rh < 76.0
                min_fire_hold_allowed = (
                    prev_voltage >= 3.5
                    and self.boil_achieved
                    and not self.stasis_active
                    and self.recovery.state == "NORMAL"
                    and getattr(self, "fsm_state", None) in ("ACTIVE_CRUISE", "ACTIVE_TURBO", "TURBO_PENDING")
                    and room_needs_moisture
                    and duct_safe_for_min_fire
                )
                if min_fire_hold_allowed and prev_voltage <= 3.5:
                    self.downward_rate_ticks = 0
                    next_voltage = 3.5
                else:
                    self.downward_rate_ticks += 1
                    if self.downward_rate_ticks >= self.DOWN_SLEW_TICKS:
                        next_voltage = prev_voltage - 0.5
                        if min_fire_hold_allowed and next_voltage < 3.5:
                            next_voltage = 3.5
                        self.downward_rate_ticks = 0
        else:
            self.upward_rate_ticks = 0
            self.downward_rate_ticks = 0

        # =========================================================
        # 5. HARDWARE PROTECTION, PREDICTIVE TAPER & ADAPTIVE SCREEN
        # =========================================================

        # Evaluate Safety Limits
        ceiling_volts = max(0.0, 9.5 - ((self.duct_rh - 82.0) * 1.6))

        if next_voltage > ceiling_volts:
            next_voltage = ceiling_volts
            if self.stasis_active:
                self.stasis_active = False
                self.stasis_timer = 0
                if next_voltage >= 3.5:
                    self.boil_achieved = True

        if next_voltage > 0.0 and next_voltage < 3.5:
            next_voltage = 0.0
            self.stasis_active = False
            self.stasis_timer = 0

        next_voltage = max(0.0, min(9.5, next_voltage))

        # 15-second predictive RH taper and 80% early brake at minimum fire.
        # Normalize report-on-change (~1% Shelly deadband) steps over true unchanged dwell in boiled cruise,
        # and grant a 90s post-refill rebound grace (<77.5% unconditioned, <80% for <=1.5% quantized steps)
        # so freshly refilled electrode re-boil steps trim smoothly without slamming to 3.5 V.
        was_boiled_cruise = prev_voltage >= 3.5 and pre_boil and not pre_stasis
        unchanged_sec = getattr(self, "raw_rh_unchanged_sec", 0.0) if was_boiled_cruise else 0.0
        if not math.isfinite(unchanged_sec) or unchanged_sec < 0.0:
            unchanged_sec = 0.0
        if math.isfinite(raw_rh) and math.isfinite(last_raw) and 0.0 < self.dt <= 120.0:
            delta_rh = raw_rh - last_raw
            if abs(delta_rh) <= 1e-4:
                slope_dt = self.dt
                next_unchanged_sec = min(300.0, unchanged_sec + self.dt) if was_boiled_cruise else 0.0
            else:
                accum_dt = unchanged_sec + self.dt
                next_unchanged_sec = 0.0
                if (
                    was_boiled_cruise
                    and self.boil_achieved
                    and not self.stasis_active
                    and 0.0 < delta_rh <= self.QUANTIZED_RH_STEP_MAX
                ):
                    slope_dt = accum_dt
                else:
                    slope_dt = self.dt
        else:
            delta_rh = 0.0
            slope_dt = self.dt
            next_unchanged_sec = 0.0

        if bool(getattr(self, "duct_rh_cached", False)):
            next_unchanged_sec = 0.0

        in_refill_recovery = refill_freeze_active or post_refill_grace_active
        skip_slope_projection = (
            self.boil_achieved
            and not self.stasis_active
            and math.isfinite(raw_rh)
            and (
                raw_rh < 76.0
                or (in_refill_recovery and raw_rh < self.REFILL_REBOUND_MIN_RH)
                or (
                    in_refill_recovery
                    and raw_rh < self.REFILL_REBOUND_SLOPE_RH
                    and delta_rh <= self.QUANTIZED_RH_STEP_MAX
                )
            )
        )
        if not skip_slope_projection and math.isfinite(last_raw) and 0 < self.dt <= 10.0 and slope_dt > 0.0:
            projected_rh = min(100.0, raw_rh + 15.0 * max(0.0, delta_rh) / slope_dt)
        else:
            projected_rh = raw_rh
        self.last_raw_duct_rh = raw_rh
        self.raw_rh_unchanged_sec = next_unchanged_sec

        taper_clamped = False
        self.anti_cycle_braked = False
        if prev_voltage >= 3.5 and next_voltage > 0.0:
            risk = max(self.duct_rh, projected_rh)
            taper_limit = max(3.5, 9.5 - max(0.0, risk - 76.0))
            if risk >= 78.0:
                taper_limit = min(taper_limit, prev_voltage)
            if raw_rh >= 80.0 and risk >= 88.0 and prev_voltage <= 3.5:
                taper_limit = 0.0
                self.anti_cycle_braked = True
            if next_voltage > taper_limit:
                next_voltage = taper_limit
                self.upward_rate_ticks = 0
                taper_clamped = True
                if self.stasis_active or pre_stasis:
                    self.stasis_active = False
                    self.stasis_timer = 0
                    if taper_limit >= 3.5:
                        self.boil_achieved = True

        # Adaptive startup plume screen on restarts after any prior firing (skip when boiler is already boiling)
        startup_screen_blocked = False
        if (
            getattr(self, "ever_fired", False)
            and not warm_restarted_this_tick
            and prev_voltage < 3.5
            and next_voltage >= 3.5
        ):
            if self._startup_plume_saturates():
                next_voltage = 0.0
                self.stasis_active = False
                self.stasis_timer = 0
                startup_screen_blocked = True
        self.startup_screen_blocked = startup_screen_blocked

        # If warm restart was blocked to 0 V by safety ceiling or startup screen, roll back boil state
        # so the controller never leaks boil_achieved=True (spurious 5-min ASCT lockout) at 0 V.
        if warm_restarted_this_tick and next_voltage < 3.5:
            self.boil_achieved = pre_boil
            self._warm_boot_pending = pre_warm_boot_pending
            shattered_this_tick = False
            self.integrator_b = pre_integrator_b
            self._curve_last_bin = -2
            self._curve_bin_dwell_sec = 0.0
            self._curve_settle_required_sec = 0.0
            self.fan_ignition_settle_until_ticks = -1

        # Universal Directional Freezing Rule, Rail Anti-Windup & Taper Integrator Rebasing
        if anti_short_cycle_active or startup_screen_blocked or refill_freeze_active:
            self.integrator_b = pre_integrator_b
        elif not self.stasis_active and not shattered_this_tick:
            at_upper_rail = next_voltage >= 9.5 and raw_ideal >= 9.5
            at_lower_rail = next_voltage <= 0.0 and pre_integrator_b <= 0.0
            if (next_voltage < quantized_target or at_upper_rail) and (error > 0):
                if next_voltage == 0.0:
                    # Exception: Allow windup to escape the 3.5V min-fire deadzone
                    self.integrator_b += (error * dt_factor)
            elif (next_voltage > quantized_target or at_lower_rail) and (error < 0):
                pass  # FREEZE: Prevents negative windup against 0V rail, HW Min, or Down-Slew
            else:
                self.integrator_b += (error * dt_factor)
                if next_voltage <= 0.0 and error < 0:
                    self.integrator_b = max(0.0, self.integrator_b)
                if unwinding_neg_trim and raw_error < 1.5:
                    self.integrator_b = min(0.0, self.integrator_b)
            if self.integrator_b < 0.0 and (cap_78_active or raw_error > -1.5) and Ki_b > 1e-6:
                min_i_floor = min(0.0, (3.5 - v_ff) / Ki_b)
                self.integrator_b = max(min_i_floor, self.integrator_b)

        if taper_clamped:
            self.integrator_b = min(self.integrator_b, pre_integrator_b)
            if next_voltage >= 3.5:
                max_i = max(0.0, (next_voltage - v_ff - (Kp_b * error)) / Ki_b)
                self.integrator_b = min(self.integrator_b, max_i)
        elif (
            cap_78_active
            and not refill_freeze_active
            and math.isfinite(raw_rh)
            and max(self.duct_rh, raw_rh) >= self.NEAR_CEILING_RH
        ):
            # Bound integrator near the 78% RH cruise cap so Loop B never silently winds up
            # well above steady cruise voltage before a refill dip.
            cruise_v_cap = min(9.5, max(prev_voltage, v_ff) + 0.5)
            max_i_cruise = max(0.0, (cruise_v_cap - v_ff - (Kp_b * error)) / Ki_b)
            self.integrator_b = min(self.integrator_b, max_i_cruise)

        if next_voltage < prev_voltage and math.isfinite(raw_rh) and math.isfinite(self.refill_peak_rh):
            # Deliberate voltage reduction should not falsely trigger a subsequent refill-dip freeze.
            self.refill_peak_rh = min(self.refill_peak_rh, raw_rh)

        self.steam_voltage = next_voltage

    def write_output(self):
        with self._output_lock:
            self.reconcile_output()
            if self.output_commands.uncertain:
                self.request_output_off()
                return
            self._write_output()

    def _write_output(self):
        self.steam_voltage = min(self.steam_voltage, self.recovery.cap)
        physical_volts = self.steam_voltage
        if physical_volts < 2.0:
            self.request_output_off()
            return

        brightness = int((physical_volts / 10.0) * 255)
        brightness = max(0, min(255, brightness))

        # Closed-loop override logic + periodic Shelly hardware auto_off keepalive
        ha_state = self.get_state(self.SHELLY_LIGHT_ENTITY)
        now_mono = time.monotonic()
        last_dispatch = getattr(self, "last_output_dispatch_mono", None)
        watchdog_refresh_due = (
            last_dispatch is None
            or (now_mono - last_dispatch) >= self.SHELLY_WATCHDOG_REFRESH_SECONDS
        )

        if brightness != self.last_brightness or ha_state == "off" or watchdog_refresh_due:
            self.dispatch_output(brightness)
            self.last_brightness = brightness
            self.last_output_dispatch_mono = now_mono

    # =========================================================================
    # 8 & 9. DIAGNOSTICS & TELEMETRY
    # =========================================================================

    # =========================================================================
    # BOILER CHARACTERIZATION — Online voltage→delivery curve learning
    # =========================================================================

    # (Inclusive lower bound, feed-forward anchor) in volts, in persisted order.
    BOILER_CURVE_BANDS = ((3.5, 3.5), (4.0, 5.0), (6.0, 7.0), (8.0, 9.0))

    def _boiler_curve_bin_idx(self, voltage):
        """Keep the original upper bands and exclude commands below minimum fire."""
        for i in range(self.BOILER_CURVE_BINS - 1, -1, -1):
            if voltage >= self.BOILER_CURVE_BANDS[i][0]:
                return i
        return -1

    def voltage_for_steam_rate(self, target_lbs_hr):
        """Invert the learned boiler curve to find the voltage that produces target_lbs_hr.

        Falls back to the linear MAX_CAPACITY model if the curve is untrained.
        """
        # Check if any bin is trained
        any_trained = any(
            c >= self.BOILER_CURVE_MIN_SAMPLES and v > 0
            for c, v in zip(self.boiler_curve_counts, self.boiler_curve))

        if not any_trained:
            # Fallback: linear nameplate model
            return min(9.5, (target_lbs_hr / self.MAX_CAPACITY) * 10.0)

        # Walk bins low→high to find where target_lbs_hr falls
        for i in range(self.BOILER_CURVE_BINS):
            if self.boiler_curve_counts[i] < self.BOILER_CURVE_MIN_SAMPLES:
                continue
            if self.boiler_curve[i] <= 0:
                continue

            anchor_v = self.BOILER_CURVE_BANDS[i][1]

            if self.boiler_curve[i] >= target_lbs_hr:
                # Target falls at or below this bin's measured rate
                # Find previous trained bin for interpolation
                prev_rate = 0.0
                prev_v = 0.0
                for j in range(i - 1, -1, -1):
                    if (self.boiler_curve_counts[j] >= self.BOILER_CURVE_MIN_SAMPLES
                            and self.boiler_curve[j] > 0):
                        prev_rate = self.boiler_curve[j]
                        prev_v = self.BOILER_CURVE_BANDS[j][1]
                        break

                if self.boiler_curve[i] == prev_rate:
                    return anchor_v

                frac = ((target_lbs_hr - prev_rate)
                        / (self.boiler_curve[i] - prev_rate))
                return min(9.5, prev_v + frac * (anchor_v - prev_v))

        # Target exceeds all learned bins — clamp to max
        return 9.5

    def get_effective_max_capacity(self):
        """Return the best estimate of max steam delivery (lbs/hr).

        Uses the highest trained boiler curve bin if available,
        falls back to CHI-corrected nameplate.
        """
        trained_vals = [
            v for v, c in zip(self.boiler_curve, self.boiler_curve_counts)
            if c >= self.BOILER_CURVE_MIN_SAMPLES and v > 0]
        if trained_vals:
            return max(trained_vals)
        # Fallback: CHI-corrected nameplate
        return self.MAX_CAPACITY * self.chi_ema

    def run_diagnostics(self):
        self.chi_eligible = False
        self.chi_instant = 0.0
        self.calc_steam_mass = (self.steam_voltage / 10.0) * self.MAX_CAPACITY

        cfm_nat = self._effective_infiltration_cfm()

        vent_mass_factor = ((self.supply_flow * 0.5886) * 60 * self.RHO) / 7000.0
        infil_mass_factor = (cfm_nat * 60 * self.RHO) / 7000.0

        self.calc_loss_vent = vent_mass_factor * max(0, self.room_w - self.supply_w)
        self.calc_loss_infil = infil_mass_factor * max(0, self.room_w - self.outdoor_w)

        diag_dt_s = float(getattr(self, "dt", 5.0))
        diag_dt_s = diag_dt_s if (math.isfinite(diag_dt_s) and 0.0 < diag_dt_s <= 120.0) else 5.0
        if getattr(self, "refill_freeze_ticks", 0) > 0:
            self._curve_refill_recover_sec = self.BOILER_CURVE_REFILL_SETTLE_SEC
        elif getattr(self, "_curve_refill_recover_sec", 0.0) > 0.0:
            self._curve_refill_recover_sec = max(0.0, self._curve_refill_recover_sec - diag_dt_s)

        self._last_measured_steam = 0.0
        # Recovery may bypass ignition stasis. Keep this observation separate
        # from the ignition latch and the eligibility of control-loop learning.
        self.boil_status = "UNCONFIRMED" if self.steam_voltage > 0 else "COLD"
        if self.boil_achieved and self.steam_voltage > 1.0:
            self.boil_status = "BOILING"

            dry_air_mass_lbs_hr = (self.supply_flow * 0.5886) * 60 * self.RHO
            theo_grains = self.calc_steam_mass * (7000 / 60)
            actual_grains = (self.duct_w - self.supply_w) * dry_air_mass_lbs_hr / 60.0

            # CHI Gating strictly evaluated off physical boil state
            if (theo_grains > 100 and self.boil_achieved and not self.stasis_active
                    and all(math.isfinite(v) for v in (actual_grains, theo_grains, self.supply_flow))
                    and self.supply_flow > 0):
                self.chi_eligible = True
                self.chi_instant = actual_grains / theo_grains
                self.chi_instant = max(0.0, min(2.0, self.chi_instant))
                self.chi_ema = (self.chi_alpha * self.chi_instant) + ((1 - self.chi_alpha) * self.chi_ema)

                # --- Boiler Curve Learning (steady-state settling gate) ---
                # Convert actual grains/min delivery to lbs/hr
                actual_lbs_hr = actual_grains * 60.0 / 7000.0
                self._last_measured_steam = actual_lbs_hr

                bin_idx = self._boiler_curve_bin_idx(self.steam_voltage)
                if bin_idx >= 0:
                    last_bin = getattr(self, "_curve_last_bin", -1)
                    dwell = getattr(self, "_curve_bin_dwell_sec", 0.0)
                    req = getattr(self, "_curve_settle_required_sec", 0.0)
                    dt_s = float(getattr(self, "dt", 5.0))
                    dt_s = dt_s if (math.isfinite(dt_s) and 0.0 < dt_s <= 120.0) else 5.0
                    if bin_idx != last_bin:
                        remaining = max(0.0, req - dwell)
                        if last_bin == -1:
                            new_req = 0.0
                        elif last_bin == -2 or bin_idx > last_bin:
                            new_req = max(self.BOILER_CURVE_RAMP_UP_SETTLE_SEC, remaining)
                        else:
                            new_req = max(self.BOILER_CURVE_STEP_DOWN_SETTLE_SEC, remaining)
                        self._curve_last_bin = bin_idx
                        self._curve_settle_required_sec = new_req
                        self._curve_bin_dwell_sec = 0.0
                    else:
                        self._curve_bin_dwell_sec = dwell + dt_s

                    if (
                        actual_lbs_hr > 0
                        and self._curve_bin_dwell_sec >= self._curve_settle_required_sec
                        and getattr(self, "refill_freeze_ticks", 0) == 0
                        and getattr(self, "_curve_refill_recover_sec", 0.0) <= 0.0
                    ):
                        count = self.boiler_curve_counts[bin_idx]
                        a = 1.0 / (count + 1) if count < self.BOILER_CURVE_MIN_SAMPLES else self.boiler_curve_alpha
                        self.boiler_curve[bin_idx] += a * (actual_lbs_hr - self.boiler_curve[bin_idx])
                        self.boiler_curve_counts[bin_idx] = min(count + 1, 0xffffffff)
                else:
                    self._curve_last_bin = -2
                    self._curve_bin_dwell_sec = 0.0
                    self._curve_settle_required_sec = 0.0

            else:
                self.chi_instant = 0.0
                self._curve_last_bin = -2
                self._curve_bin_dwell_sec = 0.0
                self._curve_settle_required_sec = 0.0
        else:
            self._curve_last_bin = -2
            self._curve_bin_dwell_sec = 0.0
            self._curve_settle_required_sec = 0.0

        # Use live measured delivery (or interpolated learned curve) for net moisture flux instead of linear V/10.
        if self.steam_voltage <= 0.0:
            effective_steam = 0.0
        elif self._last_measured_steam > 0.0:
            effective_steam = self._last_measured_steam
        else:
            expected_curve = self._expected_steam_at_voltage(self.steam_voltage)
            effective_steam = expected_curve if expected_curve > 0.0 else self.calc_steam_mass
        self.calc_effective_steam = effective_steam
        self.calc_flux = effective_steam - (self.calc_loss_vent + self.calc_loss_infil)
        if hasattr(self, "_physics_rolling") and all(
            math.isfinite(v)
            for v in (effective_steam, self.calc_loss_vent, self.calc_loss_infil, self.calc_flux)
        ):
            self._physics_rolling.append(
                (effective_steam, self.calc_loss_vent, self.calc_loss_infil, self.calc_flux)
            )
        self._update_adaptive_leakage()

        if self.tick_counter % 60 == 0:
            self._checkpoint_learning()

    def update_economy_advisory(self):
        """Observe periods where active steaming is not producing useful net flux.

        This is intentionally advisory only. It publishes enough state for HA
        history to answer, after a week, whether target reduction should be
        promoted into the control loop.
        """
        cfm = max(0.0, self.supply_flow * 0.5886)
        dry_air_lbs_hr = cfm * 60.0 * self.RHO
        outdoor_delta_grains = self.outdoor_w - self.room_w
        self.economy_passive_import_lbs_hr = (
            dry_air_lbs_hr * max(0.0, outdoor_delta_grains) / 7000.0
        )
        self.economy_passive_export_lbs_hr = (
            dry_air_lbs_hr * max(0.0, -outdoor_delta_grains) / 7000.0
        )

        active_steam = self.steam_voltage > 0.1
        room_deficit = self.target_room_dp - self.room_dp
        useful_demand = room_deficit > 0.2
        self.economy_steaming_active = active_steam
        self.economy_useful_demand = useful_demand
        self.economy_passive_import_candidate = (
            useful_demand
            and self.economy_passive_import_lbs_hr >= 0.05
            and self.outdoor_dp <= (self.target_room_dp + 0.5)
        )
        negative_net = self.calc_flux <= 0.0
        severe_negative_net = self.calc_flux <= -0.5
        recovering = self.calc_flux > 0.25

        if active_steam and useful_demand and negative_net:
            self.economy_negative_streak_sec += self.dt
        else:
            self.economy_negative_streak_sec = 0.0

        if active_steam and useful_demand and severe_negative_net:
            self.economy_severe_streak_sec += self.dt
        else:
            self.economy_severe_streak_sec = 0.0

        if active_steam and recovering:
            self.economy_recovery_streak_sec += self.dt
        else:
            self.economy_recovery_streak_sec = 0.0

        self.economy_advisory_active = self.economy_negative_streak_sec >= 900.0
        self.economy_advisory_severe = self.economy_severe_streak_sec >= 900.0

        if self.economy_advisory_severe:
            self.economy_advisory_reason = "SEVERE_NEGATIVE_NET_FLUX"
            self.economy_advisory_target_delta = -1.0
        elif self.economy_advisory_active:
            self.economy_advisory_reason = "NEGATIVE_NET_FLUX"
            self.economy_advisory_target_delta = -0.5
        elif self.economy_negative_streak_sec > 0.0:
            self.economy_advisory_reason = "EVALUATING_NEGATIVE_NET_FLUX"
            self.economy_advisory_target_delta = 0.0
        elif self.economy_recovery_streak_sec >= 900.0:
            self.economy_advisory_reason = "RECOVERED"
            self.economy_advisory_target_delta = 0.0
        else:
            self.economy_advisory_reason = "CLEAR"
            self.economy_advisory_target_delta = 0.0

    def reported_state(self):
        if self.fsm_state in ("ACTIVE_CRUISE", "TURBO_PENDING", "ACTIVE_TURBO"):
            if self.recovery.state != "NORMAL" or self.recovery.cap == 0:
                return "DUCT_LIMITED" if self.steam_voltage > 0 else "DUCT_HOLD"
        return self.fsm_state

    def publish_telemetry(self):
        self.calc_steam_mass = (self.steam_voltage / 10.0) * self.MAX_CAPACITY
        if self.fsm_state == "FAULT":
            self.boil_status = "UNKNOWN"
        elif self.steam_voltage <= 0:
            self.boil_status = "COLD"
        struct_vel = self.calc_structure_velocity()

        rolling = getattr(self, "_physics_rolling", None)
        if rolling:
            n_roll = len(rolling)
            eff_avg = sum(row[0] for row in rolling) / n_roll
            vent_avg = sum(row[1] for row in rolling) / n_roll
            infil_avg = sum(row[2] for row in rolling) / n_roll
            flux_avg = sum(row[3] for row in rolling) / n_roll
        else:
            eff_avg = getattr(self, "calc_effective_steam", 0.0)
            vent_avg = getattr(self, "calc_loss_vent", 0.0)
            infil_avg = getattr(self, "calc_loss_infil", 0.0)
            flux_avg = getattr(self, "calc_flux", 0.0)
        leakage_base_m3h = round(getattr(self, "natural_infiltration_cfm", 30.0) / 0.5886, 1)
        leakage_m3h = round(self._effective_leakage_m3_h(), 1)
        wind_factor = (
            1.0
            if getattr(self, "adaptive_leakage_pinned", False)
            else round(getattr(self, "leakage_wind_factor", 1.0), 3)
        )
        wind_mph = getattr(self, "wind_speed_mph", math.nan)
        eff_duty = round(getattr(self, "effective_duty_factor", self.SUSTAINED_DUTY_FACTOR), 3)
        if getattr(self, "adaptive_leakage_pinned", False):
            leakage_source = "configured"
        elif getattr(self, "adaptive_leakage_windows", 0) > 0:
            leakage_source = "adaptive"
        else:
            leakage_source = "prior"

        payload = {
            "published_at": time.time(),
            "airflow_shadow_v": airflow_shadow(self.shadow_flow_samples, time.monotonic(),
                                              getattr(self, "supply_flow", math.nan),
                                              getattr(self, "raw_duct_rh", math.nan), self.steam_voltage),
            "recovery": dict(state=self.recovery.state, reason=self.recovery.reason,
                             remaining_s=round(self.recovery.remaining), reference_m3h=self.recovery.reference,
                             cap_v=self.recovery.cap),
            "fsm": {
                "state": self.reported_state(),
                "mode": self.fsm_state,
                "fault": self.fault_reason,
            },
            "process": {
                "user_target": round(self.target_room_dp, 2),
                "effective_target": round(
                    getattr(self, "effective_target_dp", self.target_room_dp)
                    if math.isfinite(getattr(self, "effective_target_dp", self.target_room_dp))
                    and getattr(self, "effective_target_dp", self.target_room_dp) > 0.0
                    else self.target_room_dp,
                    2,
                ),
                "eco_target_active": bool(getattr(self, "eco_target_active", False)),
                "eco_target_delta_f": round(
                    (
                        getattr(self, "effective_target_dp", self.target_room_dp)
                        if getattr(self, "eco_target_active", False)
                        else self.target_room_dp
                    )
                    - self.target_room_dp,
                    2,
                ),
                "eco_target_reason": getattr(self, "eco_target_reason", "NONE"),
                "eco_target_last_transition": getattr(self, "eco_target_last_transition", "NONE"),
                "eco_target_prev_dp": (
                    round(self.eco_target_prev_dp, 2)
                    if getattr(self, "eco_target_prev_dp", None) is not None
                    else None
                ),
                "is_infeasible": self.is_target_infeasible,
                "max_achievable": round(self.max_achievable_dp, 2),
                "max_achievable_dp": round(self.max_achievable_dp, 2),
                "room_deficit": round(self.target_room_dp - self.room_dp, 2), # Now strictly User Target
                "duct_target": round(self.target_duct_dp, 2),
                "structure_velocity": round(struct_vel, 2),
                "stasis_active": self.stasis_active,
                "duct_derivative": round(self.duct_derivative, 2),
                "is_boiling": self.boil_achieved
            },
            "psychrometrics": {
                "room_dp": round(self.room_dp, 2) if hasattr(self, 'room_dp') else 0.0,
                "room_avg_rh": round(self.room_rh_avg, 2) if hasattr(self, 'room_rh_avg') else 0.0,
                "room_avg_temp": round(self.room_temp_avg, 1) if hasattr(self, 'room_temp_avg') else 0.0,
                "pre_steam_dp": round(self.supply_dp, 2) if hasattr(self, 'supply_dp') else 0.0,
                "post_steam_dp": round(self.duct_dp, 2) if hasattr(self, 'duct_dp') else 0.0,
                "supply_flow_m3_h": getattr(self, "supply_flow", None),
                "inputs_current": getattr(self, "forecast_inputs_current", False),
                "duct_temp_c": ((self.duct_t - 32) / 1.8
                                if DeliveryObserver._finite(getattr(self, "duct_t", None)) else None),
                "outdoor_dp": round(self.outdoor_dp, 2),
                "bypass_state": self.bypass_state,
                "duct_temp_fallback_active": self.duct_temp_fallback_active,
            },
            "io": {
                "steam_volts": round(self.steam_voltage, 2),
                "steam_mass": round(self.calc_steam_mass, 2) if hasattr(self, 'calc_steam_mass') else 0.0,
                "expected_steam_lbs_hr": round(self._expected_steam_at_voltage(self.steam_voltage), 2),
            },
            "physics": {
                "flux_net": round(self.calc_flux, 2) if hasattr(self, 'calc_flux') else 0.0,
                "loss_vent": round(self.calc_loss_vent, 2) if hasattr(self, 'calc_loss_vent') else 0.0,
                "loss_infil": round(self.calc_loss_infil, 2) if hasattr(self, 'calc_loss_infil') else 0.0,
                "effective_steam_lbs_hr": (
                    round(self.calc_effective_steam, 2) if hasattr(self, "calc_effective_steam") else 0.0
                ),
                "flux_net_avg": round(flux_avg, 2),
                "loss_vent_avg": round(vent_avg, 2),
                "loss_infil_avg": round(infil_avg, 2),
                "effective_steam_avg": round(eff_avg, 2),
                "leakage_m3_h": leakage_m3h,
                "leakage_base_m3_h": leakage_base_m3h,
                "leakage_wind_factor": wind_factor,
                "wind_speed_mph": round(wind_mph, 1) if math.isfinite(wind_mph) else None,
                "effective_duty_factor": eff_duty,
                "leakage_source": leakage_source,
                "leakage_windows": getattr(self, "adaptive_leakage_windows", 0),
            },
            "advisory": {
                "economy_active": self.economy_advisory_active,
                "economy_severe": self.economy_advisory_severe,
                "steaming_active": self.steam_voltage > 0.1,
                "useful_demand": self.economy_useful_demand,
                "passive_import_candidate": self.economy_passive_import_candidate,
                "passive_import_lbs_hr": round(self.economy_passive_import_lbs_hr, 3),
                "passive_export_lbs_hr": round(self.economy_passive_export_lbs_hr, 3),
                "economy_reason": self.economy_advisory_reason,
                "negative_net_minutes": round(self.economy_negative_streak_sec / 60.0, 1),
                "severe_negative_minutes": round(self.economy_severe_streak_sec / 60.0, 1),
                "recovery_minutes": round(self.economy_recovery_streak_sec / 60.0, 1),
                "suggested_target_delta": round(self.economy_advisory_target_delta, 1),
            },
            "fan_optimizer": {
                "enabled": getattr(self, "fan_optimizer_enabled", False),
                "recommended": getattr(self, "fan_optimizer_recommended", "Medium"),
                "net_low_lb_h": round(getattr(self, "fan_net_low_lb_h", 0.0), 3),
                "net_medium_lb_h": round(getattr(self, "fan_net_medium_lb_h", 0.0), 3),
                "net_high_lb_h": round(getattr(self, "fan_net_high_lb_h", 0.0), 3),
                "owned_high": bool(getattr(self, "fan_optimizer_owned_high", False)),
                "reason": getattr(self, "fan_optimizer_reason", "UNINITIALIZED"),
            },
            "health": {
                "math_revision": 2,
                "chi_eligible": getattr(self, "chi_eligible", False),
                "boil_status": getattr(self, 'boil_status', "COLD"),
                "chi_ratio": round(self.chi_instant, 3) if getattr(self, "chi_eligible", False) else None,
                "chi_ema": round(self.chi_ema, 3),
                "boiler_curve": [round(v, 3) for v in self.boiler_curve],
                "boiler_curve_samples": list(self.boiler_curve_counts),
                "effective_max_capacity": round(self.get_effective_max_capacity(), 3),
                "measured_steam_lbs_hr": (round(self._last_measured_steam, 3)
                                          if getattr(self, "chi_eligible", False) else None),
                "production_efficiency": round(
                    (self._last_measured_steam / self.calc_steam_mass * 100.0)
                    if self.calc_steam_mass > 0.1 and getattr(self, '_last_measured_steam', 0.0) > 0.0
                    else 0.0, 1
                )
            }
        }

        def strict(value):
            if isinstance(value, dict): return {key: strict(item) for key, item in value.items()}
            if isinstance(value, list): return [strict(item) for item in value]
            if isinstance(value, float) and not math.isfinite(value): return None
            return value
        self.call_service("mqtt/publish", topic="hapsic/telemetry/state",
                          payload=json.dumps(strict(payload), allow_nan=False))


class TrackedHapsicController(HapsicController):
    """Experimental transport. Do not deploy without qualified device completion."""

    def _dispatch_output_locked(self, brightness):
        """Callbacks enqueue only; the serialized controller owns all bookkeeping."""
        generation = self.output_commands.sent(brightness)
        results = self._output_results

        def completed(result):
            # HA completion is never promoted to qualified device completion.
            success = isinstance(result, dict) and result.get("success") is True
            results.put((generation, success))

        service = "light/turn_on" if brightness else "light/turn_off"
        data = {"brightness": brightness} if brightness else {}
        try:
            self.call_service(service, entity_id=self.SHELLY_LIGHT_ENTITY,
                              callback=completed, hass_timeout=10, **data)
        except Exception:
            self.output_commands.uncertain = True
            raise

    def reconcile_output(self):
        with self._output_lock:
            self._reconcile_output_locked()

    def _reconcile_output_locked(self):
        while True:
            try:
                generation, success = self._output_results.get_nowait()
            except queue.Empty:
                break
            self.output_commands.acknowledge(generation, success)
            if not success:
                self.output_commands.uncertain = True
        self.output_commands.poll()
        try:
            report = self.get_state(self.SHELLY_LIGHT_ENTITY, attribute="all")
            if not isinstance(report, dict):
                raise ValueError("Output report has no provenance")
            identity = report["last_reported"]
            stamp = datetime.fromisoformat(identity)
            if stamp.tzinfo is None:
                raise ValueError("Output timestamp has no timezone")
            reported_at = time.monotonic() - (time.time() - stamp.timestamp())
            if report["state"] == "off":
                brightness = 0
            elif report["state"] == "on":
                # The ON state is a hazard independently of its brightness data.
                if (self.output_commands.requested_brightness == 0
                        and 0 <= time.monotonic() - reported_at <= 60):
                    self.output_commands.uncertain = True
                brightness = report.get("attributes", {}).get("brightness")
                if type(brightness) is not int or not 0 < brightness <= 255:
                    raise ValueError("ON report cannot qualify as OFF")
            else:
                raise ValueError("Output state unavailable")
            self.output_commands.observe(brightness, identity, reported_at)
        except Exception:
            # Report failures must not prevent deadline checks or OFF dispatch.
            self.output_commands.reported_brightness = None
            self.output_commands.off_since = None
