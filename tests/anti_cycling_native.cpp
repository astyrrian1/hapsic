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

  // 5. Adaptive startup pulse screen (calibrated to 1.15x learned min-fire, physics reset, zero fixed clocks)
  const float exp_base = 2.64f * 1.15f;
  assert(std::abs(c.baseline_startup_pulse() - exp_base) < 1e-4f);
  c.supply_flow_ = 321.0f;
  c.supply_t_ = (61.7f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 53.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  assert(!c.startup_plume_saturates());
  const float max_pulse = std::min(c.startup_pulse_hardware_cap(), exp_base + 1.00f);
  for (float expected : {exp_base + 0.35f, exp_base + 0.70f, max_pulse}) {
    c.anti_cycle_braked_ = true;
    c.steam_voltage_ = 0.0f;
    c.update_anti_cycle_state(true);
    assert(std::abs(c.startup_pulse_lb_h_ - expected) < 1e-4f);
  }
  c.supply_flow_ = 290.0f;
  c.supply_t_ = (58.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 55.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  assert(c.startup_plume_saturates());
  // Warm-restart Tick 1 (duct_w_ == supply_w_) and refill freeze MUST NOT wipe adapted pulse!
  c.steam_voltage_ = 3.5f;
  c.boil_achieved_ = true;
  c.stasis_active_ = false;
  c.duct_rh_ = 55.0f;
  c.raw_duct_rh_ = 55.0f;
  c.duct_derivative_ = 0.0f;
  c.duct_w_ = c.supply_w_;
  c.update_anti_cycle_state(true);
  assert(std::abs(c.startup_pulse_lb_h_ - max_pulse) < 1e-4f);

  c.supply_flow_ = 355.0f;
  c.supply_t_ = (66.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 35.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.duct_rh_ = 68.0f;
  c.raw_duct_rh_ = 68.0f;
  c.duct_w_ = MagnusTetens::calculate((68.0f - 32.0f) * 5.0f / 9.0f, 68.0f, c.P_ATM).mixing_ratio_g_kg;
  c.refill_freeze_ticks_ = 10;
  c.update_anti_cycle_state(true);
  assert(std::abs(c.startup_pulse_lb_h_ - max_pulse) < 1e-4f);

  c.refill_freeze_ticks_ = 0;
  c.update_anti_cycle_state(true);
  assert(std::abs(c.startup_pulse_lb_h_ - exp_base) < 1e-4f);

  // Bin-0-only trained curve on 4.61 lb/h unit must NOT paralyze baseline or adaptation!
  HapsicController b0;
  b0.max_capacity_ = 4.61f * 0.453592f;
  b0.boiler_curve_[0] = 2.88f;
  b0.boiler_curve_counts_[0] = 100;
  assert(std::abs(b0.baseline_startup_pulse() - (2.88f * 1.15f)) < 1e-4f);
  b0.anti_cycle_braked_ = true;
  b0.steam_voltage_ = 0.0f;
  b0.update_anti_cycle_state(true);
  assert(std::abs(b0.startup_pulse_lb_h_ - (2.88f * 1.15f + 0.35f)) < 1e-4f);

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

  // 9. Fresher Loop B slew: 36 ticks (180s) at >=74% RH, 9 ticks (45s) at <74% RH, 4 ticks (20s) down + anti-windup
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

  // Below 74% RH: 9 ticks (45s) upward slew; downward slew: 4 ticks (20s)
  nc.reset_refill_and_slope_state();
  nc.steam_voltage_ = 5.0f;
  nc.upward_rate_ticks_ = 0;
  nc.integrator_b_ = 100.0f;
  nc.duct_rh_ = 65.0f;
  nc.raw_duct_rh_ = 65.0f;
  nc.duct_dp_ = MagnusTetens::calculate(nc.ema_duct_temp_, 65.0f, nc.P_ATM).dew_point_c;
  for (int i = 0; i < 8; ++i)
    nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 5.0f) < 1e-4f);
  nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 5.5f) < 1e-4f);

  nc.reset_refill_and_slope_state();
  nc.target_duct_dp_ = (50.0f - 32.0f) / 1.8f;
  nc.steam_voltage_ = 6.0f;
  nc.downward_rate_ticks_ = 0;
  nc.integrator_b_ = 0.0f;
  nc.duct_rh_ = 68.0f;
  nc.raw_duct_rh_ = 68.0f;
  nc.duct_dp_ = MagnusTetens::calculate(nc.ema_duct_temp_, 68.0f, nc.P_ATM).dew_point_c;
  for (int i = 0; i < 3; ++i)
    nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 6.0f) < 1e-4f);
  nc.execute_loop_b();
  assert(std::abs(nc.steam_voltage_ - 5.5f) < 1e-4f);

  // 10. Boiled-cruise refill rebound below 76% RH must NOT false-trigger 15s slope taper (Dec 24 sawtooth fix)
  HapsicController rb;
  rb.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    rb.boiler_curve_[i] = r.boiler_curve_[i];
    rb.boiler_curve_counts_[i] = 1000;
  }
  rb.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  rb.dt_ = 5.0f;
  rb.boil_achieved_ = true;
  rb.ever_fired_ = true;
  rb.supply_flow_ = 355.0f;
  rb.supply_t_ = (59.4f - 32.0f) * 5.0f / 9.0f;
  rb.supply_rh_ = 44.0f;
  rb.supply_w_ = MagnusTetens::calculate(rb.supply_t_, rb.supply_rh_, rb.P_ATM).mixing_ratio_g_kg;
  rb.ema_duct_temp_ = (62.1f - 32.0f) * 5.0f / 9.0f;
  rb.duct_temp_ = rb.ema_duct_temp_;
  rb.target_duct_dp_ = (60.0f - 32.0f) * 5.0f / 9.0f;
  rb.steam_voltage_ = 6.0f;
  rb.integrator_b_ = 20.0f;
  rb.duct_rh_ = 74.0f;
  const float rebound_trace[] = {74.0f, 73.8f, 73.4f, 71.1f, 65.8f, 59.8f, 56.0f, 56.2f,
                                 61.7f, 67.5f, 70.6f, 73.4f, 75.4f, 76.2f, 76.9f, 77.7f};
  for (float rh : rebound_trace) {
    rb.raw_duct_rh_ = rh;
    rb.duct_rh_ = 0.8f * rb.duct_rh_ + 0.2f * rh;
    rb.duct_dp_ = MagnusTetens::calculate(rb.ema_duct_temp_, rb.duct_rh_, rb.P_ATM).dew_point_c;
    rb.execute_loop_b();
    assert(rb.steam_voltage_ >= 5.0f);
  }
  // Stasis startup MUST still apply full 15s slope projection below 76% RH
  HapsicController st;
  st.max_capacity_ = 4.61f * 0.453592f;
  st.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  st.dt_ = 5.0f;
  st.boil_achieved_ = false;
  st.stasis_active_ = true;
  st.stasis_voltage_ = 7.5f;
  st.stasis_timer_sec_ = 100;
  st.steam_voltage_ = 7.5f;
  st.supply_flow_ = 355.0f;
  st.supply_t_ = rb.supply_t_;
  st.supply_rh_ = 44.0f;
  st.supply_w_ = rb.supply_w_;
  st.ema_duct_temp_ = rb.ema_duct_temp_;
  st.duct_temp_ = rb.ema_duct_temp_;
  st.target_duct_dp_ = rb.target_duct_dp_;
  st.raw_duct_rh_ = 63.0f;
  st.duct_rh_ = 63.0f;
  st.duct_dp_ = MagnusTetens::calculate(st.ema_duct_temp_, 63.0f, st.P_ATM).dew_point_c;
  st.execute_loop_b();
  st.raw_duct_rh_ = 69.0f;
  st.duct_rh_ = 65.0f;
  st.duct_dp_ = MagnusTetens::calculate(st.ema_duct_temp_, 65.0f, st.P_ATM).dew_point_c;
  st.execute_loop_b();
  assert(std::abs(st.steam_voltage_ - 3.5f) < 1e-4f && !st.stasis_active_);

  // 11. Feasibility max_achievable_dp_ respects the 78%-RH duct absorption cap (Python/C++ parity)
  HapsicController fd;
  esphome::sensor::Sensor s_dt, s_drh, s_sf, s_ef, s_rt, s_rrh, s_st, s_srh, s_ot, s_orh, s_bp, s_tgt, s_cap;
  fd.set_duct_temp_sensor(&s_dt);
  fd.set_duct_rh_sensor(&s_drh);
  fd.set_supply_flow_sensor(&s_sf);
  fd.set_extract_flow_sensor(&s_ef);
  fd.set_house_sensors(&s_rt, &s_rrh);
  fd.set_supply_sensors_can(&s_st, &s_srh);
  fd.set_extract_sensors_can(&s_rt, &s_rrh);
  fd.set_outdoor_sensors(&s_ot, &s_orh);
  fd.set_bypass_sensor(&s_bp);
  fd.set_target_dew_point_sensor(&s_tgt);
  fd.set_max_capacity_sensor(&s_cap);
  s_sf.state = 355.0f;
  s_ef.state = 355.0f;
  s_bp.state = 0.0f;
  s_st.state = (59.4f - 32.0f) * 5.0f / 9.0f;
  s_srh.state = 44.0f;
  s_dt.state = (62.1f - 32.0f) * 5.0f / 9.0f;
  s_drh.state = 75.0f;
  s_rt.state = (69.6f - 32.0f) * 5.0f / 9.0f;
  s_rrh.state = 45.8f;
  s_ot.state = (25.0f - 32.0f) * 5.0f / 9.0f;
  s_orh.state = 55.0f;
  s_tgt.state = (52.0f - 32.0f) * 5.0f / 9.0f;
  s_cap.state = 4.77f * 0.453592f;  // kg/h (matches HA sensor unit)
  fd.natural_infiltration_cfm_ = 56.5f * 0.5886f;
  fd.boiler_curve_[3] = 4.77f;
  fd.boiler_curve_counts_[3] = 1000;
  assert(fd.read_sensors());
  const float dp_477_f = fd.max_achievable_dp_ * 1.8f + 32.0f;
  // Coupled-ERV closed-form 78%-RH duct cap at D=0.90 sustained duty -> ~50.7F (strictly below 55.0F duct 78% DP)
  assert(dp_477_f >= 50.2f && dp_477_f <= 51.3f);
  // Raising boiler capacity to 8.0 lb/h cannot push max_achievable_dp_ past the 78%-RH duct ceiling
  fd.boiler_curve_[3] = 8.0f;
  s_cap.state = 8.0f * 0.453592f;
  assert(fd.read_sensors());
  const float dp_800_f = fd.max_achievable_dp_ * 1.8f + 32.0f;
  assert(std::abs(dp_800_f - dp_477_f) < 0.05f);

  // 12. Coupled-ERV invariance: max_achievable_dp_ must not drift when room_dp drops during STANDBY
  s_sf.state = 353.0f;
  s_ef.state = 353.0f;
  s_ot.state = (41.7f - 32.0f) * 5.0f / 9.0f;
  s_orh.state = 25.0f;
  s_st.state = (61.3f - 32.0f) * 5.0f / 9.0f;
  s_dt.state = (62.8f - 32.0f) * 5.0f / 9.0f;
  s_drh.state = 55.0f;
  s_rt.state = (70.0f - 32.0f) * 5.0f / 9.0f;
  s_rrh.state = 46.2f;
  s_cap.state = 4.61f * 0.453592f;
  fd.boiler_curve_[3] = 4.61f;
  fd.natural_infiltration_cfm_ = 82.0f * 0.5886f;
  auto out_p = MagnusTetens::calculate(s_ot.state, s_orh.state, fd.P_ATM);
  auto rm_hi = MagnusTetens::calculate(s_rt.state, 46.2f, fd.P_ATM);
  auto sup_sat = MagnusTetens::calculate(s_st.state, 100.0f, fd.P_ATM);
  const float eta_true = 0.50f;
  s_srh.state = 100.0f * (out_p.mixing_ratio_g_kg + eta_true * (rm_hi.mixing_ratio_g_kg - out_p.mixing_ratio_g_kg)) /
                sup_sat.mixing_ratio_g_kg;
  assert(fd.read_sensors());
  const float inv_hi_f = fd.max_achievable_dp_ * 1.8f + 32.0f;

  // Room dries from 46.2% -> 39.0% RH with coupled ERV supply drop
  s_rrh.state = 39.0f;
  auto rm_lo = MagnusTetens::calculate(s_rt.state, 39.0f, fd.P_ATM);
  s_srh.state = 100.0f * (out_p.mixing_ratio_g_kg + eta_true * (rm_lo.mixing_ratio_g_kg - out_p.mixing_ratio_g_kg)) /
                sup_sat.mixing_ratio_g_kg;
  assert(fd.read_sensors());
  const float inv_lo_f = fd.max_achievable_dp_ * 1.8f + 32.0f;
  assert(std::abs(inv_hi_f - inv_lo_f) < 0.05f);

  // 13. Loop A anti-windup freezes on physical saturation (9.5V / 78% duct cap), NOT while loafing at 4V
  HapsicController la;
  la.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  la.is_target_infeasible_ = true;
  la.eco_target_active_ = true;
  la.max_achievable_dp_ = (46.5f - 32.0f) / 1.8f;
  la.effective_target_dp_ = (48.1f - 32.0f) / 1.8f;
  la.room_dp_ = (47.0f - 32.0f) / 1.8f;
  la.supply_dp_ = (35.0f - 32.0f) / 1.8f;
  la.ema_duct_temp_ = (65.0f - 32.0f) / 1.8f;
  la.ema_duct_initialized_ = true;
  la.steam_voltage_ = 9.5f;  // Physically saturated at max boiler voltage -> MUST freeze
  la.integrator_a_ = 0.0f;
  la.execute_loop_a();
  assert(std::abs(la.integrator_a_) < 1e-5f);
  // Conversely, when boiler/duct still has headroom (4.0V, below 78% duct cap), Loop A integrates normally
  la.steam_voltage_ = 4.0f;
  la.execute_loop_a();
  assert(la.integrator_a_ > 0.5f);

  // 14. Warm restart resumes cleanly at 3.5 V when duct already carries >=0.75 lb/h live steam at >=45% RH
  HapsicController wr;
  wr.boiler_curve_[0] = 2.64f;
  wr.boiler_curve_[1] = 3.60f;
  wr.boiler_curve_[2] = 4.15f;
  wr.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    wr.boiler_curve_counts_[i] = 1000;
  wr.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  wr.boil_achieved_ = false;
  wr.ever_fired_ = false;
  wr.stasis_active_ = false;
  wr.steam_voltage_ = 0.0f;
  wr.supply_flow_ = 355.0f;
  wr.supply_t_ = (62.6f - 32.0f) / 1.8f;
  wr.supply_w_ = MagnusTetens::calculate(wr.supply_t_, 32.0f, wr.P_ATM).mixing_ratio_g_kg;
  wr.ema_duct_temp_ = (64.0f - 32.0f) / 1.8f;
  wr.duct_rh_ = 60.6f;
  wr.raw_duct_rh_ = 60.6f;
  auto wr_duct = MagnusTetens::calculate(wr.ema_duct_temp_, wr.duct_rh_, wr.P_ATM);
  wr.duct_dp_ = wr_duct.dew_point_c;
  wr.duct_w_ = wr_duct.mixing_ratio_g_kg;
  wr.target_duct_dp_ = (58.0f - 32.0f) / 1.8f;
  wr.dt_ = 5.0f;
  wr.execute_loop_b();
  assert(std::abs(wr.steam_voltage_ - 3.5f) < 1e-4f);
  assert(wr.boil_achieved_);
  assert(!wr.stasis_active_);
  assert(wr.fan_ignition_settle_until_ticks_ > 0);
  // Warm restart primes boiler-curve step-down settle gate so Tick 1 diagnostics cannot poison bin 0
  wr.run_diagnostics();
  assert(wr.boiler_curve_counts_[0] == 1000);
  assert(std::abs(wr.boiler_curve_[0] - 2.64f) < 1e-4f);

  // Fallback duct temp (70 F synthetic) must NOT false-trigger warm restart
  HapsicController fb;
  fb.boiler_curve_[0] = 2.64f;
  fb.boiler_curve_[1] = 3.60f;
  fb.boiler_curve_[2] = 4.15f;
  fb.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    fb.boiler_curve_counts_[i] = 1000;
  fb.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  fb.boil_achieved_ = false;
  fb.ever_fired_ = false;
  fb.steam_voltage_ = 0.0f;
  fb.supply_flow_ = 355.0f;
  fb.supply_t_ = (58.0f - 32.0f) / 1.8f;
  fb.supply_w_ = MagnusTetens::calculate(fb.supply_t_, 48.0f, fb.P_ATM).mixing_ratio_g_kg;
  fb.ema_duct_temp_ = (70.0f - 32.0f) / 1.8f;
  fb.duct_temp_fallback_active_ = true;
  fb.duct_rh_ = 48.0f;
  fb.raw_duct_rh_ = 48.0f;
  auto fb_duct = MagnusTetens::calculate(fb.ema_duct_temp_, fb.duct_rh_, fb.P_ATM);
  fb.duct_dp_ = fb_duct.dew_point_c;
  fb.duct_w_ = fb_duct.mixing_ratio_g_kg;
  fb.target_duct_dp_ = (58.0f - 32.0f) / 1.8f;
  fb.dt_ = 5.0f;
  fb.execute_loop_b();
  assert(fb.stasis_active_);
  assert(!fb.boil_achieved_);

  // Wet reload (duct_rh=86%, ceiling=3.1V -> 0.0V) rolls back boil_achieved_ so Tick 2 does NOT hit ASCT
  HapsicController wet;
  wet.boiler_curve_[0] = 2.64f;
  wet.boiler_curve_[1] = 3.60f;
  wet.boiler_curve_[2] = 4.15f;
  wet.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    wet.boiler_curve_counts_[i] = 1000;
  wet.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  wet.boil_achieved_ = false;
  wet.ever_fired_ = false;
  wet.steam_voltage_ = 0.0f;
  wet.supply_flow_ = 355.0f;
  wet.supply_t_ = (62.6f - 32.0f) / 1.8f;
  wet.supply_w_ = MagnusTetens::calculate(wet.supply_t_, 32.0f, wet.P_ATM).mixing_ratio_g_kg;
  wet.ema_duct_temp_ = (64.0f - 32.0f) / 1.8f;
  wet.duct_rh_ = 86.0f;
  wet.raw_duct_rh_ = 86.0f;
  auto wet_duct = MagnusTetens::calculate(wet.ema_duct_temp_, wet.duct_rh_, wet.P_ATM);
  wet.duct_dp_ = wet_duct.dew_point_c;
  wet.duct_w_ = wet_duct.mixing_ratio_g_kg;
  wet.target_duct_dp_ = (58.0f - 32.0f) / 1.8f;
  wet.dt_ = 5.0f;
  wet.execute_loop_b();
  assert(std::abs(wet.steam_voltage_) < 1e-4f);
  assert(!wet.boil_achieved_);
  assert(wet.fan_ignition_settle_until_ticks_ == -1);
  wet.duct_rh_ = 70.0f;
  wet.raw_duct_rh_ = 70.0f;
  auto wet2 = MagnusTetens::calculate(wet.ema_duct_temp_, wet.duct_rh_, wet.P_ATM);
  wet.duct_dp_ = wet2.dew_point_c;
  wet.duct_w_ = wet2.mixing_ratio_g_kg;
  wet.execute_loop_b();
  assert(std::abs(wet.steam_voltage_ - 3.5f) < 1e-4f);
  assert(wet.boil_achieved_);

  // Genuinely cold start (duct_rh=31%, duct_w ≈ supply_w) still enters stasis preheat at 9.5 V
  HapsicController cs;
  cs.boiler_curve_[0] = 2.64f;
  cs.boiler_curve_[1] = 3.60f;
  cs.boiler_curve_[2] = 4.15f;
  cs.boiler_curve_[3] = 4.77f;
  for (int i = 0; i < 4; ++i)
    cs.boiler_curve_counts_[i] = 1000;
  cs.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  cs.boil_achieved_ = false;
  cs.ever_fired_ = false;
  cs.steam_voltage_ = 0.0f;
  cs.supply_flow_ = 450.0f;
  cs.supply_t_ = (68.0f - 32.0f) / 1.8f;
  cs.supply_w_ = MagnusTetens::calculate(cs.supply_t_, 30.0f, cs.P_ATM).mixing_ratio_g_kg;
  cs.ema_duct_temp_ = cs.supply_t_;
  cs.duct_rh_ = 31.0f;
  cs.raw_duct_rh_ = 31.0f;
  auto cs_duct = MagnusTetens::calculate(cs.ema_duct_temp_, cs.duct_rh_, cs.P_ATM);
  cs.duct_dp_ = cs_duct.dew_point_c;
  cs.duct_w_ = cs_duct.mixing_ratio_g_kg;
  cs.target_duct_dp_ = (58.0f - 32.0f) / 1.8f;
  cs.dt_ = 5.0f;
  cs.execute_loop_b();
  assert(cs.stasis_active_);
  assert(std::abs(cs.steam_voltage_ - 9.5f) < 1e-4f);

  // 15. Dec 25 live post-refill re-boil trace (+35s/+50s ~1.08% steps into 78.3-79.4% RH): smooth trim, no 3.5V crash
  HapsicController d25;
  d25.max_capacity_ = 4.61f * 0.453592f;
  d25.boiler_curve_[0] = 2.878f;
  d25.boiler_curve_[1] = 3.594f;
  d25.boiler_curve_[2] = 4.093f;
  d25.boiler_curve_[3] = 5.119f;
  for (int i = 0; i < 4; ++i)
    d25.boiler_curve_counts_[i] = 1000;
  d25.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  d25.dt_ = 5.0f;
  d25.boil_achieved_ = true;
  d25.ever_fired_ = true;
  d25.supply_flow_ = 356.17f;
  d25.supply_t_ = (60.26f - 32.0f) / 1.8f;
  d25.supply_rh_ = 42.0f;
  d25.supply_w_ = MagnusTetens::calculate(d25.supply_t_, d25.supply_rh_, d25.P_ATM).mixing_ratio_g_kg;
  d25.ema_duct_temp_ = (62.9f - 32.0f) / 1.8f;
  d25.duct_temp_ = d25.ema_duct_temp_;
  d25.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  d25.steam_voltage_ = 6.5f;
  d25.duct_rh_ = 72.1f;
  const float dec25_trace[] = {72.10f, 72.10f, 72.10f, 72.10f, 67.20f, 54.80f, 49.90f, 51.20f, 58.40f,
                               66.10f, 71.58f, 73.10f, 74.60f, 76.12f, 76.12f, 77.25f, 77.25f, 78.33f,
                               78.33f, 78.33f, 79.35f, 79.35f, 78.30f, 77.40f, 76.90f, 76.90f, 76.90f};
  for (float rh : dec25_trace) {
    d25.raw_duct_rh_ = rh;
    d25.duct_rh_ = 0.9f * d25.duct_rh_ + 0.1f * rh;
    auto dp = MagnusTetens::calculate(d25.ema_duct_temp_, d25.duct_rh_, d25.P_ATM);
    d25.duct_dp_ = dp.dew_point_c;
    d25.duct_w_ = dp.mixing_ratio_g_kg;
    d25.execute_loop_b();
    assert(d25.steam_voltage_ >= 5.5f && d25.steam_voltage_ <= 6.5f);
  }
  assert(d25.steam_voltage_ < 6.5f);

  // Genuine +2.5% surge in 5s (> 1.5% quantum) inside post-refill grace MUST still brake immediately to 3.5 V
  HapsicController d25s;
  d25s.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    d25s.boiler_curve_[i] = d25.boiler_curve_[i];
    d25s.boiler_curve_counts_[i] = 1000;
  }
  d25s.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  d25s.dt_ = 5.0f;
  d25s.boil_achieved_ = true;
  d25s.ever_fired_ = true;
  d25s.supply_flow_ = 356.17f;
  d25s.supply_t_ = d25.supply_t_;
  d25s.supply_rh_ = 42.0f;
  d25s.supply_w_ = d25.supply_w_;
  d25s.ema_duct_temp_ = d25.ema_duct_temp_;
  d25s.duct_temp_ = d25.ema_duct_temp_;
  d25s.target_duct_dp_ = d25.target_duct_dp_;
  d25s.steam_voltage_ = 6.5f;
  d25s.duct_rh_ = 74.0f;
  for (float rh : {74.0f, 62.0f, 73.0f, 76.5f}) {
    d25s.raw_duct_rh_ = rh;
    d25s.duct_rh_ = 0.9f * d25s.duct_rh_ + 0.1f * rh;
    d25s.duct_dp_ = MagnusTetens::calculate(d25s.ema_duct_temp_, d25s.duct_rh_, d25s.P_ATM).dew_point_c;
    d25s.execute_loop_b();
  }
  assert(d25s.refill_rebound_grace_ticks_ > 0);
  d25s.raw_duct_rh_ = 79.0f;
  d25s.duct_rh_ = 77.0f;
  d25s.duct_dp_ = MagnusTetens::calculate(d25s.ema_duct_temp_, 77.0f, d25s.P_ATM).dew_point_c;
  d25s.execute_loop_b();
  assert(std::abs(d25s.steam_voltage_ - 3.5f) < 1e-4f);

  // 16. Quantized ~1% RH step after 50s flat holds cruise voltage; 78% cap holds >=76.5% & trims optimistic v_ff
  HapsicController qz;
  qz.max_capacity_ = 4.61f * 0.453592f;
  qz.boiler_curve_[0] = 2.88f;
  qz.boiler_curve_[1] = 3.59f;
  qz.boiler_curve_[2] = 4.15f;
  qz.boiler_curve_[3] = 5.12f;
  for (int i = 0; i < 4; ++i)
    qz.boiler_curve_counts_[i] = 1000;
  qz.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  qz.dt_ = 5.0f;
  qz.boil_achieved_ = true;
  qz.ever_fired_ = true;
  qz.supply_flow_ = 355.5f;
  qz.supply_t_ = (61.16f - 32.0f) / 1.8f;
  qz.supply_rh_ = 39.0f;
  qz.supply_w_ = MagnusTetens::calculate(qz.supply_t_, qz.supply_rh_, qz.P_ATM).mixing_ratio_g_kg;
  qz.ema_duct_temp_ = (63.72f - 32.0f) / 1.8f;
  qz.duct_temp_ = qz.ema_duct_temp_;
  qz.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  qz.steam_voltage_ = 7.5f;
  for (int i = 0; i < 10; ++i) {
    qz.raw_duct_rh_ = 75.14f;
    qz.duct_rh_ = 75.14f;
    auto dp = MagnusTetens::calculate(qz.ema_duct_temp_, 75.14f, qz.P_ATM);
    qz.duct_dp_ = dp.dew_point_c;
    qz.duct_w_ = dp.mixing_ratio_g_kg;
    qz.execute_loop_b();
  }
  qz.raw_duct_rh_ = 76.25f;
  qz.duct_rh_ = 75.25f;
  qz.duct_dp_ = MagnusTetens::calculate(qz.ema_duct_temp_, 75.25f, qz.P_ATM).dew_point_c;
  qz.execute_loop_b();
  assert(qz.steam_voltage_ >= 7.0f);

  qz.steam_voltage_ = 7.5f;
  qz.upward_rate_ticks_ = 0;
  qz.last_raw_duct_rh_ = 76.8f;
  qz.duct_rh_ = 76.8f;
  qz.raw_duct_rh_ = 76.8f;
  qz.duct_dp_ = MagnusTetens::calculate(qz.ema_duct_temp_, 76.8f, qz.P_ATM).dew_point_c;
  for (int i = 0; i < 60; ++i)
    qz.execute_loop_b();
  assert(std::abs(qz.steam_voltage_ - 7.5f) < 1e-4f && qz.upward_rate_ticks_ == 0);

  HapsicController tr;
  tr.max_capacity_ = 4.61f * 0.453592f;
  tr.boiler_curve_[0] = 2.20f;
  tr.boiler_curve_[1] = 3.00f;
  tr.boiler_curve_[2] = 4.15f;
  tr.boiler_curve_[3] = 5.12f;
  for (int i = 0; i < 4; ++i)
    tr.boiler_curve_counts_[i] = 1000;
  tr.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  tr.dt_ = 5.0f;
  tr.boil_achieved_ = true;
  tr.ever_fired_ = true;
  tr.supply_flow_ = 355.0f;
  tr.supply_t_ = (61.0f - 32.0f) / 1.8f;
  tr.supply_rh_ = 50.0f;
  tr.supply_w_ = MagnusTetens::calculate(tr.supply_t_, tr.supply_rh_, tr.P_ATM).mixing_ratio_g_kg;
  tr.ema_duct_temp_ = (63.0f - 32.0f) / 1.8f;
  tr.duct_temp_ = tr.ema_duct_temp_;
  tr.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  tr.steam_voltage_ = 5.0f;
  tr.duct_rh_ = 79.8f;
  tr.raw_duct_rh_ = 79.8f;
  tr.duct_dp_ = MagnusTetens::calculate(tr.ema_duct_temp_, 79.8f, tr.P_ATM).dew_point_c;
  for (int i = 0; i < 200; ++i)
    tr.execute_loop_b();
  assert(tr.integrator_b_ < 0.0f && tr.steam_voltage_ <= 4.5f);
  tr.duct_rh_ = 75.8f;
  tr.raw_duct_rh_ = 75.8f;
  tr.duct_dp_ = MagnusTetens::calculate(tr.ema_duct_temp_, 75.8f, tr.P_ATM).dew_point_c;
  for (int i = 0; i < 360; ++i)
    tr.execute_loop_b();
  assert(std::abs(tr.integrator_b_) < 1e-5f);

  // 17. Deep drain/refill (300s collapsed steam) holds voltage, shields boiler_curve for 180s post-refill, caps at 72
  HapsicController dr;
  dr.max_capacity_ = 4.61f * 0.453592f;
  dr.boiler_curve_[0] = 2.88f;
  dr.boiler_curve_[1] = 3.59f;
  dr.boiler_curve_[2] = 4.70f;
  dr.boiler_curve_[3] = 5.12f;
  for (int i = 0; i < 4; ++i)
    dr.boiler_curve_counts_[i] = 1000;
  dr.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  dr.dt_ = 5.0f;
  dr.boil_achieved_ = true;
  dr.ever_fired_ = true;
  dr.supply_flow_ = 355.5f;
  dr.supply_t_ = (61.16f - 32.0f) / 1.8f;
  dr.supply_rh_ = 39.0f;
  dr.supply_w_ = MagnusTetens::calculate(dr.supply_t_, dr.supply_rh_, dr.P_ATM).mixing_ratio_g_kg;
  dr.room_w_ = 6.4f;
  dr.outdoor_w_ = 2.0f;
  dr.ema_duct_temp_ = (63.72f - 32.0f) / 1.8f;
  dr.duct_temp_ = dr.ema_duct_temp_;
  dr.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  dr.steam_voltage_ = 7.0f;
  dr.integrator_b_ = 15.0f;
  for (int i = 0; i < 70; ++i) {
    dr.raw_duct_rh_ = 75.0f;
    dr.duct_rh_ = 75.0f;
    auto dp = MagnusTetens::calculate(dr.ema_duct_temp_, 75.0f, dr.P_ATM);
    dr.duct_dp_ = dp.dew_point_c;
    dr.duct_w_ = dp.mixing_ratio_g_kg;
    dr.execute_loop_b();
    dr.run_diagnostics();
  }
  const uint32_t dr_counts_before = dr.boiler_curve_counts_[2];
  const float dr_curve_before = dr.boiler_curve_[2];
  assert(std::abs(dr.steam_voltage_ - 7.5f) < 1e-4f);
  dr.upward_rate_ticks_ = 0;
  for (int i = 0; i < 45; ++i) {
    dr.raw_duct_rh_ = 37.5f;
    dr.duct_rh_ = 0.85f * dr.duct_rh_ + 0.15f * 37.5f;
    auto dp = MagnusTetens::calculate(dr.ema_duct_temp_, dr.duct_rh_, dr.P_ATM);
    dr.duct_dp_ = dp.dew_point_c;
    dr.duct_w_ = dp.mixing_ratio_g_kg;
    dr.execute_loop_b();
    dr.run_diagnostics();
    assert(std::abs(dr.steam_voltage_ - 7.5f) < 1e-4f);
  }
  const float recover_rh[] = {41.0f, 44.0f, 47.0f, 50.0f, 53.5f, 57.0f, 60.5f, 64.0f,
                              67.2f, 70.0f, 72.4f, 74.2f, 75.1f, 76.2f, 76.5f};
  for (float rh : recover_rh) {
    dr.raw_duct_rh_ = rh;
    dr.duct_rh_ = 0.85f * dr.duct_rh_ + 0.15f * rh;
    auto dp = MagnusTetens::calculate(dr.ema_duct_temp_, dr.duct_rh_, dr.P_ATM);
    dr.duct_dp_ = dp.dew_point_c;
    dr.duct_w_ = dp.mixing_ratio_g_kg;
    dr.execute_loop_b();
    dr.run_diagnostics();
    assert(dr.steam_voltage_ >= 7.0f && dr.steam_voltage_ <= 7.5f);
  }
  assert(dr.boiler_curve_counts_[2] == dr_counts_before);
  assert(std::abs(dr.boiler_curve_[2] - dr_curve_before) < 1e-4f);
  for (int i = 0; i < 30; ++i) {
    auto dp = MagnusTetens::calculate(dr.ema_duct_temp_, 65.0f, dr.P_ATM);
    dr.duct_dp_ = dp.dew_point_c;
    dr.duct_w_ = dp.mixing_ratio_g_kg;
    dr.run_diagnostics();
  }
  assert(dr.boiler_curve_counts_[2] == dr_counts_before);
  for (int i = 0; i < 10; ++i) {
    auto dp = MagnusTetens::calculate(dr.ema_duct_temp_, 75.0f, dr.P_ATM);
    dr.duct_dp_ = dp.dew_point_c;
    dr.duct_w_ = dp.mixing_ratio_g_kg;
    dr.run_diagnostics();
  }
  assert(dr.boiler_curve_counts_[2] > dr_counts_before);

  // 18. Review regressions (F2 cap_78 transition in F-scaled integrator, F4 9.5V/0V rails, F5 recovery reset)
  HapsicController f2;
  f2.max_capacity_ = 4.61f * 0.453592f;
  f2.boiler_curve_[0] = 2.20f;
  f2.boiler_curve_[1] = 3.00f;
  f2.boiler_curve_[2] = 4.15f;
  f2.boiler_curve_[3] = 5.12f;
  for (int i = 0; i < 4; ++i)
    f2.boiler_curve_counts_[i] = 1000;
  f2.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  f2.dt_ = 5.0f;
  f2.boil_achieved_ = true;
  f2.ever_fired_ = true;
  f2.supply_flow_ = 355.0f;
  f2.supply_t_ = (61.0f - 32.0f) / 1.8f;
  f2.supply_rh_ = 44.0f;
  f2.supply_w_ = MagnusTetens::calculate(f2.supply_t_, f2.supply_rh_, f2.P_ATM).mixing_ratio_g_kg;
  f2.ema_duct_temp_ = (63.0f - 32.0f) / 1.8f;
  f2.duct_temp_ = f2.ema_duct_temp_;
  f2.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  f2.steam_voltage_ = 5.0f;
  f2.duct_rh_ = 81.5f;
  f2.raw_duct_rh_ = 81.5f;
  f2.duct_dp_ = MagnusTetens::calculate(f2.ema_duct_temp_, 81.5f, f2.P_ATM).dew_point_c;
  for (int i = 0; i < 220; ++i)
    f2.execute_loop_b();
  assert(f2.integrator_b_ < -150.0f && std::abs(f2.steam_voltage_ - 3.5f) < 1e-4f);
  f2.target_duct_dp_ = (53.5f - 32.0f) / 1.8f;
  f2.duct_rh_ = 68.0f;
  f2.raw_duct_rh_ = 68.0f;
  f2.duct_dp_ = (52.3f - 32.0f) / 1.8f;
  for (int i = 0; i < 240; ++i) {
    f2.execute_loop_b();
    assert(f2.steam_voltage_ >= 3.5f);
  }
  assert(std::abs(f2.integrator_b_) < 1e-4f && f2.steam_voltage_ >= 5.5f);

  HapsicController f4;
  f4.max_capacity_ = 4.61f * 0.453592f;
  f4.fsm_state_ = HapsicController::ACTIVE_TURBO;
  f4.dt_ = 5.0f;
  f4.boil_achieved_ = true;
  f4.ever_fired_ = true;
  f4.supply_flow_ = 355.0f;
  f4.supply_t_ = (60.0f - 32.0f) / 1.8f;
  f4.supply_w_ = MagnusTetens::calculate(f4.supply_t_, 40.0f, f4.P_ATM).mixing_ratio_g_kg;
  f4.ema_duct_temp_ = (64.0f - 32.0f) / 1.8f;
  f4.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  f4.duct_rh_ = 60.0f;
  f4.raw_duct_rh_ = 60.0f;
  f4.duct_dp_ = MagnusTetens::calculate(f4.ema_duct_temp_, 60.0f, f4.P_ATM).dew_point_c;
  f4.steam_voltage_ = 9.5f;
  f4.integrator_b_ = 50.0f;
  for (int i = 0; i < 50; ++i)
    f4.execute_loop_b();
  assert(std::abs(f4.integrator_b_ - 50.0f) < 1e-4f);

  HapsicController f5;
  f5.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    f5.boiler_curve_[i] = dr.boiler_curve_[i];
    f5.boiler_curve_counts_[i] = 1000;
  }
  f5.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  f5.dt_ = 5.0f;
  f5.boil_achieved_ = true;
  f5.ever_fired_ = true;
  f5.supply_flow_ = 355.0f;
  f5.supply_t_ = dr.supply_t_;
  f5.supply_w_ = dr.supply_w_;
  f5.ema_duct_temp_ = dr.ema_duct_temp_;
  f5.target_duct_dp_ = dr.target_duct_dp_;
  f5.steam_voltage_ = 5.0f;
  f5.raw_duct_rh_ = 58.0f;
  f5.duct_rh_ = 58.0f;
  f5.duct_dp_ = MagnusTetens::calculate(f5.ema_duct_temp_, 58.0f, f5.P_ATM).dew_point_c;
  f5.execute_loop_b();
  f5.recovery_.record.mode = RecoveryMode::LIMITED_FIRE;
  f5.raw_duct_rh_ = 76.8f;
  f5.duct_rh_ = 76.8f;
  f5.duct_dp_ = MagnusTetens::calculate(f5.ema_duct_temp_, 76.8f, f5.P_ATM).dew_point_c;
  f5.execute_loop_b();
  f5.recovery_.record.mode = RecoveryMode::NORMAL;
  f5.execute_loop_b();
  assert(std::abs(f5.steam_voltage_ - 5.0f) < 1e-4f);

  // f10: Phase 2 cold-start stasis must not accumulate raw_rh_unchanged_sec_ or dilute post-shatter slope projection
  HapsicController f10;
  f10.max_capacity_ = 4.61f * 0.453592f;
  f10.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  f10.dt_ = 5.0f;
  f10.boil_achieved_ = false;
  f10.stasis_active_ = true;
  f10.stasis_voltage_ = 9.5f;
  f10.stasis_timer_sec_ = 60;
  f10.steam_voltage_ = 9.5f;
  f10.supply_flow_ = 355.0f;
  f10.supply_t_ = dr.supply_t_;
  f10.supply_w_ = dr.supply_w_;
  f10.ema_duct_temp_ = dr.ema_duct_temp_;
  f10.duct_temp_ = dr.ema_duct_temp_;
  f10.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  for (int i = 0; i < 11; ++i) {
    f10.raw_duct_rh_ = 75.8f;
    f10.duct_rh_ = 75.8f;
    f10.duct_dp_ = MagnusTetens::calculate(f10.ema_duct_temp_, 75.8f, f10.P_ATM).dew_point_c;
    f10.execute_loop_b();
    assert(std::abs(f10.raw_rh_unchanged_sec_) < 1e-5f);
  }
  f10.raw_duct_rh_ = 77.2f;
  f10.duct_rh_ = 76.1f;
  f10.duct_dp_ = MagnusTetens::calculate(f10.ema_duct_temp_, 76.1f, f10.P_ATM).dew_point_c;
  f10.execute_loop_b();
  assert(!f10.stasis_active_ && f10.boil_achieved_);
  assert(std::abs(f10.steam_voltage_ - 4.1f) < 1e-3f);

  // f11: Report-on-change flat hold on refill_freeze timeout exit grants 90s grace when RH rebounded >=2% above trough
  HapsicController f11;
  f11.max_capacity_ = 4.61f * 0.453592f;
  for (int i = 0; i < 4; ++i) {
    f11.boiler_curve_[i] = dr.boiler_curve_[i];
    f11.boiler_curve_counts_[i] = 1000;
  }
  f11.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  f11.dt_ = 5.0f;
  f11.boil_achieved_ = true;
  f11.ever_fired_ = true;
  f11.supply_flow_ = 355.5f;
  f11.supply_t_ = (61.16f - 32.0f) / 1.8f;
  f11.supply_rh_ = 39.0f;
  f11.supply_w_ = MagnusTetens::calculate(f11.supply_t_, 39.0f, f11.P_ATM).mixing_ratio_g_kg;
  f11.ema_duct_temp_ = (65.22f - 32.0f) / 1.8f;
  f11.duct_temp_ = f11.ema_duct_temp_;
  f11.target_duct_dp_ = (60.0f - 32.0f) / 1.8f;
  f11.steam_voltage_ = 6.5f;
  f11.raw_duct_rh_ = 76.5f;
  f11.duct_rh_ = 76.5f;
  f11.duct_dp_ = MagnusTetens::calculate(f11.ema_duct_temp_, 76.5f, f11.P_ATM).dew_point_c;
  f11.execute_loop_b();
  f11.raw_duct_rh_ = 49.9f;
  f11.duct_rh_ = 71.0f;
  f11.duct_dp_ = MagnusTetens::calculate(f11.ema_duct_temp_, 71.0f, f11.P_ATM).dew_point_c;
  f11.execute_loop_b();
  assert(f11.refill_freeze_ticks_ == HapsicController::REFILL_FREEZE_TICKS);
  f11.raw_duct_rh_ = 73.2f;
  f11.duct_rh_ = 73.2f;
  f11.duct_dp_ = MagnusTetens::calculate(f11.ema_duct_temp_, 73.2f, f11.P_ATM).dew_point_c;
  for (int i = 0; i < HapsicController::REFILL_FREEZE_TICKS; ++i)
    f11.execute_loop_b();
  assert(f11.refill_freeze_ticks_ == 0);
  assert(f11.refill_rebound_grace_ticks_ == HapsicController::REFILL_REBOUND_GRACE_TICKS);

  std::cout << "PARITY_OK\n";
  return 0;
}
