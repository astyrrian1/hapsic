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

  // 6. Soft-start stasis ignition voltage: tight duct capped (< 6.5 V), wide-open duct stays 9.5 V
  HapsicController s;
  s.max_capacity_ = 4.61f * 0.453592f;
  s.boiler_curve_[0] = 2.64f;
  s.boiler_curve_[1] = 3.60f;
  s.boiler_curve_[2] = 4.15f;
  s.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    s.boiler_curve_counts_[i] = 1000;
  s.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  s.dt_ = 5.0f;
  s.supply_flow_ = 355.0f;
  s.supply_t_ = (59.4f - 32.0f) * 5.0f / 9.0f;
  s.supply_rh_ = 48.0f;
  s.ema_duct_temp_ = (61.0f - 32.0f) * 5.0f / 9.0f;
  s.duct_temp_ = s.ema_duct_temp_;
  s.supply_w_ = MagnusTetens::calculate(s.supply_t_, s.supply_rh_, s.P_ATM).mixing_ratio_g_kg;
  s.duct_rh_ = 50.0f;
  s.raw_duct_rh_ = 50.0f;
  s.duct_dp_ = MagnusTetens::calculate(s.ema_duct_temp_, 50.0f, s.P_ATM).dew_point_c;
  s.target_duct_dp_ = (60.0f - 32.0f) * 5.0f / 9.0f;
  s.execute_loop_b();
  assert(s.stasis_active_);
  assert(s.steam_voltage_ >= 4.5f && s.steam_voltage_ <= 6.0f);
  const float stasis_v = s.steam_voltage_;
  s.duct_derivative_ = 1.5f;
  s.execute_loop_b();
  assert(!s.stasis_active_ && s.boil_achieved_);
  assert(std::abs(s.steam_voltage_ - stasis_v) < 1e-4f);

  HapsicController s2;
  s2.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    s2.boiler_curve_[i] = s.boiler_curve_[i];
    s2.boiler_curve_counts_[i] = 1000;
  }
  s2.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  s2.dt_ = 5.0f;
  s2.supply_flow_ = 450.0f;
  s2.supply_t_ = (68.0f - 32.0f) * 5.0f / 9.0f;
  s2.supply_rh_ = 30.0f;
  s2.ema_duct_temp_ = (70.0f - 32.0f) * 5.0f / 9.0f;
  s2.duct_temp_ = s2.ema_duct_temp_;
  s2.supply_w_ = MagnusTetens::calculate(s2.supply_t_, s2.supply_rh_, s2.P_ATM).mixing_ratio_g_kg;
  s2.duct_rh_ = 35.0f;
  s2.raw_duct_rh_ = 35.0f;
  s2.duct_dp_ = MagnusTetens::calculate(s2.ema_duct_temp_, 35.0f, s2.P_ATM).dew_point_c;
  s2.target_duct_dp_ = (60.0f - 32.0f) * 5.0f / 9.0f;
  s2.execute_loop_b();
  assert(s2.stasis_active_ && std::abs(s2.steam_voltage_ - 9.5f) < 1e-4f);

  // 7. Boiler-curve steady-state settling gate: blocks ramp-up (<5m) and boil-down (<30m), carries over bounce
  HapsicController b;
  b.max_capacity_ = 4.61f * 0.453592f;
  b.boiler_curve_[0] = 2.64f;
  b.boiler_curve_[1] = 3.60f;
  b.boiler_curve_[2] = 4.15f;
  b.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    b.boiler_curve_counts_[i] = 1000;
  b.dt_ = 5.0f;
  b.supply_flow_ = 355.0f;
  b.supply_w_ = 5.0f;
  b.room_w_ = 6.0f;
  b.outdoor_w_ = 3.0f;
  const float dry_air_lbs_hr = (b.supply_flow_ * 0.5886f) * 60.0f * b.RHO_IMP;
  auto step_b = [&](float volts, float lbs_hr, bool boiling, bool stasis) {
    b.steam_voltage_ = volts;
    b.boil_achieved_ = boiling;
    b.stasis_active_ = stasis;
    b.duct_w_ = b.supply_w_ + (lbs_hr * 1000.0f) / dry_air_lbs_hr;
    b.run_diagnostics();
  };
  step_b(0.0f, 0.0f, false, false);
  for (int i = 0; i < 48; ++i)
    step_b(9.5f, 0.5f, true, false);
  assert(b.boiler_curve_counts_[3] == 1000);
  for (int i = 0; i < 348; ++i)
    step_b(3.5f, 4.5f, true, false);
  assert(b.boiler_curve_counts_[0] == 1000);
  // Bounce 3.5V -> 4.5V mid-boil-down carries over remaining settle
  step_b(9.5f, 4.77f, true, false);
  for (int i = 0; i < 60; ++i)
    step_b(3.5f, 4.5f, true, false);
  for (int i = 0; i < 120; ++i)
    step_b(4.5f, 4.4f, true, false);
  assert(b.boiler_curve_counts_[1] == 1000);
  // Steady >= 30m learns cleanly
  for (int i = 0; i < 365; ++i)
    step_b(3.5f, 2.4f, true, false);
  assert(b.boiler_curve_counts_[0] > 1000 && b.boiler_curve_[0] < 2.64f);

  // 8. Refill-dip freeze blocks upward slew & integrator windup, releases on rebound, and hard-bounds to 24 ticks
  HapsicController r;
  r.max_capacity_ = 4.61f * 0.453592f;
  r.boiler_curve_[0] = 2.87f;
  r.boiler_curve_[1] = 3.60f;
  r.boiler_curve_[2] = 4.15f;
  r.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    r.boiler_curve_counts_[i] = 1000;
  r.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  r.dt_ = 5.0f;
  r.boil_achieved_ = true;
  r.ever_fired_ = true;
  r.supply_flow_ = 355.0f;
  r.supply_t_ = (58.5f - 32.0f) * 5.0f / 9.0f;
  r.supply_rh_ = 47.0f;
  r.supply_w_ = MagnusTetens::calculate(r.supply_t_, r.supply_rh_, r.P_ATM).mixing_ratio_g_kg;
  r.ema_duct_temp_ = (62.0f - 32.0f) * 5.0f / 9.0f;
  r.duct_temp_ = r.ema_duct_temp_;
  r.target_duct_dp_ = (60.0f - 32.0f) * 5.0f / 9.0f;
  r.steam_voltage_ = 6.0f;
  r.integrator_b_ = 10.0f;
  r.duct_rh_ = 76.9f;
  r.raw_duct_rh_ = 76.9f;
  r.duct_dp_ = MagnusTetens::calculate(r.ema_duct_temp_, 76.9f, r.P_ATM).dew_point_c;
  r.execute_loop_b();
  assert(r.refill_freeze_ticks_ == 0);
  r.integrator_b_ = 10.0f;
  r.upward_rate_ticks_ = 11;
  for (float rh : {56.6f, 54.2f, 54.5f}) {
    r.raw_duct_rh_ = rh;
    r.duct_rh_ = 0.9f * r.duct_rh_ + 0.1f * rh;
    r.duct_dp_ = MagnusTetens::calculate(r.ema_duct_temp_, r.duct_rh_, r.P_ATM).dew_point_c;
    r.execute_loop_b();
    assert(r.refill_freeze_ticks_ > 0);
    assert(std::abs(r.steam_voltage_ - 6.0f) < 1e-4f);
    assert(r.upward_rate_ticks_ == 0);
    assert(std::abs(r.integrator_b_ - 10.0f) < 1e-4f);
  }
  r.raw_duct_rh_ = 75.5f;
  r.duct_rh_ = 75.0f;
  r.duct_dp_ = MagnusTetens::calculate(r.ema_duct_temp_, 75.0f, r.P_ATM).dew_point_c;
  r.execute_loop_b();
  assert(r.refill_freeze_ticks_ == 0);

  // Hard 24-tick (120s) upper bound on sustained dry drop without re-latching
  r.raw_duct_rh_ = 55.0f;
  r.duct_rh_ = 55.0f;
  r.duct_dp_ = MagnusTetens::calculate(r.ema_duct_temp_, 55.0f, r.P_ATM).dew_point_c;
  r.execute_loop_b();
  assert(r.refill_freeze_ticks_ == r.REFILL_FREEZE_TICKS);
  for (int i = 0; i < r.REFILL_FREEZE_TICKS; ++i)
    r.execute_loop_b();
  assert(r.refill_freeze_ticks_ == 0);
  r.execute_loop_b();
  assert(r.refill_freeze_ticks_ == 0);

  // 9. Near-ceiling upward slew (36 ticks at >=74% RH vs 12 ticks at <74%) + cruise anti-windup
  HapsicController nc;
  nc.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    nc.boiler_curve_[i] = r.boiler_curve_[i];
    nc.boiler_curve_counts_[i] = 1000;
  }
  nc.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  nc.dt_ = 5.0f;
  nc.boil_achieved_ = true;
  nc.ever_fired_ = true;
  nc.supply_flow_ = 355.0f;
  nc.supply_t_ = r.supply_t_;
  nc.supply_rh_ = r.supply_rh_;
  nc.supply_w_ = r.supply_w_;
  nc.ema_duct_temp_ = r.ema_duct_temp_;
  nc.duct_temp_ = r.ema_duct_temp_;
  nc.target_duct_dp_ = r.target_duct_dp_;
  nc.steam_voltage_ = 5.0f;
  nc.integrator_b_ = 200.0f;
  nc.duct_rh_ = 75.5f;
  nc.raw_duct_rh_ = 75.5f;
  nc.duct_dp_ = MagnusTetens::calculate(nc.ema_duct_temp_, 75.5f, nc.P_ATM).dew_point_c;
  nc.execute_loop_b();
  assert(nc.integrator_b_ < 200.0f);
  for (int i = 0; i < 11; ++i)
    nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 5.0f) < 1e-4f);
  for (int i = 0; i < 24; ++i)
    nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 5.5f) < 1e-4f);

  std::cout << "PARITY_OK\n";
  return 0;
}
