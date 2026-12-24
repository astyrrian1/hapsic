// Native C++ parity harness for v2.18.2 transient eco target shedding, anti-dryout guardrail,
// exogenous coupled-ERV feasibility & auto-revert.
#include <cassert>
#include <cmath>
#include <cstdio>
#include <iostream>
#include <string>
#define private public
#include "components/hapsic/hapsic.h"
#undef private

static int run_feasibility_parity() {
  using namespace esphome::hapsic;
  double out_t, out_rh, sup_t, sup_rh, duct_t, room_t, room_rh, flow_m3h, leak_m3h, boiler_lb_h;
  while (std::cin >> out_t >> out_rh >> sup_t >> sup_rh >> duct_t >> room_t >> room_rh >> flow_m3h >> leak_m3h >>
         boiler_lb_h) {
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
    s_bp.state = 0.0f;
    s_tgt.state = (52.0f - 32.0f) * 5.0f / 9.0f;
    s_sf.state = static_cast<float>(flow_m3h);
    s_ef.state = static_cast<float>(flow_m3h);
    s_ot.state = static_cast<float>(out_t);
    s_orh.state = static_cast<float>(out_rh);
    s_st.state = static_cast<float>(sup_t);
    s_srh.state = static_cast<float>(sup_rh);
    s_dt.state = static_cast<float>(duct_t);
    s_drh.state = 55.0f;
    s_rt.state = static_cast<float>(room_t);
    s_rrh.state = static_cast<float>(room_rh);
    s_cap.state = static_cast<float>(boiler_lb_h * 0.453592);
    c.natural_infiltration_cfm_ = static_cast<float>(leak_m3h * 0.5886);
    c.boiler_curve_[3] = static_cast<float>(boiler_lb_h);
    c.boiler_curve_counts_[3] = 1000;
    assert(c.read_sensors());
    std::printf("{\"max_achievable_c\":%.6f,\"duct_cap_lb_h\":%.6f}\n", static_cast<double>(c.max_achievable_dp_),
                static_cast<double>(c.last_duct_cap_78_lb_h_));
  }
  return 0;
}

int main(int argc, char **argv) {
  if (argc > 1 && std::string(argv[1]) == "--feasibility") {
    return run_feasibility_parity();
  }

  using namespace esphome::hapsic;
  HapsicController c;
  // v2.18.2: eco auto-target shedding defaults to opt-in (disabled) and must never mutate target when off
  assert(!c.eco_auto_target_enabled_);
  c.target_room_dp_ = (52.0f - 32.0f) / 1.8f;
  c.max_achievable_dp_ = (45.0f - 32.0f) / 1.8f;
  c.room_dp_ = (44.0f - 32.0f) / 1.8f;
  c.is_target_infeasible_ = true;
  for (int i = 0; i < 80; i++) {
    c.update_eco_target();
  }
  assert(!c.eco_target_active_);
  assert(std::abs(c.effective_target_dp_ - c.target_room_dp_) < 1e-5f);

  c.set_eco_auto_target_enabled(true);
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;

  double target_c, max_ach_c, room_c, duct_cap, boiler_max, leak_m3h;
  int infeas;
  while (std::cin >> target_c >> max_ach_c >> room_c >> infeas >> duct_cap >> boiler_max >> leak_m3h) {
    c.target_room_dp_ = static_cast<float>(target_c);
    c.max_achievable_dp_ = static_cast<float>(max_ach_c);
    c.room_dp_ = static_cast<float>(room_c);
    c.is_target_infeasible_ = (infeas != 0);
    c.last_duct_cap_78_lb_h_ = static_cast<float>(duct_cap);
    c.last_boiler_max_lb_h_ = static_cast<float>(boiler_max);
    c.natural_infiltration_cfm_ = static_cast<float>(leak_m3h * 0.5886);
    c.update_eco_target();
    double prev_c = std::isfinite(c.eco_target_prev_dp_) ? static_cast<double>(c.eco_target_prev_dp_) : -999.0;
    std::printf(
        "{\"active\":%s,\"effective_target_c\":%.6f,\"prev_dp_c\":%.6f,\"reason\":\"%s\",\"last_transition\":\"%s\"}\n",
        c.eco_target_active_ ? "true" : "false", static_cast<double>(c.effective_target_dp_), prev_c,
        c.eco_target_reason_.c_str(), c.eco_target_last_transition_.c_str());
  }
  return 0;
}
