// Native C++ verification of v2.12.0 adaptive anti-cycling and boiler-bin rules.
#include <cassert>
#include <cmath>
#include <iostream>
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

  // 1. Bin-0 3.5 V anchor
  assert(c.boiler_curve_bin_idx(3.49f) == -1);
  assert(c.boiler_curve_bin_idx(3.5f) == 0);
  assert(c.boiler_curve_bin_idx(4.0f) == 1);
  assert(std::abs(c.voltage_for_steam_rate(2.64f) - 3.5f) < 1e-4f);
  assert(std::abs(c.voltage_for_steam_rate(1.32f) - 1.75f) < 1e-4f);

  // 2. Phase 1 ASCT lockout prevents 10s short-cycle when ever_fired_ is true
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c.dt_ = 5.0f;
  c.supply_flow_ = 320.0f;
  c.supply_t_ = (62.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 48.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (64.0f - 32.0f) * 5.0f / 9.0f;
  c.duct_temp_ = c.ema_duct_temp_;
  c.duct_rh_ = 84.5f;
  c.raw_duct_rh_ = 84.5f;
  c.duct_dp_ = MagnusTetens::calculate(c.ema_duct_temp_, c.duct_rh_, c.P_ATM).dew_point_c;
  c.target_duct_dp_ = (60.0f - 32.0f) * 5.0f / 9.0f;
  c.boil_achieved_ = false;
  c.ever_fired_ = true;
  c.steam_voltage_ = 0.0f;
  c.zero_volt_ticks_ = 1;  // becomes 2 in execute_loop_b (< 60)
  c.integrator_b_ = 5.0f;
  c.execute_loop_b();
  assert(c.steam_voltage_ == 0.0f);
  assert(!c.stasis_active_);
  assert(std::abs(c.integrator_b_ - 5.0f) < 1e-5f);

  // 3. Ceiling curtailing Phase 1 strike marks boil_achieved_ = true
  c.ever_fired_ = false;
  c.boil_achieved_ = false;
  c.steam_voltage_ = 0.0f;
  c.duct_rh_ = 84.0f;
  c.raw_duct_rh_ = 84.0f;
  c.execute_loop_b();
  assert(c.steam_voltage_ >= 3.5f);
  assert(!c.stasis_active_);
  assert(c.boil_achieved_);

  // 4. Predictive RH taper & 80% early brake
  c.ever_fired_ = true;
  c.boil_achieved_ = true;
  c.steam_voltage_ = 7.0f;
  c.integrator_b_ = 200.0f;
  c.raw_duct_rh_ = 75.0f;
  c.duct_rh_ = 75.0f;
  c.last_raw_duct_rh_ = NAN;
  c.execute_loop_b();
  c.raw_duct_rh_ = 77.0f;
  c.duct_rh_ = 76.0f;
  float pre_i = c.integrator_b_;
  c.execute_loop_b();
  assert(std::abs(c.steam_voltage_ - 3.5f) < 1e-4f);
  assert(c.integrator_b_ <= pre_i + 1e-4f);
  c.raw_duct_rh_ = 81.0f;
  c.duct_rh_ = 78.0f;
  c.execute_loop_b();
  assert(c.steam_voltage_ == 0.0f);
  assert(c.anti_cycle_braked_);

  // 5. Adaptive startup pulse screen
  assert(std::abs(c.baseline_startup_pulse() - 4.0f) < 1e-4f);
  c.supply_flow_ = 321.0f;
  c.supply_t_ = (61.7f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 53.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  assert(!c.startup_plume_saturates());
  for (float expected : {4.5f, 5.0f, 5.25f}) {
    c.anti_cycle_braked_ = true;
    c.steam_voltage_ = 0.0f;
    c.update_anti_cycle_state(true);
    assert(std::abs(c.startup_pulse_lb_h_ - expected) < 1e-4f);
  }
  assert(c.startup_plume_saturates());
  c.steam_voltage_ = 3.5f;
  c.anti_cycle_run_ticks_ = 59;
  c.update_anti_cycle_state(true);
  assert(std::abs(c.startup_pulse_lb_h_ - 5.0f) < 1e-4f);

  std::cout << "PARITY_OK\n";
  return 0;
}
