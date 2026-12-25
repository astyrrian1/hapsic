#pragma once

#include <cmath>
#include <iomanip>
#include <sstream>
#include <string>

namespace esphome {
namespace hapsic_diagnostics {

// The relay supplies one time-weighted SI observation. No access to actuators.
struct ForecastInput {
  double room_c, target_c, inlet_c, outside_c, flow_m3_h, delivery_kg_h, lower_kg_h, upper_kg_h;
  double volume_m3, uptake, leakage_m3_h, duct_temp_c, exchange_h;
};

inline std::string forecast_json(const ForecastInput &x) {
  constexpr double rho = 1.041, pressure = 88.6;
  const bool bounded = !std::isnan(x.lower_kg_h) || !std::isnan(x.upper_kg_h);
  constexpr auto invalid = R"({"status":"unavailable","eta_h":null})";
  for (double t : {x.room_c, x.target_c, x.inlet_c, x.outside_c, x.duct_temp_c})
    if (!(t >= -80 && t <= 70))
      return invalid;
  if (!(x.flow_m3_h >= 20 && x.flow_m3_h <= 10000 && x.volume_m3 > 0 && x.volume_m3 <= 100000 && x.uptake >= 1 &&
        x.uptake <= 100 && x.leakage_m3_h >= 0 && x.leakage_m3_h <= 10000 && std::abs(x.delivery_kg_h) <= 100 &&
        (x.exchange_h == 0 || (x.exchange_h >= 0.01 && x.exchange_h <= 168))) ||
      (bounded && !(x.lower_kg_h >= -100 && x.lower_kg_h <= x.delivery_kg_h && x.delivery_kg_h <= x.upper_kg_h &&
                    x.upper_kg_h <= 100)))
    return invalid;
  const auto ratio = [](double c, double rh = 1.0) {
    const double p = rh * 0.61121 * std::exp(17.625 * c / (243.04 + c));
    return 0.62198 * p / (pressure - p);
  };
  const double room = ratio(x.room_c), target = ratio(x.target_c), inlet = ratio(x.inlet_c),
               outside = ratio(x.outside_c), vent = rho * x.flow_m3_h, leak = rho * x.leakage_m3_h;
  const double loss = vent * (room - inlet) + leak * (room - outside);
  const double needed = vent * (target - inlet) + leak * (target - outside);
  const double air_tau = x.volume_m3 / (x.flow_m3_h + x.leakage_m3_h);
  const auto equilibrium = [&](double rate) -> double {
    const double w = (rate + vent * inlet + leak * outside) / (vent + leak);
    if (w <= 0)
      return NAN;
    const double a = std::log(pressure * w / (0.62198 + w) / 0.61121);
    return 243.04 * a / (17.625 - a);
  };
  const auto air_only_for = [&](double rate, double target_needed) {
    return air_tau * std::log1p((target_needed - loss) / (rate - target_needed));
  };
  const auto arrival_for = [&](double rate, double target_needed) {
    double left = air_only_for(rate, target_needed), right = left * x.uptake;
    if (x.exchange_h == 0 || x.uptake == 1)
      return right;
    const double a = 1 / air_tau, total = a + x.uptake / x.exchange_h;
    const double fast = (total + std::sqrt(std::fmax(0.0, total * total - 4 * a / x.exchange_h))) / 2;
    const double slow = a / (x.exchange_h * fast), weight = (a - slow) / (fast - slow);
    const double fraction = (target_needed - loss) / (rate - loss);
    for (int i = 0; i < 40; ++i) {
      const double mid = (left + right) / 2;
      const double rise = -weight * std::expm1(-fast * mid) - (1 - weight) * std::expm1(-slow * mid);
      if (rise < fraction)
        left = mid;
      else
        right = mid;
    }
    return right;
  };
  const auto air_only = [&](double rate) { return air_only_for(rate, needed); };
  const auto arrival = [&](double rate) { return arrival_for(rate, needed); };
  const double limit_c = equilibrium(x.delivery_kg_h);
  const char *status;
  double eta = NAN;
  std::ostringstream s;
  s << std::setprecision(15) << "{";
  const auto field = [&](const char *key, double value) {
    s << '"' << key << "\":";
    if (std::isfinite(value))
      s << value;
    else
      s << "null";
    s << ',';
  };
  field("limit_c", limit_c);
  field("loss_kg_h", loss);
  field("required_kg_h", needed);
  field("net_kg_h", x.delivery_kg_h - loss);
  field("duct_headroom_kg_h", vent * (ratio(x.duct_temp_c, 0.82) - inlet) - x.delivery_kg_h);
  if (bounded) {
    field("lower_c", equilibrium(x.lower_kg_h));
    field("upper_c", equilibrium(x.upper_kg_h));
  }
  if (x.room_c >= x.target_c) {
    status = "reached";
    eta = 0;
  } else if (bounded && needed > x.upper_kg_h + 1e-9)
    status = "unreachable";
  else if (bounded && needed >= x.lower_kg_h - 1e-9)
    status = "uncertain";
  else if (x.delivery_kg_h <= needed + 1e-9)
    status = "above_estimate";
  else if (arrival(x.delivery_kg_h) > 72)
    status = "beyond_horizon";
  else {
    status = "eta";
    eta = arrival(x.delivery_kg_h);
    field("air_only_h", air_only(x.delivery_kg_h));
    field("instant_storage_h", air_only(x.delivery_kg_h) * x.uptake);
    if (bounded) {
      field("earliest_h", arrival(x.upper_kg_h));
      field("latest_h", arrival(x.lower_kg_h));
    }
  }
  const bool shortfall_status = (std::string(status) == "above_estimate" || std::string(status) == "unreachable" ||
                                 std::string(status) == "uncertain");
  if (shortfall_status && x.delivery_kg_h <= needed + 1e-9) {
    field("target_shortfall_kg_h", std::fmax(0.0, needed - x.delivery_kg_h));
    double approach_eta_h = NAN;
    double approach_dp_c = NAN;
    if (std::isfinite(limit_c) && (x.delivery_kg_h - loss) > 0.02 && (limit_c - x.room_c) >= 0.25) {
      const double cand_c = x.room_c + 0.85 * (limit_c - x.room_c);
      const double cand_w = ratio(cand_c);
      const double cand_needed = vent * (cand_w - inlet) + leak * (cand_w - outside);
      if (cand_needed > loss + 1e-9 && x.delivery_kg_h > cand_needed + 1e-9) {
        const double t_app = arrival_for(x.delivery_kg_h, cand_needed);
        if (std::isfinite(t_app) && t_app > 0.0 && t_app <= 72.0) {
          approach_eta_h = t_app;
          approach_dp_c = cand_c;
        }
      }
    }
    field("approach_eta_h", approach_eta_h);
    field("approach_dp_c", approach_dp_c);
  }
  field("eta_h", eta);
  s << "\"status\":\"" << status << "\"}";
  return s.str();
}

}  // namespace hapsic_diagnostics
}  // namespace esphome
