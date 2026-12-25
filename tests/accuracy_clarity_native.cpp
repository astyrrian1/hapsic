// Native C++ parity harness for wind-modulated leakage, voltage-normalized observed duty cycle,
// and timestamped 60-minute OLS structure velocity.
#include <cmath>
#include <cstdio>
#include <iostream>
#define private public
#include "components/hapsic/hapsic.h"
#undef private

int main() {
  using namespace esphome::hapsic;

  // 1. Sherman-Grimsrud wind leakage factor across 6 regimes (including corrupt >150 mph)
  const float winds[] = {NAN, 0.0f, 5.0f, 15.0f, 35.0f, 200.0f};
  const float room_t_c = (69.2f - 32.0f) * 5.0f / 9.0f;
  const float out_t_c = (32.0f - 32.0f) * 5.0f / 9.0f;
  std::printf("{\"wind_factors\":[");
  for (int i = 0; i < 6; ++i) {
    float f = HapsicController::calc_wind_leakage_factor(winds[i], room_t_c, out_t_c);
    std::printf("%s%.6f", i ? "," : "", f);
  }
  std::printf("],\"wind_units\":{\"kmh\":%.6f,\"ms\":%.6f,\"kn\":%.6f,\"fps\":%.6f,\"bad_is_nan\":%s},",
              HapsicController::normalize_wind_speed_mph(24.14016f, "km/h"),
              HapsicController::normalize_wind_speed_mph(6.7056f, "m/s"),
              HapsicController::normalize_wind_speed_mph(13.0346f, "kn"),
              HapsicController::normalize_wind_speed_mph(22.0f, "ft/s"),
              std::isnan(HapsicController::normalize_wind_speed_mph(15.0f, "furlongs/fortnight")) ? "true" : "false");

  // 2. Voltage-normalized observed canister duty cycle (720 ticks, 20% refill dips + voltage step-down)
  HapsicController c_duty;
  c_duty.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c_duty.boil_achieved_ = true;
  c_duty.stasis_active_ = false;
  c_duty.duct_temp_fallback_active_ = false;
  c_duty.supply_flow_ = 356.0f;
  c_duty.room_dp_ = (46.5f - 32.0f) * 5.0f / 9.0f;
  c_duty.target_room_dp_ = (52.0f - 32.0f) * 5.0f / 9.0f;
  c_duty.effective_target_dp_ = c_duty.target_room_dp_;
  c_duty.boiler_curve_[1] = 2.6f;
  c_duty.boiler_curve_counts_[1] = 100;
  c_duty.boiler_curve_[3] = 4.8f;
  c_duty.boiler_curve_counts_[3] = 100;
  c_duty.steam_voltage_ = 8.5f;
  for (int i = 0; i < 720; ++i) {
    bool in_refill = (i % 100) >= 80;
    c_duty.last_measured_steam_ = in_refill ? 0.1f : 4.8f;
    c_duty.update_observed_duty_factor();
  }
  float duty_refill = c_duty.effective_duty_factor_;

  // Interlock fault (Zero Flow) must reset duty observer immediately even when update() returns early!
  c_duty.supply_flow_ = 0.0f;
  c_duty.execute_interlocks();
  float duty_after_interlock_fault = c_duty.effective_duty_factor_;
  int duty_count_after_fault = c_duty.duty_ratio_count_;

  // Legitimate voltage step-down (8.5V -> 4.5V at smooth 2.6 lb/h) must stay at 0.90!
  HapsicController c_step;
  c_step.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c_step.boil_achieved_ = true;
  c_step.stasis_active_ = false;
  c_step.duct_temp_fallback_active_ = false;
  c_step.supply_flow_ = 356.0f;
  c_step.room_dp_ = (46.5f - 32.0f) * 5.0f / 9.0f;
  c_step.target_room_dp_ = (52.0f - 32.0f) * 5.0f / 9.0f;
  c_step.boiler_curve_[1] = 2.6f;
  c_step.boiler_curve_counts_[1] = 100;
  c_step.boiler_curve_[3] = 4.8f;
  c_step.boiler_curve_counts_[3] = 100;
  for (int i = 0; i < 720; ++i) {
    c_step.steam_voltage_ = (i < 200) ? 8.5f : 4.5f;
    c_step.last_measured_steam_ = (i < 200) ? 4.8f : 2.6f;
    c_step.update_observed_duty_factor();
  }
  float duty_stepdown = c_step.effective_duty_factor_;
  std::printf(
      "\"duty_refill\":%.6f,\"duty_after_interlock_fault\":%.6f,\"duty_count_after_fault\":%d,"
      "\"duty_stepdown\":%.6f,",
      duty_refill, duty_after_interlock_fault, duty_count_after_fault, duty_stepdown);

  // 3. Timestamped 60-minute OLS structure velocity (cold start, refill ripple, and 20-min outage gap)
  HapsicController c_vel;
  for (int m = 0; m < 10; ++m) {
    c_vel.record_velocity_sample(((46.0f - 0.1f * m) - 32.0f) * 5.0f / 9.0f, 1000.0 + m * 60.0);
  }
  float cold_vel_f = c_vel.calc_structure_velocity() * 1.8f;

  HapsicController c_vel2;
  for (int m = 0; m < 60; ++m) {
    float dp_f = 46.0f + 0.01f * m;
    if (m == 59)
      dp_f -= 0.35f;
    c_vel2.record_velocity_sample((dp_f - 32.0f) * 5.0f / 9.0f, 1000.0 + m * 60.0);
  }
  float smooth_vel_f = c_vel2.calc_structure_velocity() * 1.8f;

  // Outage gap: 15 min at +0.60 F/hr, then 20-min outage, then 25 min continuing on exact +0.60 F/hr line
  HapsicController c_gap;
  for (int m = 0; m < 60; ++m) {
    if (m >= 15 && m < 35)
      continue;
    float dp_f = 46.0f + 0.01f * m;
    c_gap.record_velocity_sample((dp_f - 32.0f) * 5.0f / 9.0f, 2000.0 + m * 60.0);
  }
  float gap_vel_f = c_gap.calc_structure_velocity() * 1.8f;

  std::printf("\"cold_vel_f\":%.6f,\"smooth_vel_f\":%.6f,\"gap_vel_f\":%.6f}\n", cold_vel_f, smooth_vel_f, gap_vel_f);
  return 0;
}
