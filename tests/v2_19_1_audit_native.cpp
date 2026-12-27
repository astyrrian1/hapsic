// Native C++ TDD & parity suite for v2.19.1 audit fixes across HapsicController and DiagnosticComponent.
#include <cassert>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <iostream>
#include <string>

#include "host_doubles.h"

static uint64_t g_test_timer_us = 1000000ULL;
#ifndef HAPSIC_CUSTOM_ESP_TIMER
#define HAPSIC_CUSTOM_ESP_TIMER
#endif
namespace esphome {
namespace hapsic {
uint64_t esp_timer_get_time() {
  return g_test_timer_us;
}
}  // namespace hapsic
}  // namespace esphome

#define private public
#include "components/hapsic/hapsic.h"
#undef private
#include "components/hapsic_diagnostics/forecast.h"
#include "components/hapsic_diagnostics/observer.h"

int main(int argc, char **argv) {
  using namespace esphome::hapsic;
  const std::string mode = (argc > 1) ? argv[1] : "all";

  if (mode == "all" || mode == "item1") {
    // 1a. Continuous piecewise-linear expected_steam_at_voltage()
    HapsicController c;
    c.max_capacity_ = 4.80f * 0.453592f;
    c.boiler_curve_[0] = 1.60f;
    c.boiler_curve_[1] = 2.50f;
    c.boiler_curve_[2] = 3.60f;
    c.boiler_curve_[3] = 4.50f;
    for (int i = 0; i < 4; ++i)
      c.boiler_curve_counts_[i] = 100;

    assert(std::abs(c.expected_steam_at_voltage(3.4f) - 0.0f) < 1e-4f);
    assert(std::abs(c.expected_steam_at_voltage(3.5f) - 1.60f) < 1e-4f);
    // 4.0V between (3.5, 1.60) and (5.0, 2.50) -> 1.60 + (0.5/1.5)*0.90 = 1.90 (NOT flat 2.50!)
    assert(std::abs(c.expected_steam_at_voltage(4.0f) - 1.90f) < 1e-4f);
    // 6.0V between (5.0, 2.50) and (7.0, 3.60) -> 3.05 (NOT flat 3.60!)
    assert(std::abs(c.expected_steam_at_voltage(6.0f) - 3.05f) < 1e-4f);
    // 8.0V between (7.0, 3.60) and (9.0, 4.50) -> 4.05 (NOT flat 4.50!)
    assert(std::abs(c.expected_steam_at_voltage(8.0f) - 4.05f) < 1e-4f);
    assert(std::abs(c.expected_steam_at_voltage(9.0f) - 4.50f) < 1e-4f);
    // 9.5V scales >9.0V proportionally: 4.50 * (9.5 / 9.0) = 4.75 <= 4.80
    assert(std::abs(c.expected_steam_at_voltage(9.5f) - 4.75f) < 1e-4f);
    // Capped by max_cap when proportional scaling exceeds max_cap
    c.max_capacity_ = 4.60f * 0.453592f;
    assert(std::abs(c.expected_steam_at_voltage(9.5f) - 4.60f) < 1e-4f);

    // Untrained [0,0,0,0] and partially-trained [0,100,0,0] / [100,0,0,100]
    HapsicController cu;
    cu.max_capacity_ = 4.60f * 0.453592f;
    cu.chi_ema_ = 1.0f;
    assert(std::abs(cu.expected_steam_at_voltage(5.0f) - 2.30f) < 1e-3f);
    cu.max_capacity_ = 5.00f * 0.453592f;
    cu.boiler_curve_[1] = 2.50f;
    cu.boiler_curve_counts_[1] = 100;
    assert(std::abs(cu.expected_steam_at_voltage(4.0f) - 2.00f) < 1e-3f);
    assert(std::abs(cu.expected_steam_at_voltage(7.0f) - 3.50f) < 1e-3f);
    cu.boiler_curve_[0] = 1.60f;
    cu.boiler_curve_counts_[0] = 100;
    cu.boiler_curve_[1] = 0.0f;
    cu.boiler_curve_counts_[1] = 0;
    cu.boiler_curve_[3] = 4.50f;
    cu.boiler_curve_counts_[3] = 100;
    assert(std::abs(cu.expected_steam_at_voltage(6.25f) - 3.05f) < 1e-3f);

    // run_diagnostics() uses interpolated expected_steam_at_voltage() when last_measured_steam_ <= 0
    c.max_capacity_ = 4.80f * 0.453592f;
    c.boil_achieved_ = false;
    c.steam_voltage_ = 4.0f;
    c.run_diagnostics();
    assert(std::abs(c.effective_steam_lbs_hr_ - 1.90f) < 1e-3f);

    // 78% duct-RH step-down 5.5V -> 4.0V and 9.5V -> 8.0V must NOT depress duty below 0.90
    c.max_capacity_ = 4.80f * 0.453592f;
    c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    c.boil_achieved_ = true;
    c.stasis_active_ = false;
    c.duct_temp_fallback_active_ = false;
    c.supply_flow_ = 355.0f;
    c.room_dp_ = (45.0f - 32.0f) / 1.8f;
    c.target_room_dp_ = (50.0f - 32.0f) / 1.8f;
    for (int i = 0; i < 720; ++i) {
      c.steam_voltage_ = (i < 360) ? 4.0f : 8.0f;
      c.last_measured_steam_ = (i < 360) ? 1.90f : 4.05f;
      c.update_observed_duty_factor();
    }
    assert(std::abs(c.effective_duty_factor_ - 0.90f) < 1e-4f);

    // 1b. Post-0V 180s ramp-up settle window after >=60s (12 ticks) pause
    HapsicController cr;
    cr.max_capacity_ = 4.61f * 0.453592f;
    cr.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cr.boil_achieved_ = true;
    cr.stasis_active_ = false;
    cr.duct_temp_fallback_active_ = false;
    cr.supply_flow_ = 355.0f;
    cr.dt_ = 5.0f;
    cr.room_dp_ = (45.0f - 32.0f) / 1.8f;
    cr.target_room_dp_ = (50.0f - 32.0f) / 1.8f;
    cr.steam_voltage_ = 5.0f;
    cr.last_measured_steam_ = 2.5f;
    for (int i = 0; i < 400; ++i)
      cr.update_observed_duty_factor();
    assert(std::abs(cr.effective_duty_factor_ - 0.90f) < 1e-4f);
    // Pause at 0V for 60 ticks (300s)
    cr.steam_voltage_ = 0.0f;
    cr.last_measured_steam_ = 0.0f;
    for (int i = 0; i < 60; ++i) {
      cr.zero_volt_ticks_ = i + 1;
      cr.update_observed_duty_factor();
    }
    const int count_before_reheat = cr.duty_ratio_count_;
    // Transition 0V -> 3.5V warm restart: 36 ticks (180s) of 0.0 steam during reheat MUST be skipped
    cr.steam_voltage_ = 3.5f;
    cr.last_measured_steam_ = 0.0f;
    for (int i = 0; i < 36; ++i)
      cr.update_observed_duty_factor();
    assert(cr.duty_ratio_count_ == count_before_reheat);
    assert(std::abs(cr.effective_duty_factor_ - 0.90f) < 1e-4f);
    // Tick 37 (after 180s settle) DOES record samples
    cr.update_observed_duty_factor();
    assert(cr.duty_ratio_count_ == count_before_reheat + 1);

    // Boundary: 11 zero-volt ticks (< 12 = 60s) must NOT arm 180s reheat settle
    HapsicController cb11;
    cb11.max_capacity_ = 4.61f * 0.453592f;
    cb11.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cb11.boil_achieved_ = true;
    cb11.stasis_active_ = false;
    cb11.duct_temp_fallback_active_ = false;
    cb11.supply_flow_ = 355.0f;
    cb11.dt_ = 5.0f;
    cb11.room_dp_ = (45.0f - 32.0f) / 1.8f;
    cb11.target_room_dp_ = (50.0f - 32.0f) / 1.8f;
    cb11.steam_voltage_ = 5.0f;
    cb11.last_measured_steam_ = 2.5f;
    cb11.update_observed_duty_factor();
    assert(cb11.duty_ratio_count_ == 1);
    cb11.steam_voltage_ = 0.0f;
    for (int i = 0; i < 11; ++i) {
      cb11.zero_volt_ticks_ = i + 1;
      cb11.update_observed_duty_factor();
    }
    cb11.steam_voltage_ = 3.5f;
    cb11.zero_volt_ticks_ = 0;
    cb11.last_measured_steam_ = 1.6f;
    cb11.update_observed_duty_factor();
    assert(cb11.duty_ratio_count_ == 2);

    // 1c. Low-capacity theo_grains <= 100 guard skips duty samples instead of pushing 0.0
    HapsicController cl;
    cl.max_capacity_ = 2.0f * 0.453592f;  // 2.0 lb/h at 4.0V -> 0.80 lb/h = 93.3 gr/min <= 100
    cl.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cl.boil_achieved_ = true;
    cl.stasis_active_ = false;
    cl.duct_temp_fallback_active_ = false;
    cl.supply_flow_ = 355.0f;
    cl.room_dp_ = (45.0f - 32.0f) / 1.8f;
    cl.target_room_dp_ = (50.0f - 32.0f) / 1.8f;
    cl.steam_voltage_ = 4.0f;
    cl.duct_w_ = 6.0f;
    cl.supply_w_ = 4.0f;
    for (int i = 0; i < 400; ++i) {
      cl.run_diagnostics();
      cl.update_observed_duty_factor();
    }
    assert(cl.duty_ratio_count_ == 0);
    assert(std::abs(cl.effective_duty_factor_ - 0.90f) < 1e-4f);
  }

  if (mode == "all" || mode == "item2") {
    // 2a. Exiting ACTIVE_CRUISE during stasis clears stasis_active_ so re-entry at low target stays 0V
    HapsicController c;
    esphome::sensor::Sensor s_dt, s_drh, s_sf, s_ef, s_rt, s_rrh, s_st, s_srh, s_ot, s_orh, s_bp, s_tgt, s_cap;
    c.set_duct_temp_sensor(&s_dt);
    c.set_duct_rh_sensor(&s_drh);
    c.set_supply_flow_sensor(&s_sf);
    c.set_extract_flow_sensor(&s_ef);
    c.set_house_sensors(&s_rt, &s_rrh);
    c.set_supply_sensors_can(&s_st, &s_srh);
    c.set_extract_sensors_can(&s_rt, &s_rrh);
    c.set_outdoor_sensors(&s_ot, &s_orh);
    c.set_bypass_sensor(&s_bp);
    c.set_target_dew_point_sensor(&s_tgt);
    c.set_max_capacity_sensor(&s_cap);
    c.setup();
    // setup() must initialize target_duct_dp_ near 4.44C (40F), NOT 40.0C (104F)
    assert(std::abs(c.target_duct_dp_ - 4.44f) < 0.1f);

    s_sf.state = 355.0f;
    s_ef.state = 355.0f;
    s_bp.state = 0.0f;
    s_dt.state = 20.0f;
    s_drh.state = 35.0f;
    s_st.state = 20.0f;
    s_srh.state = 35.0f;
    s_ot.state = 5.0f;
    s_orh.state = 50.0f;
    s_rt.state = 20.0f;
    s_rrh.state = 35.0f;  // DP ~ 4.1C
    s_tgt.state = 10.0f;
    s_cap.state = 4.61f * 0.453592f;

    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    c.update();  // INITIALIZING -> STANDBY
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    c.update();  // STANDBY -> ACTIVE_CRUISE (enters stasis)
    assert(c.fsm_state_ == HapsicController::ACTIVE_CRUISE);
    assert(c.stasis_active_);

    // Target drops just below room_dp (~4.1C, within 1.0F purge band) -> STANDBY; must clear stasis_active_
    s_tgt.state = 4.0f;
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    c.update();
    assert(c.fsm_state_ == HapsicController::STANDBY);
    assert(!c.stasis_active_);
    assert(c.stasis_timer_sec_ == 0);

    // Sit in STANDBY for 200 ticks (>180) with boil_achieved_=true, ever_fired_=true:
    // zero_volt_ticks_ must advance in STANDBY and clear boil_achieved_ at >=180!
    c.boil_achieved_ = true;
    c.ever_fired_ = true;
    c.zero_volt_ticks_ = 5;
    for (int i = 0; i < 200; ++i) {
      g_test_timer_us += 5000000ULL;
      esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
      c.update();
    }
    assert(c.zero_volt_ticks_ >= 200);
    assert(!c.boil_achieved_);

    // 2b. ACTIVE_CRUISE -> STANDBY parity:
    // (i) deficit = 0.20C (< 0.278C = 0.5F) while steam_voltage_ = 5.0V > 0 MUST stay in ACTIVE_CRUISE
    c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    c.steam_voltage_ = 5.0f;
    c.room_dp_ = 9.80f;
    c.target_room_dp_ = 10.0f;
    c.effective_target_dp_ = 10.0f;
    c.evaluate_fsm();
    assert(c.fsm_state_ == HapsicController::ACTIVE_CRUISE);

    // (ii) deficit = 0.20C (< 0.5F) while steam_voltage_ == 0.0V coasts to STANDBY
    c.steam_voltage_ = 0.0f;
    c.evaluate_fsm();
    assert(c.fsm_state_ == HapsicController::STANDBY);

    // (iii) deficit <= 0.0 MUST transition to STANDBY even when turbo_lockout_ticks_ > 0!
    c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    c.steam_voltage_ = 6.0f;
    c.turbo_lockout_ticks_ = 300;
    c.room_dp_ = 10.05f;
    c.target_room_dp_ = 10.0f;
    c.effective_target_dp_ = 10.0f;
    c.evaluate_fsm();
    assert(c.fsm_state_ == HapsicController::STANDBY);

    // (iv) overshoot >= 1.0F (0.556C) above human goal enters HYGIENIC_PURGE when outdoor_dp_ <= room_dp_
    c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    c.turbo_lockout_ticks_ = 0;
    c.room_dp_ = 10.60f;
    c.outdoor_dp_ = 5.0f;
    c.target_room_dp_ = 10.0f;
    c.effective_target_dp_ = 10.0f;
    c.evaluate_fsm();
    assert(c.fsm_state_ == HapsicController::HYGIENIC_PURGE);

    // (v) Swamp Trap: overshoot when outdoor_dp_ > room_dp_ enters STANDBY, NOT HYGIENIC_PURGE!
    c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    c.room_dp_ = 10.60f;
    c.outdoor_dp_ = 12.0f;
    c.evaluate_fsm();
    assert(c.fsm_state_ == HapsicController::STANDBY);
  }

  if (mode == "all" || mode == "item3") {
    // 3a. 9.5V positive integrator_b_ anti-windup freeze
    HapsicController cw;
    cw.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cw.boil_achieved_ = true;
    cw.ever_fired_ = true;
    cw.stasis_active_ = false;
    cw.dt_ = 5.0f;
    cw.supply_flow_ = 450.0f;
    cw.supply_t_ = 20.0f;
    cw.supply_w_ = 4.0f;
    cw.ema_duct_temp_ = 22.0f;
    cw.duct_temp_ = 22.0f;
    cw.duct_rh_ = 45.0f;
    cw.raw_duct_rh_ = 45.0f;
    cw.duct_dp_ = 9.0f;
    cw.target_duct_dp_ = 15.0f;
    cw.steam_voltage_ = 9.5f;
    cw.integrator_b_ = 0.0f;
    for (int i = 0; i < 50; ++i)
      cw.execute_loop_b();
    assert(std::abs(cw.steam_voltage_ - 9.5f) < 1e-4f);
    assert(std::abs(cw.integrator_b_) < 1e-4f);

    // 3b. Stasis timer = 900s (15 min) and shatter derivative threshold = 1.0/1.8 C/min (1.0 F/min)
    HapsicController cs;
    cs.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cs.dt_ = 5.0f;
    cs.supply_flow_ = 450.0f;
    cs.supply_t_ = 20.0f;
    cs.supply_w_ = 4.0f;
    cs.ema_duct_temp_ = 21.0f;
    cs.duct_temp_ = 21.0f;
    cs.duct_rh_ = 35.0f;
    cs.raw_duct_rh_ = 35.0f;
    cs.duct_dp_ = 5.0f;
    cs.target_duct_dp_ = 15.0f;
    cs.execute_loop_b();
    assert(cs.stasis_active_);
    assert(cs.stasis_timer_sec_ == 900);
    // 0.40 C/min (0.72 F/min < 1.0 F/min) must NOT shatter stasis; dt_ = 4.9s rounds to 5s decrement
    cs.dt_ = 4.9f;
    cs.duct_derivative_ = 0.40f;
    cs.execute_loop_b();
    assert(cs.stasis_active_);
    assert(cs.stasis_timer_sec_ == 895);
    // 0.60 C/min (1.08 F/min >= 1.0 F/min) MUST shatter stasis (even when KI_B == 0.0f -> zero NaN!)
    esphome::number::Number n_zero_kib;
    n_zero_kib.state = 0.0f;
    cs.set_ki_b_number(&n_zero_kib);
    cs.duct_derivative_ = 0.60f;
    cs.execute_loop_b();
    assert(!cs.stasis_active_);
    assert(cs.boil_achieved_);
    assert(std::isfinite(cs.integrator_b_) && cs.integrator_b_ == 0.0f);

    // 3c. Post-read 13-sample (60s = 12 intervals) duct_dp_history_
    HapsicController cd;
    esphome::sensor::Sensor s_dt, s_drh, s_sf, s_ef, s_rt, s_rrh, s_st, s_srh, s_ot, s_orh, s_bp, s_tgt, s_cap;
    cd.set_duct_temp_sensor(&s_dt);
    cd.set_duct_rh_sensor(&s_drh);
    cd.set_supply_flow_sensor(&s_sf);
    cd.set_extract_flow_sensor(&s_ef);
    cd.set_house_sensors(&s_rt, &s_rrh);
    cd.set_supply_sensors_can(&s_st, &s_srh);
    cd.set_extract_sensors_can(&s_rt, &s_rrh);
    cd.set_outdoor_sensors(&s_ot, &s_orh);
    cd.set_bypass_sensor(&s_bp);
    cd.set_target_dew_point_sensor(&s_tgt);
    cd.set_max_capacity_sensor(&s_cap);
    cd.setup();
    s_sf.state = 355.0f;
    s_ef.state = 355.0f;
    s_bp.state = 0.0f;
    s_dt.state = 20.0f;
    s_drh.state = 50.0f;
    s_st.state = 20.0f;
    s_srh.state = 50.0f;
    s_ot.state = 10.0f;
    s_orh.state = 50.0f;
    s_rt.state = 20.0f;
    s_rrh.state = 50.0f;
    s_tgt.state = 8.0f;
    s_cap.state = 4.61f * 0.453592f;
    float first_dp = NAN;
    for (int k = 1; k <= 12; ++k) {
      g_test_timer_us += 5000000ULL;
      esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
      cd.update();
      if (k == 1)
        first_dp = cd.duct_dp_;
      // Must be 0.0 for all first 12 samples (requires 13 samples = 12 intervals = 60s!)
      assert(std::abs(cd.duct_derivative_) < 1e-6f);
    }
    // Sample 13 with higher RH -> derivative == sample[12] - sample[0] (never subtracting 0.0 default!)
    s_drh.state = 65.0f;
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    cd.update();
    assert(std::abs(cd.duct_derivative_ - (cd.duct_dp_ - first_dp)) < 1e-4f);

    // 3d. execute_loop_b() uses kp_b_number_/ki_b_number_, F-scaled error (error_c * 1.8), and dt_factor;
    //     update_economy_advisory() checks room_deficit > (0.2 / 1.8)
    HapsicController cg;
    esphome::number::Number n_kpb, n_kib;
    n_kpb.state = 0.20f;
    n_kib.state = 0.05f;
    cg.set_kp_b_number(&n_kpb);
    cg.set_ki_b_number(&n_kib);
    cg.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cg.boil_achieved_ = true;
    cg.ever_fired_ = true;
    cg.stasis_active_ = false;
    cg.dt_ = 7.5f;  // dt_factor = 1.5
    cg.max_capacity_ = 4.61f * 0.453592f;
    cg.supply_flow_ = 355.0f;
    cg.supply_t_ = 20.0f;
    cg.supply_w_ = 6.0f;
    cg.ema_duct_temp_ = 24.0f;
    cg.duct_temp_ = 24.0f;
    cg.duct_rh_ = 45.0f;
    cg.raw_duct_rh_ = 45.0f;
    cg.duct_dp_ = 8.0f;
    cg.target_duct_dp_ = 10.0f;  // error_c = +2.0C -> error_f = +3.6F (> 1.5F deadband), raw_ideal ~ 5.56V
    cg.steam_voltage_ = 6.0f;    // >= raw_ideal_voltage (5.56V) so positive directional freeze does not block
    cg.integrator_b_ = 0.0f;
    cg.execute_loop_b();
    // integrator_b_ must advance by error_f * dt_factor = 3.6 * 1.5 = 5.4 (NOT error_c = 2.0!)
    assert(std::abs(cg.integrator_b_ - 5.4f) < 1e-3f);
    // p_term must use configured kp_b (0.20) * error_f (3.6) = 0.72V
    assert(std::abs(cg.ideal_voltage_ - (cg.v_ff_ + 0.72f)) < 1e-3f);

    // Economy advisory useful_demand threshold: 0.30F = 0.167C (> 0.2F = 0.111C, < 0.2C)
    cg.target_room_dp_ = 10.0f;
    cg.room_dp_ = 10.0f - (0.30f / 1.8f);
    cg.net_flux_ = -0.2f;
    cg.update_economy_advisory();
    assert(cg.economy_useful_demand_);
  }

  if (mode == "all" || mode == "item4") {
    // 4. HYGIENIC_PURGE -> STANDBY transient spin-down flow imbalance preserves owned_high_ and retries
    HapsicController cf;
    std::string actuated;
    cf.set_fan_speed_callback([&](const char *speed) { actuated = speed; });
    cf.fan_optimizer_owned_high_ = true;
    cf.fan_optimizer_pre_high_speed_ = "Medium";
    cf.tick_counter_ = 500;
    cf.fan_optimizer_last_switch_ticks_ = 300;
    cf.fsm_state_ = HapsicController::STANDBY;
    // Tick 1 after purge: blower spinning down with transient flow imbalance (520 vs 480 m3/h)
    cf.supply_flow_ = 520.0f;
    cf.extract_flow_ = 480.0f;
    cf.run_fan_optimizer();
    assert(actuated.empty());
    assert(cf.fan_optimizer_owned_high_);  // Must NOT drop ownership on transient spin-down imbalance!
    // Tick 2: flows balance while still on High (500 vs 495 m3/h) -> completes Medium handback!
    cf.tick_counter_ = 501;
    cf.supply_flow_ = 500.0f;
    cf.extract_flow_ = 495.0f;
    cf.run_fan_optimizer();
    assert(actuated == "Medium");
    assert(!cf.fan_optimizer_owned_high_);
    assert(cf.fan_optimizer_reason_ == "HANDBACK");
  }

  if (mode == "all" || mode == "item5") {
    // 5. 49.7-day 32-bit millis() wraparound must NOT wipe 60-min OLS structure_velocity_ buffer!
    HapsicController cv;
    esphome::sensor::Sensor s_dt, s_drh, s_sf, s_ef, s_rt, s_rrh, s_st, s_srh, s_ot, s_orh, s_bp, s_tgt, s_cap;
    cv.set_duct_temp_sensor(&s_dt);
    cv.set_duct_rh_sensor(&s_drh);
    cv.set_supply_flow_sensor(&s_sf);
    cv.set_extract_flow_sensor(&s_ef);
    cv.set_house_sensors(&s_rt, &s_rrh);
    cv.set_supply_sensors_can(&s_st, &s_srh);
    cv.set_extract_sensors_can(&s_rt, &s_rrh);
    cv.set_outdoor_sensors(&s_ot, &s_orh);
    cv.set_bypass_sensor(&s_bp);
    cv.set_target_dew_point_sensor(&s_tgt);
    cv.set_max_capacity_sensor(&s_cap);
    // Start 20 minutes before 2^32 ms rollover (4,294,967,296 ms)
    const uint64_t wrap_ms = (1ULL << 32);
    g_test_timer_us = (wrap_ms - 20ULL * 60ULL * 1000ULL) * 1000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    cv.setup();
    s_sf.state = 355.0f;
    s_ef.state = 355.0f;
    s_bp.state = 0.0f;
    s_dt.state = 20.0f;
    s_drh.state = 45.0f;
    s_st.state = 20.0f;
    s_srh.state = 40.0f;
    s_ot.state = 5.0f;
    s_orh.state = 50.0f;
    s_rt.state = 20.0f;
    s_tgt.state = 5.0f;
    s_cap.state = 4.61f * 0.453592f;
    // Run 30 minutes (360 ticks * 5s) spanning across 2^32 ms wraparound with rising room RH
    for (int step = 0; step < 360; ++step) {
      g_test_timer_us += 5000000ULL;
      esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
      s_rrh.state = 40.0f + 0.02f * static_cast<float>(step);
      cv.update();
    }
    assert(cv.vel_sample_count_ >= 25);
    assert(cv.structure_velocity_ > 0.5f);
  }

  if (mode == "all" || mode == "item6") {
    // 6a. Wind-modulated leakage denom_gwf frontal sign-flip guard
    HapsicController cl;
    cl.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    cl.boil_achieved_ = true;
    cl.stasis_active_ = false;
    cl.steam_voltage_ = 6.0f;
    cl.dt_ = 60.0f;
    cl.supply_flow_ = 355.0f;
    cl.bypass_pct_ = 0.0f;
    cl.room_w_ = 6.0f;
    cl.supply_w_ = 5.0f;
    cl.last_measured_steam_ = 2.0f;
    // Hour 1: positive grad +0.0040 * wf 0.60 = +0.00240
    // Hour 2: negative grad -0.0014 * wf 1.7142 = -0.00239988
    // mean_grad = +0.00130 * 1.041 = +0.001353 >= MIN_GRAD (0.001249), but mean_grad_wf ~ 6e-8!
    for (int m = 0; m < 120; ++m) {
      if (m < 60) {
        cl.outdoor_w_ = 2.0f;  // room_w - outdoor_w = +4.0 g/kg
        cl.leakage_wind_factor_ = 0.60f;
      } else {
        cl.outdoor_w_ = 7.4f;  // room_w - outdoor_w = -1.4 g/kg
        cl.leakage_wind_factor_ = 1.7142f;
      }
      cl.update_adaptive_leakage();
    }
    assert(cl.adaptive_leakage_windows_ == 0);

    // 6b. Warm-canister boot latch on first valid sensor read even when Tick 1 stays in STANDBY / <3.5V
    HapsicController cb;
    esphome::sensor::Sensor s_dt, s_drh, s_sf, s_ef, s_rt, s_rrh, s_st, s_srh, s_ot, s_orh, s_bp, s_tgt, s_cap;
    cb.set_duct_temp_sensor(&s_dt);
    cb.set_duct_rh_sensor(&s_drh);
    cb.set_supply_flow_sensor(&s_sf);
    cb.set_extract_flow_sensor(&s_ef);
    cb.set_house_sensors(&s_rt, &s_rrh);
    cb.set_supply_sensors_can(&s_st, &s_srh);
    cb.set_extract_sensors_can(&s_rt, &s_rrh);
    cb.set_outdoor_sensors(&s_ot, &s_orh);
    cb.set_bypass_sensor(&s_bp);
    cb.set_target_dew_point_sensor(&s_tgt);
    cb.set_max_capacity_sensor(&s_cap);
    cb.setup();
    s_sf.state = 355.0f;
    s_ef.state = 355.0f;
    s_bp.state = 0.0f;
    s_st.state = (62.6f - 32.0f) / 1.8f;
    s_srh.state = 32.0f;
    s_dt.state = (64.0f - 32.0f) / 1.8f;
    s_drh.state = 60.6f;  // Live steam > 2 lb/h in duct at boot!
    s_ot.state = 2.0f;
    s_orh.state = 50.0f;
    s_rt.state = 20.0f;
    s_rrh.state = 50.0f;  // DP ~ 9.26C
    s_tgt.state = 9.5f;   // Low deficit (0.24C < 0.555C) -> stays in STANDBY on Tick 1!
    s_cap.state = 4.61f * 0.453592f;
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    cb.update();
    assert(cb.boil_achieved_);
    assert(cb.ever_fired_);

    // 6c. Cold-supply (10.0C = 50F, 290 m3/h) Tick-1 warm-canister reload in ACTIVE_CRUISE:
    //     startup_plume_saturates() is true for a cold 4.0 lb/h slug, yet boiler is ALREADY boiling!
    //     Must resume at 3.5V on Tick 1 without startup_screen_blocked_ or 5-min ASCT_LOCKOUT.
    HapsicController ccold;
    esphome::sensor::Sensor c_dt, c_drh, c_sf, c_ef, c_rt, c_rrh, c_st, c_srh, c_ot, c_orh, c_bp, c_tgt, c_cap;
    ccold.set_duct_temp_sensor(&c_dt);
    ccold.set_duct_rh_sensor(&c_drh);
    ccold.set_supply_flow_sensor(&c_sf);
    ccold.set_extract_flow_sensor(&c_ef);
    ccold.set_house_sensors(&c_rt, &c_rrh);
    ccold.set_supply_sensors_can(&c_st, &c_srh);
    ccold.set_extract_sensors_can(&c_rt, &c_rrh);
    ccold.set_outdoor_sensors(&c_ot, &c_orh);
    ccold.set_bypass_sensor(&c_bp);
    ccold.set_target_dew_point_sensor(&c_tgt);
    ccold.set_max_capacity_sensor(&c_cap);
    ccold.setup();
    ccold.boiler_curve_[0] = 2.88f;
    ccold.boiler_curve_[1] = 3.42f;
    ccold.boiler_curve_[2] = 4.45f;
    ccold.boiler_curve_[3] = 4.66f;
    for (int i = 0; i < 4; ++i)
      ccold.boiler_curve_counts_[i] = 1000;
    c_sf.state = 290.0f;
    c_ef.state = 290.0f;
    c_bp.state = 0.0f;
    c_st.state = 10.0f;
    c_srh.state = 45.0f;
    c_dt.state = 11.7f;
    c_drh.state = 68.0f;  // >1.5 lb/h active steam at 290 m3/h!
    c_ot.state = 0.0f;
    c_orh.state = 50.0f;
    c_rt.state = 20.0f;
    c_rrh.state = 35.0f;  // DP ~ 4.1C
    c_tgt.state = 10.0f;  // Deficit > 5C -> enters ACTIVE_CRUISE!
    c_cap.state = 4.61f * 0.453592f;
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    ccold.update();  // INITIALIZING -> STANDBY (latches warm_boot_pending_ = true, boil_achieved_ = true)
    assert(ccold.startup_plume_saturates());
    g_test_timer_us += 5000000ULL;
    esphome::host_now_ms = static_cast<uint32_t>(g_test_timer_us / 1000ULL);
    ccold.update();  // STANDBY -> ACTIVE_CRUISE -> must warm-restart at 3.5V!
    assert(ccold.fsm_state_ == HapsicController::ACTIVE_CRUISE);
    assert(!ccold.startup_screen_blocked_);
    assert(std::abs(ccold.steam_voltage_ - 3.5f) < 1e-4f);

    // 6d. Pinned natural_infiltration_cfm_ survives setup()/restore_learning() even when NVS has a learned record
    {
      HapsicController writer;
      writer.setup();
      writer.fsm_state_ = HapsicController::ACTIVE_CRUISE;
      writer.boil_achieved_ = true;
      writer.stasis_active_ = false;
      writer.steam_voltage_ = 6.0f;
      writer.dt_ = 60.0f;
      writer.supply_flow_ = 355.0f;
      writer.bypass_pct_ = 0.0f;
      writer.room_w_ = 6.0f;
      writer.supply_w_ = 5.5f;
      writer.outdoor_w_ = 1.0f;
      writer.last_measured_steam_ = 3.0f;
      for (int m = 0; m < 120; ++m)
        writer.update_adaptive_leakage();
      assert(writer.adaptive_leakage_windows_ == 1);

      HapsicController pinned;
      pinned.set_natural_infiltration_cfm(40.0f);
      pinned.set_adaptive_leakage_pinned(true);
      pinned.setup();
      assert(std::abs(pinned.natural_infiltration_cfm_ - 40.0f) < 1e-3f);
      pinned.wind_speed_mph_ = 25.0f;
      pinned.leakage_wind_factor_ = 1.85f;
      std::string pjs = pinned.legacy_telemetry_json();
      assert(pjs.find("\"leakage_source\":\"configured\"") != std::string::npos);
      assert(pjs.find("\"leakage_wind_factor\":1.000") != std::string::npos);
    }
  }

  if (mode == "all" || mode == "item7") {
    // 7a. loop_a_error uses effective_target_dp_ when eco_target_active_, loop_b_error uses 78%-capped target,
    //     legacy_telemetry_json() exposes parity keys
    HapsicController ct;
    esphome::sensor::Sensor tel_la_err, tel_lb_err;
    ct.set_tel_loop_a_error(&tel_la_err);
    ct.set_tel_loop_b_error(&tel_lb_err);
    ct.fsm_state_ = HapsicController::ACTIVE_CRUISE;
    ct.eco_target_active_ = true;
    ct.target_room_dp_ = 11.0f;
    ct.effective_target_dp_ = 8.0f;
    ct.room_dp_ = 7.5f;  // loop_a_error against eco target = 0.5C (NOT 3.5C!)
    ct.boil_achieved_ = true;
    ct.stasis_active_ = false;
    ct.steam_voltage_ = 5.0f;
    ct.ema_duct_temp_ = 15.0f;  // 78% RH at 15.0C -> cap_dp ~ 11.20C
    ct.target_duct_dp_ = 15.5f;
    ct.duct_dp_ = 11.0f;  // error against 11.20C cap is 0.20C (< 0.833C deadband -> 0.0, NOT 4.5C!)
    ct.publish_telemetry();
    assert(std::abs(tel_la_err.state - 0.5f) < 1e-4f);
    assert(std::abs(tel_lb_err.state - 0.0f) < 1e-4f);

    std::string js = ct.legacy_telemetry_json();
    char eff_buf[64];
    std::snprintf(eff_buf, sizeof(eff_buf), "\"sp_effective_duct_target\":%.2f", ct.effective_loop_b_target_dp());
    assert(ct.effective_loop_b_target_dp() < 11.5f && ct.effective_loop_b_target_dp() > 11.0f);
    assert(js.find("\"fault\":\"NONE\"") != std::string::npos);
    assert(js.find("\"steam_volts\":5.00") != std::string::npos);
    assert(js.find("\"duct_target\":15.50") != std::string::npos);
    assert(js.find("\"sp_duct_target\":15.50") != std::string::npos);
    assert(js.find(eff_buf) != std::string::npos);
    assert(js.find("\"fan_optimizer\":") != std::string::npos);
    assert(js.find("\"leakage_source\":") != std::string::npos);

    // 7b. Observer::json(utc, forecast) nests forecast inside qualification
    esphome::hapsic_diagnostics::Config cfg;
    esphome::hapsic_diagnostics::Observer obs(cfg);
    esphome::hapsic_diagnostics::ForecastInput fin{7.0, 10.0,   3.0,  -5.0, 355.0, 1.5, NAN,
                                                   NAN, 1060.5, 12.0, 51.0, 17.0,  3.0};
    std::string f_json = esphome::hapsic_diagnostics::forecast_json(fin);
    std::string obs_json = obs.json(1700000000.0, f_json);
    auto q_pos = obs_json.find("\"qualification\":{");
    auto cal_pos = obs_json.find(",\"calibration\":");
    auto f_pos = obs_json.find("\"forecast\":");
    assert(q_pos != std::string::npos && cal_pos != std::string::npos && f_pos != std::string::npos);
    assert(f_pos > q_pos && f_pos < cal_pos);
  }

  std::cout << "AUDIT_V2_19_1_NATIVE_OK\n";
  return 0;
}
