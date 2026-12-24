// Native C++ parity harness for 2-hour adaptive envelope leakage estimator.
#include <cmath>
#include <cstdio>
#include <iostream>
#define private public
#include "components/hapsic/hapsic.h"
#undef private

int main() {
  using namespace esphome::hapsic;
  HapsicController c;
  c.fsm_state_ = HapsicController::ACTIVE_CRUISE;

  double dt, flow, bypass, volts, room_g, sup_g, out_g, duct_g, last_meas;
  int fault, boil, stasis;
  while (std::cin >> dt >> fault >> flow >> bypass >> volts >> boil >> stasis >> room_g >> sup_g >> out_g >> duct_g >>
         last_meas) {
    c.dt_ = static_cast<float>(dt);
    c.supply_flow_ = static_cast<float>(flow);
    c.bypass_pct_ = static_cast<float>(bypass);
    c.steam_voltage_ = static_cast<float>(volts);
    c.boil_achieved_ = (boil != 0);
    c.stasis_active_ = (stasis != 0);
    c.room_w_ = static_cast<float>(room_g);
    c.supply_w_ = static_cast<float>(sup_g);
    c.outdoor_w_ = static_cast<float>(out_g);
    c.duct_w_ = static_cast<float>(duct_g);
    c.last_measured_steam_ = static_cast<float>(last_meas);
    if (fault != 0) {
      c.trigger_fault("TEST_FAULT");
    } else {
      c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
      c.update_adaptive_leakage();
    }
    std::printf("{\"leakage_m3_h\":%.6f,\"cfm\":%.6f,\"windows\":%u}\n",
                static_cast<double>(c.natural_infiltration_cfm_ / 0.5886f),
                static_cast<double>(c.natural_infiltration_cfm_), c.adaptive_leakage_windows_);
  }
  return 0;
}
