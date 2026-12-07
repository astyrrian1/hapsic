#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>

namespace esphome::hapsic {

enum class RecoveryMode : uint8_t { NORMAL, DRYING, MINIMUM_FIRE, AIRFLOW_HOLD };

struct RecoveryCheckpoint {
  RecoveryMode mode = RecoveryMode::NORMAL;
  float reference = 0;
};

// All times are monotonic seconds. A missing source report is represented by NaN.
struct DuctRecovery {
  RecoveryCheckpoint record{};
  double deadline = 0, last_tick = NAN, last_report = NAN, dry_since = NAN, lift_since = NAN, run_since = NAN;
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
    }
    return "INVALID";
  }

  void step(double now, float rh, float flow, double report, bool enabled, bool demand, float ceiling,
            bool was_firing) {
    if (!(now - last_tick >= 0 && now - last_tick <= 30 && report - last_report >= 0 && report - last_report <= 30))
      dry_since = lift_since = run_since = NAN;
    last_tick = now;
    last_report = report;
    const bool fresh =
        now - report >= 0 && now - report <= 30 && rh >= 0 && rh <= 100 && std::isfinite(flow) && flow >= 20;
    const bool high = rh >= 88;
    auto &mode = record.mode;
    if (high) {
      deadline = now + 300;
      if (mode == RecoveryMode::NORMAL)
        mode = RecoveryMode::DRYING;
    }
    if (mode == RecoveryMode::MINIMUM_FIRE && (high || (was_firing && ceiling < 3.5f))) {
      mode = RecoveryMode::AIRFLOW_HOLD;
      if (std::isfinite(flow) && flow >= 20)
        record.reference = flow;
      deadline = now + 300;
    }

    auto since = [now](double start, bool condition) { return condition ? (std::isnan(start) ? now : start) : NAN; };
    auto qualified = [report](double start) { return report - start >= 60; };
    bool dry = enabled && fresh && rh < 80;
    bool lifted = enabled && fresh && record.reference > 0 && flow * 100 >= record.reference * 115;
    dry_since = since(dry_since, dry);
    lift_since = since(lift_since, lifted);
    run_since = since(run_since,
                      dry && lifted && was_firing && demand && ceiling >= 3.5f && mode == RecoveryMode::MINIMUM_FIRE);
    remaining = std::max(0.0, deadline - now);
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
    if (remaining || !demand || !(ceiling >= 3.5f)) {
      reason = remaining ? "DRYING_TIMER" : "DEMAND_OR_CEILING";
      return;
    }
    if (mode == RecoveryMode::DRYING || mode == RecoveryMode::AIRFLOW_HOLD) {
      if (!qualified(dry_since)) {
        reason = "DRY_RH_REQUIRED";
        return;
      }
      if (mode == RecoveryMode::AIRFLOW_HOLD && !qualified(lift_since)) {
        reason = "AIRFLOW_INCREASE_REQUIRED";
        return;
      }
      if (mode == RecoveryMode::DRYING)
        record.reference = flow;
      mode = RecoveryMode::MINIMUM_FIRE;
    }
    if (qualified(run_since)) {
      mode = RecoveryMode::NORMAL;
      record.reference = 0;
    }
    cap = 3.5f;
    reason = "MINIMUM_FIRE";
  }
};
}  // namespace esphome::hapsic
