// Native C++ parity harness for v2.18.0 transient eco target shedding & auto-revert.
#include <cstdio>
#include <iostream>
#define private public
#include "components/hapsic/hapsic.h"
#undef private

int main() {
  using namespace esphome::hapsic;
  HapsicController c;
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;

  double target_c, max_ach_c, duct_cap, boiler_max, leak_m3h;
  int infeas;
  while (std::cin >> target_c >> max_ach_c >> infeas >> duct_cap >> boiler_max >> leak_m3h) {
    c.target_room_dp_ = static_cast<float>(target_c);
    c.max_achievable_dp_ = static_cast<float>(max_ach_c);
    c.is_target_infeasible_ = (infeas != 0);
    c.last_duct_cap_78_lb_h_ = static_cast<float>(duct_cap);
    c.last_boiler_max_lb_h_ = static_cast<float>(boiler_max);
    c.natural_infiltration_cfm_ = static_cast<float>(leak_m3h * 0.5886);
    c.update_eco_target();
    std::printf("{\"active\":%s,\"effective_target_c\":%.6f,\"reason\":\"%s\",\"last_transition\":\"%s\"}\n",
                c.eco_target_active_ ? "true" : "false", static_cast<double>(c.effective_target_dp_),
                c.eco_target_reason_.c_str(), c.eco_target_last_transition_.c_str());
  }
  return 0;
}
