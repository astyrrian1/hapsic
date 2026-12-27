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

  // Case 4: Live Dec 23 18:44 bug — cool inlet (59.4F, 44% RH) cannot absorb 3.68 lb/h at 3.5 V on Low
  actuated.clear();
  c.boiler_curve_[0] = 3.68f;
  c.supply_flow_ = 360.0f;
  c.extract_flow_ = 360.0f;
  c.supply_t_ = (59.4f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 44.0f;
  c.ema_duct_temp_ = (61.5f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.fan_optimizer_last_switch_ticks_ = -1000;
  c.tick_counter_ = 200;
  std::string rec4 = c.evaluate_optimal_fan_speed("Medium");
  assert(rec4 == "Medium");
  assert(c.fan_optimizer_reason_ == "LOW_MIN_FIRE_CHOKED");
  c.run_fan_optimizer();
  assert(actuated.empty());

  // Case 5: Proactive LOW_MIN_FIRE_RESCUE when steaming on Low at >=76% RH inside dwell
  c.supply_flow_ = 290.0f;
  c.extract_flow_ = 290.0f;
  c.steam_voltage_ = 3.5f;
  c.duct_rh_ = 77.0f;
  c.fan_optimizer_last_switch_ticks_ = 190;
  c.tick_counter_ = 200;
  c.run_fan_optimizer();
  assert(actuated == "Medium");
  assert(c.fan_optimizer_reason_ == "LOW_MIN_FIRE_RESCUE");

  // Case 6: 60-min LOW_BRAKE_COOLDOWN after LOW_EARLY_BRAKE blocks warm/dry retry at 20 min
  actuated.clear();
  c.boiler_curve_[0] = 2.64f;
  c.supply_t_ = (66.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 35.0f;
  c.ema_duct_temp_ = (68.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.supply_flow_ = 290.0f;
  c.extract_flow_ = 290.0f;
  c.anti_cycle_braked_ = true;
  c.tick_counter_ = 200;
  c.run_fan_optimizer();
  assert(actuated == "Medium");
  assert(c.fan_optimizer_reason_ == "LOW_EARLY_BRAKE");
  actuated.clear();
  c.anti_cycle_braked_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.duct_rh_ = 65.0f;
  c.tick_counter_ = 440;  // 20 min later (< 60 min cooldown)
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "LOW_BRAKE_COOLDOWN");
  c.tick_counter_ = 920;  // 60 min later -> allowed
  c.run_fan_optimizer();
  assert(actuated == "Low");

  // Case 7: HOLD_MED_LIVE_LOAD blocks downshift during 3.5V live refill surge
  actuated.clear();
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (61.5f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 40.0f;
  c.ema_duct_temp_ = (63.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.steam_voltage_ = 3.5f;
  c.boil_achieved_ = true;
  c.duct_rh_ = 74.0f;
  c.duct_w_ = c.supply_w_ + static_cast<float>((4.5 / ((1.041 / 0.45359237) * 355.0)) * 1000.0);
  c.fan_optimizer_last_switch_ticks_ = -1000;
  c.tick_counter_ = 1200;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_MED_LIVE_LOAD");

  // Case 8: Raw RH spike (80% raw while EMA lags at 73%) blocks Medium -> Low immediately
  actuated.clear();
  c.supply_t_ = (66.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 35.0f;
  c.ema_duct_temp_ = (68.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.duct_w_ = c.supply_w_;
  c.duct_rh_ = 73.0f;
  c.raw_duct_rh_ = 80.0f;
  c.steam_voltage_ = 3.5f;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_MED_HIGH_RH");

  // Case 9: Subfreezing duct-limited night escalates Medium -> High(547) and tracks owned_high
  actuated.clear();
  c.boiler_curve_[0] = 2.64f;
  c.boiler_curve_[1] = 3.60f;
  c.boiler_curve_[2] = 4.15f;
  c.boiler_curve_[3] = 4.77f;
  c.outdoor_w_ = MagnusTetens::calculate((15.0f - 32.0f) * 5.0f / 9.0f, 65.0f, c.P_ATM).mixing_ratio_g_kg;
  c.room_w_ = MagnusTetens::calculate((68.0f - 32.0f) * 5.0f / 9.0f, 40.0f, c.P_ATM).mixing_ratio_g_kg;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (54.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 50.0f;
  c.ema_duct_temp_ = (57.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.duct_rh_ = 72.0f;
  c.raw_duct_rh_ = 72.0f;
  c.fan_optimizer_last_switch_ticks_ = -1000;
  c.tick_counter_ = 1500;
  std::string rec9 = c.evaluate_optimal_fan_speed("Medium");
  assert(rec9 == "High");
  assert(c.fan_net_high_lb_h_ > c.fan_net_medium_lb_h_ + 0.15f);
  c.run_fan_optimizer();
  assert(actuated == "High");
  assert(c.fan_optimizer_owned_high_);

  // Case 10: Owned High cleanly hands back to Medium on STANDBY, BYPASS_OPEN, and trigger_fault
  actuated.clear();
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.fsm_state_ = HapsicController::STANDBY;
  c.run_fan_optimizer();
  assert(actuated == "Medium");
  assert(!c.fan_optimizer_owned_high_);
  assert(c.fan_optimizer_reason_ == "HANDBACK");

  actuated.clear();
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c.fan_optimizer_owned_high_ = true;
  c.bypass_pct_ = 50.0f;
  c.run_fan_optimizer();
  assert(actuated == "Medium");
  assert(!c.fan_optimizer_owned_high_);
  assert(c.fan_optimizer_reason_ == "BYPASS_HANDBACK");

  actuated.clear();
  c.bypass_pct_ = 0.0f;
  c.fan_optimizer_owned_high_ = true;
  c.trigger_fault("Zero Flow");
  assert(actuated == "Medium");
  assert(!c.fan_optimizer_owned_high_);
  assert(c.fan_optimizer_reason_ == "FAULT_HANDBACK");

  // Case 11: External manual High (owned_high == false) stands down completely
  actuated.clear();
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.supply_t_ = (66.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_rh_ = 35.0f;
  c.ema_duct_temp_ = (68.0f - 32.0f) * 5.0f / 9.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "OVERRIDE_ACTIVE");

  // Case 12: Owned High HOLD_HIGH_RH blocks downshift at >=78% RH; MED_EARLY_BRAKE rescues Medium -> High
  c.fan_optimizer_owned_high_ = true;
  c.steam_voltage_ = 5.0f;
  c.duct_rh_ = 79.0f;
  c.raw_duct_rh_ = 79.0f;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_HIGH_RH");

  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.anti_cycle_braked_ = true;
  c.fan_optimizer_last_switch_ticks_ = 1490;
  c.tick_counter_ = 1500;
  c.run_fan_optimizer();
  assert(actuated == "High");
  assert(c.fan_optimizer_owned_high_);
  assert(c.fan_optimizer_reason_ == "MED_EARLY_BRAKE");

  // Case 13: 60s blower ramp grace preserves owned_high_ while flow is still <=420 on tick +1, clears at tick +12
  actuated.clear();
  c.anti_cycle_braked_ = false;
  c.supply_flow_ = 380.0f;
  c.extract_flow_ = 380.0f;
  c.tick_counter_ = 1501;
  c.run_fan_optimizer();
  assert(c.fan_optimizer_owned_high_);
  c.tick_counter_ = 1512;
  c.run_fan_optimizer();
  assert(!c.fan_optimizer_owned_high_);

  // Case 14: Doubt-review regression — STANDBY during 60s ramp grace (flow still <=420) must still hand back Medium
  actuated.clear();
  c.fan_optimizer_owned_high_ = true;
  c.fan_optimizer_last_switch_ticks_ = 1500;
  c.tick_counter_ = 1502;
  c.supply_flow_ = 380.0f;
  c.extract_flow_ = 380.0f;
  c.fsm_state_ = HapsicController::STANDBY;
  c.run_fan_optimizer();
  assert(actuated == "Medium");
  assert(!c.fan_optimizer_owned_high_);
  assert(c.fan_optimizer_reason_ == "HANDBACK");

  // Case 15: Ignition stasis and rising plume (>=1.0 F/min = 0.556 C/min) block Medium -> Low downshift
  actuated.clear();
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (66.0f - 32.0f) / 1.8f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, 35.0f, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (68.0f - 32.0f) / 1.8f;
  c.duct_rh_ = 60.0f;
  c.raw_duct_rh_ = 60.0f;
  c.fan_low_lockout_until_ticks_ = -1;
  c.fan_optimizer_last_switch_ticks_ = 0;
  c.tick_counter_ = 2000;
  c.stasis_active_ = true;
  c.boil_achieved_ = false;
  c.steam_voltage_ = 9.5f;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_MED_FOR_IGNITION");

  c.stasis_active_ = false;
  c.boil_achieved_ = true;
  c.steam_voltage_ = 3.5f;
  c.duct_derivative_ = 1.5f / 1.8f;  // 1.5 F/min in C/min at min-fire 3.5 V
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_MED_RISING_PLUME");

  c.duct_derivative_ = 0.3f / 1.8f;
  c.fan_ignition_settle_until_ticks_ = static_cast<int>(c.tick_counter_) + 10;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_MED_FOR_IGNITION");

  c.fan_ignition_settle_until_ticks_ = -1;
  c.run_fan_optimizer();
  assert(actuated == "Low");

  // Case 16: Owned High stepping down during stasis_active_ caps at Medium (never plunges to Low)
  actuated.clear();
  c.fan_optimizer_owned_high_ = true;
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.stasis_active_ = true;
  c.steam_voltage_ = 9.5f;
  c.duct_rh_ = 55.0f;
  c.raw_duct_rh_ = 55.0f;
  c.fan_optimizer_last_switch_ticks_ = 0;
  c.tick_counter_ = 2500;
  c.run_fan_optimizer();
  assert(actuated == "Medium");

  // Case 17: Dec 27 cold-duct MED_MIN_FIRE_CHOKED, MED_MIN_FIRE_RESCUE, and MED_BRAKE_COOLDOWN parity
  actuated.clear();
  c.room_w_ = MagnusTetens::calculate((70.0f - 32.0f) * 5.0f / 9.0f, 46.0f, c.P_ATM).mixing_ratio_g_kg;
  c.outdoor_w_ = MagnusTetens::calculate((32.0f - 32.0f) * 5.0f / 9.0f, 60.0f, c.P_ATM).mixing_ratio_g_kg;
  c.stasis_active_ = false;
  c.boil_achieved_ = true;
  c.fan_optimizer_owned_high_ = true;
  c.boiler_curve_[0] = 2.88f;
  c.boiler_curve_counts_[0] = 1004;
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.supply_t_ = (58.3f - 32.0f) / 1.8f;
  c.supply_rh_ = 55.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (59.0f - 32.0f) / 1.8f;
  c.steam_voltage_ = 3.5f;
  c.duct_rh_ = 68.0f;
  c.raw_duct_rh_ = 68.0f;
  c.fan_optimizer_last_switch_ticks_ = 0;
  c.tick_counter_ = 3000;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "MED_MIN_FIRE_CHOKED");

  // Medium >= 76% RH rescues immediately to High even inside 15-min dwell
  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.duct_rh_ = 76.5f;
  c.raw_duct_rh_ = 76.5f;
  c.fan_optimizer_last_switch_ticks_ = 2995;
  c.run_fan_optimizer();
  assert(actuated == "High");
  assert(c.fan_optimizer_reason_ == "MED_MIN_FIRE_RESCUE");

  // Case 18: MED_EARLY_BRAKE sets 60-min fan_medium_lockout_until_ticks_ -> holds High on warm air
  actuated.clear();
  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (66.0f - 32.0f) / 1.8f;
  c.supply_rh_ = 35.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (68.0f - 32.0f) / 1.8f;
  c.anti_cycle_braked_ = true;
  c.tick_counter_ = 3200;
  c.run_fan_optimizer();
  assert(actuated == "High");
  assert(c.fan_medium_lockout_until_ticks_ == 3920);

  actuated.clear();
  c.anti_cycle_braked_ = false;
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.steam_voltage_ = 5.0f;
  c.duct_rh_ = 65.0f;
  c.raw_duct_rh_ = 65.0f;
  c.tick_counter_ = 3400;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "MED_BRAKE_COOLDOWN");

  // Case 19: Dec 27 04:21-06:45 MED_STARTUP_BLOCKED escalation, HOLD_HIGH_FOR_START, and 15-min pulse decay
  actuated.clear();
  c.fan_medium_lockout_until_ticks_ = -1;
  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (58.3f - 32.0f) / 1.8f;
  c.supply_rh_ = 50.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (62.0f - 32.0f) / 1.8f;
  c.steam_voltage_ = 0.0f;
  c.startup_pulse_lb_h_ = 5.25f;
  c.startup_screen_blocked_ = true;
  c.fan_optimizer_last_switch_ticks_ = 3395;
  c.tick_counter_ = 3400;
  c.run_fan_optimizer();
  assert(actuated == "High");
  assert(c.fan_optimizer_reason_ == "MED_STARTUP_BLOCKED");

  actuated.clear();
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.startup_screen_blocked_ = false;
  c.tick_counter_ = 3650;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_HIGH_FOR_START");

  c.startup_screen_blocked_ = true;
  c.startup_screen_blocked_ticks_ = 0;
  for (int i = 0; i < 179; ++i) {
    c.update_anti_cycle_state(false);
  }
  assert(std::abs(c.startup_pulse_lb_h_ - 5.25f) < 1e-4f);
  c.update_anti_cycle_state(false);
  assert(std::abs(c.startup_pulse_lb_h_ - 5.00f) < 1e-4f);
  assert(c.startup_screen_blocked_ticks_ == 0);

  // Case 20: Active RETRY_BACKOFF (remaining > 0) must NOT decay startup_pulse_lb_h_; baseline floor respected
  c.recovery_.record.mode = RecoveryMode::RETRY_BACKOFF;
  c.recovery_.remaining = 600.0;
  c.startup_screen_blocked_ = true;
  for (int i = 0; i < 200; ++i) {
    c.update_anti_cycle_state(false);
  }
  assert(std::abs(c.startup_pulse_lb_h_ - 5.00f) < 1e-4f);
  assert(c.startup_screen_blocked_ticks_ == 0);

  // Case 21: Extreme cold/moist air (52F/70% RH) where High also chokes -> NO futile Medium -> High escalation
  actuated.clear();
  c.recovery_.record.mode = RecoveryMode::NORMAL;
  c.recovery_.remaining = 0.0;
  c.fan_optimizer_owned_high_ = false;
  c.supply_flow_ = 355.0f;
  c.extract_flow_ = 355.0f;
  c.supply_t_ = (52.0f - 32.0f) / 1.8f;
  c.supply_rh_ = 70.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (52.5f - 32.0f) / 1.8f;
  c.steam_voltage_ = 0.0f;
  c.startup_pulse_lb_h_ = 4.5f;
  c.startup_screen_blocked_ = true;
  c.tick_counter_ = 4000;
  c.run_fan_optimizer();
  assert(actuated.empty());

  // Case 22: HOLD_HIGH_LIVE_LOAD holds High at 3.5V when live steam > cap_med_78, releases at V > 3.5V
  actuated.clear();
  c.fan_optimizer_owned_high_ = true;
  c.supply_flow_ = 547.0f;
  c.extract_flow_ = 547.0f;
  c.supply_t_ = (63.0f - 32.0f) / 1.8f;
  c.supply_rh_ = 45.0f;
  c.supply_w_ = MagnusTetens::calculate(c.supply_t_, c.supply_rh_, c.P_ATM).mixing_ratio_g_kg;
  c.ema_duct_temp_ = (64.0f - 32.0f) / 1.8f;
  c.boil_achieved_ = true;
  c.steam_voltage_ = 3.5f;
  c.duct_rh_ = 75.0f;
  c.raw_duct_rh_ = 75.0f;
  c.duct_w_ = MagnusTetens::calculate((64.0f - 32.0f) / 1.8f, 75.0f, c.P_ATM).mixing_ratio_g_kg;
  c.tick_counter_ = 4500;
  c.run_fan_optimizer();
  assert(actuated.empty());
  assert(c.fan_optimizer_reason_ == "HOLD_HIGH_LIVE_LOAD");

  c.steam_voltage_ = 5.0f;
  c.run_fan_optimizer();
  assert(actuated == "Medium");

  // Case 23: reset_control_state clears both startup_screen_blocked_ and startup_screen_blocked_ticks_
  c.startup_screen_blocked_ = true;
  c.startup_screen_blocked_ticks_ = 77;
  c.reset_control_state();
  assert(!c.startup_screen_blocked_);
  assert(c.startup_screen_blocked_ticks_ == 0);

  std::cout << "FAN_OPTIMIZER_PARITY_OK\n";
  return 0;
}
