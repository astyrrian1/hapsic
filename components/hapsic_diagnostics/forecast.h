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
  double volume_m3, uptake, leakage_m3_h, duct_temp_c;
};

inline std::string forecast_json(const ForecastInput &x) {
  constexpr double rho = 1.041, pressure = 88.6;
  const bool bounded = !std::isnan(x.lower_kg_h) || !std::isnan(x.upper_kg_h);
  constexpr auto invalid = R"({"status":"unavailable","eta_h":null})";
  for (double t : {x.room_c, x.target_c, x.inlet_c, x.outside_c, x.duct_temp_c})
    if (!(t >= -80 && t <= 70))
      return invalid;
  if (!(x.flow_m3_h >= 20 && x.flow_m3_h <= 10000 && x.volume_m3 > 0 && x.volume_m3 <= 100000 && x.uptake >= 1 &&
        x.uptake <= 100 && x.leakage_m3_h >= 0 && x.leakage_m3_h <= 10000 && std::abs(x.delivery_kg_h) <= 100) ||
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
  const double tau = x.volume_m3 * x.uptake / (x.flow_m3_h + x.leakage_m3_h);
  const auto equilibrium = [&](double rate) -> double {
    const double w = (rate + vent * inlet + leak * outside) / (vent + leak);
    if (w <= 0)
      return NAN;
    const double a = std::log(pressure * w / (0.62198 + w) / 0.61121);
    return 243.04 * a / (17.625 - a);
  };
  const auto arrival = [&](double rate) { return tau * std::log1p((needed - loss) / (rate - needed)); };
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
  field("limit_c", equilibrium(x.delivery_kg_h));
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
    if (bounded) {
      field("earliest_h", arrival(x.upper_kg_h));
      field("latest_h", arrival(x.lower_kg_h));
    }
  }
  field("eta_h", eta);
  s << "\"status\":\"" << status << "\"}";
  return s.str();
}

}  // namespace hapsic_diagnostics
}  // namespace esphome
