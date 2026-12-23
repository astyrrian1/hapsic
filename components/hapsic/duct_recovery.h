#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>

namespace esphome::hapsic {

enum class RecoveryMode : uint8_t { NORMAL, DRYING, MINIMUM_FIRE, AIRFLOW_HOLD, LIMITED_FIRE, RETRY_BACKOFF };

struct RecoveryCheckpoint {
  RecoveryMode mode = RecoveryMode::NORMAL;
  float reference = 0;
};

// All times are monotonic seconds. A missing source report is represented by NaN.
struct DuctRecovery {
  RecoveryCheckpoint record{};
  double deadline = 0, last_tick = NAN, last_report = NAN, dry_since = NAN, lift_since = NAN, run_since = NAN;
  double lifted_run_since = NAN;
  bool was_high = false;
  float remaining = 0, cap = 9.5f;
  const char *reason = "NORMAL";

  const char *name() const {
    switch (record.mode) {
      case RecoveryMode::NORMAL:
        return "NORMAL";
      case RecoveryMode::DRYING:
        return "DRYING";
      case RecoveryMode::MINIMUM_FIRE:
        return "MINIMUM_FIRE";
      case RecoveryMode::AIRFLOW_HOLD:
        return "AIRFLOW_HOLD";
      case RecoveryMode::LIMITED_FIRE:
        return "LIMITED_FIRE";
      case RecoveryMode::RETRY_BACKOFF:
        return "RETRY_BACKOFF";
    }
    return "INVALID";
  }

  void step(double now, float rh, float flow, double report, bool enabled, bool demand, float ceiling,
            bool was_firing) {
    if (!(now - last_tick >= 0 && now - last_tick <= 30 && report - last_report >= 0 && report - last_report <= 30))
      dry_since = lift_since = run_since = lifted_run_since = NAN;
    last_tick = now;
    last_report = report;
    const bool fresh =
        now - report >= 0 && now - report <= 30 && rh >= 0 && rh <= 100 && std::isfinite(flow) && flow >= 20;
    const bool high = rh >= 88;
    auto &mode = record.mode;
    const bool limited = mode == RecoveryMode::LIMITED_FIRE;
    if (high && (limited || (mode == RecoveryMode::AIRFLOW_HOLD && !was_high)))
      mode = RecoveryMode::RETRY_BACKOFF;
    was_high = high;
    if (high) {
      deadline = now + (mode == RecoveryMode::RETRY_BACKOFF ? 1800 : 300);
      if (mode == RecoveryMode::NORMAL)
        mode = RecoveryMode::DRYING;
    }
    const bool trial = mode == RecoveryMode::MINIMUM_FIRE || mode == RecoveryMode::LIMITED_FIRE;
    const bool interrupted = !(enabled && fresh && demand && ceiling >= 3.5f);
    if (trial && (high || (was_firing && ceiling < 3.5f) || (limited && (rh >= 80 || interrupted)))) {
      mode = RecoveryMode::AIRFLOW_HOLD;
      if (std::isfinite(flow) && flow >= 20)
        record.reference = flow;
      deadline = now + 300;
    } else if (mode == RecoveryMode::MINIMUM_FIRE && was_firing && interrupted) {
      // A firing minimum-fire trial that stops must re-enter DRYING rather than leaving
      // MINIMUM_FIRE open for an immediate next-tick restart without cooldown or dry RH.
      mode = RecoveryMode::DRYING;
      record.reference = 0;
      deadline = std::max(deadline, now + 300);
      dry_since = run_since = lifted_run_since = NAN;
    }

    auto since = [now](double start, bool condition) { return condition ? (std::isnan(start) ? now : start) : NAN; };
    auto qualified = [report](double start) { return report - start >= 60; };
    bool dry = enabled && fresh && rh < 80;
    bool lifted = enabled && fresh && record.reference > 0 && flow * 100 >= record.reference * 115;
    dry_since = since(dry_since, dry);
    lift_since = since(lift_since, lifted);
    const bool running = dry && was_firing && demand && ceiling >= 3.5f && trial;
    run_since = since(run_since, running);
    lifted_run_since = since(lifted_run_since, running && lifted);
    const bool same_flow = mode == RecoveryMode::AIRFLOW_HOLD && !qualified(lift_since);
    remaining = std::max(0.0, deadline + (same_flow ? 300 : 0) - now);
    cap = 0;
    reason = name();
    if (mode == RecoveryMode::NORMAL) {
      cap = 9.5f;
      return;
    }
    if (!enabled || !fresh) {
      reason = enabled ? "STALE_INPUT" : "INTERLOCK";
      return;
    }
    if (remaining) {
      reason = same_flow || mode == RecoveryMode::RETRY_BACKOFF ? "RETRY_TIMER" : "DRYING_TIMER";
      return;
    }
    if (!demand || !(ceiling >= 3.5f)) {
      reason = "DEMAND_OR_CEILING";
      return;
    }
    if (mode == RecoveryMode::DRYING || mode == RecoveryMode::AIRFLOW_HOLD || mode == RecoveryMode::RETRY_BACKOFF) {
      if (!qualified(dry_since)) {
        reason = "DRY_RH_REQUIRED";
        return;
      }
      if (mode == RecoveryMode::DRYING)
        record.reference = flow;
      mode = same_flow || mode == RecoveryMode::RETRY_BACKOFF ? RecoveryMode::LIMITED_FIRE : RecoveryMode::MINIMUM_FIRE;
    }
    if (qualified(lifted_run_since) || report - run_since >= 300) {
      mode = RecoveryMode::NORMAL;
      record.reference = 0;
    }
    cap = 3.5f;
    reason = mode == RecoveryMode::LIMITED_FIRE ? "LIMITED_FIRE" : "MINIMUM_FIRE";
  }
};
}  // namespace esphome::hapsic
