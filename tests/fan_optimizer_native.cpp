// Native C++ parity test for built-in Low(290) <-> Medium(355) mass-balance fan optimizer.
#include <cassert>
#include <cmath>
#include <iostream>
#include <string>
#define private public
#include "components/hapsic/hapsic.h"
#undef private

int main() {
  using namespace esphome::hapsic;
  HapsicController c;
  c.max_capacity_ = 4.61f * 0.453592f;
  c.boiler_curve_[0] = 2.64f;
  c.boiler_curve_[1] = 3.18f;
  c.boiler_curve_[2] = 3.70f;
  c.boiler_curve_[3] = 3.90f;
  for (int i = 0; i < 4; ++i)
    c.boiler_curve_counts_[i] = 1000;

  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c.room_w_ = MagnusTetens::calculate((70.0f - 32.0f) * 5.0f / 9.0f, 46.0f, c.P_ATM).mixing_ratio_g_kg;
  c.outdoor_w_ = MagnusTetens::calculate((32.0f - 32.0f) * 5.0f / 9.0f, 60.0f, c.P_ATM).mixing_ratio_g_kg;

  // Case 1: Warm, dry inlet (66F, 35% RH) -> Low(290) absorbs full capacity -> recommends Low
  c.supply_flow_ = 355.0f;
  c.supply_t_ = (66.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 35.0f;
  c.ema_duct_temp_ = (68.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  std::string rec1 = c.evaluate_optimal_fan_speed("Medium");
  assert(c.fan_net_low_lb_h_ > c.fan_net_medium_lb_h_);
  assert(rec1 == "Low");

  // Case 2: Cool, moist inlet (59F, 58% RH) -> Low(290) is choked -> recommends Medium
  c.supply_flow_ = 290.0f;
  c.supply_t_ = (59.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 58.0f;
  c.ema_duct_temp_ = (60.5f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  std::string rec2 = c.evaluate_optimal_fan_speed("Low");
  assert(c.fan_net_medium_lb_h_ > c.fan_net_low_lb_h_ + 0.15f);
  assert(rec2 == "Medium");

  // Case 3: Low startup plume saturation rescues to Medium immediately (even inside dwell)
  std::string actuated;
  c.set_fan_speed_callback([&](const char *speed) { actuated = speed; });
  c.supply_flow_ = 290.0f;
  c.extract_flow_ = 290.0f;
  c.bypass_pct_ = 0.0f;
  c.supply_t_ = (61.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 43.0f;
  c.ema_duct_temp_ = (63.5f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.steam_voltage_ = 0.0f;
  c.startup_pulse_lb_h_ = 5.0f;
  c.tick_counter_ = 200;
  c.fan_optimizer_last_switch_ticks_ = 190;
  c.run_fan_optimizer();
  assert(actuated == "Medium");

  std::cout << "FAN_OPTIMIZER_PARITY_OK\n";
  return 0;
}
