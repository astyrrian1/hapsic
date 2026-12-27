#include <cmath>
#include <cstdio>
#include <iostream>
#include <sstream>
#include <string>

#define private public
#include "components/hapsic/hapsic.h"
#undef private

using esphome::hapsic::HapsicController;
using esphome::hapsic::RecoveryMode;

int main() {
  std::string line;
  while (std::getline(std::cin, line)) {
    if (line.empty())
      continue;
    std::istringstream iss(line);
    std::string kind;
    iss >> kind;

    if (kind == "LOOP_A") {
      double room_c, target_c, eff_c, max_ach_c, supply_dp_c, ema_duct_t_c, steam_v, int_a;
      int infeas, eco_active;
      iss >> room_c >> target_c >> eff_c >> max_ach_c >> supply_dp_c >> ema_duct_t_c >> steam_v >> int_a >> infeas >>
          eco_active;

      HapsicController c;
      c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
      c.recovery_.record.mode = RecoveryMode::NORMAL;
      c.dt_ = 5.0f;
      c.room_dp_ = static_cast<float>(room_c);
      c.target_room_dp_ = static_cast<float>(target_c);
      c.effective_target_dp_ = static_cast<float>(eff_c);
      c.max_achievable_dp_ = static_cast<float>(max_ach_c);
      c.supply_dp_ = static_cast<float>(supply_dp_c);
      c.ema_duct_temp_ = static_cast<float>(ema_duct_t_c);
      c.ema_duct_initialized_ = true;
      c.steam_voltage_ = static_cast<float>(steam_v);
      c.integrator_a_ = static_cast<float>(int_a);
      c.is_target_infeasible_ = (infeas != 0);
      c.eco_target_active_ = (eco_active != 0);

      c.execute_loop_a();
      std::printf("{\"target_duct_dp_c\":%.6f,\"integrator_a\":%.6f}\n", static_cast<double>(c.target_duct_dp_),
                  static_cast<double>(c.integrator_a_));
    } else if (kind == "LOOP_B") {
      double room_c, eff_c, target_duct_c, supply_t_c, supply_rh, duct_t_c, duct_rh, raw_rh, flow_m3h, prev_v;
      int ticks;
      iss >> room_c >> eff_c >> target_duct_c >> supply_t_c >> supply_rh >> duct_t_c >> duct_rh >> raw_rh >> flow_m3h >>
          prev_v >> ticks;

      HapsicController c;
      c.fsm_state_ = HapsicController::ACTIVE_CRUISE;
      c.recovery_.record.mode = RecoveryMode::NORMAL;
      c.boil_achieved_ = true;
      c.ever_fired_ = true;
      c.stasis_active_ = false;
      c.dt_ = 5.0f;
      c.room_dp_ = static_cast<float>(room_c);
      c.target_room_dp_ = static_cast<float>(eff_c);
      c.effective_target_dp_ = static_cast<float>(eff_c);
      c.target_duct_dp_ = static_cast<float>(target_duct_c);
      c.supply_t_ = static_cast<float>(supply_t_c);
      c.supply_rh_ = static_cast<float>(supply_rh);
      auto sup_p = esphome::hapsic::MagnusTetens::calculate(c.supply_t_, c.supply_rh_, HapsicController::P_ATM);
      c.supply_dp_ = sup_p.dew_point_c;
      c.supply_w_ = sup_p.mixing_ratio_g_kg;
      c.ema_duct_temp_ = static_cast<float>(duct_t_c);
      c.ema_duct_initialized_ = true;
      c.duct_temp_ = static_cast<float>(duct_t_c);
      c.duct_rh_ = static_cast<float>(duct_rh);
      c.raw_duct_rh_ = static_cast<float>(raw_rh);
      c.last_raw_duct_rh_ = static_cast<float>(raw_rh);
      auto duct_p = esphome::hapsic::MagnusTetens::calculate(c.ema_duct_temp_, c.duct_rh_, HapsicController::P_ATM);
      c.duct_dp_ = duct_p.dew_point_c;
      c.duct_w_ = duct_p.mixing_ratio_g_kg;
      c.supply_flow_ = static_cast<float>(flow_m3h);
      c.steam_voltage_ = static_cast<float>(prev_v);
      c.boiler_curve_[0] = 2.88f;
      c.boiler_curve_[1] = 3.58f;
      c.boiler_curve_[2] = 4.43f;
      c.boiler_curve_[3] = 4.94f;
      for (int i = 0; i < 4; ++i)
        c.boiler_curve_counts_[i] = 1000;

      for (int i = 0; i < ticks; ++i) {
        c.tick_counter_++;
        c.execute_loop_b();
      }
      std::printf("{\"steam_voltage\":%.4f,\"integrator_b\":%.6f,\"active_limit\":\"%s\"}\n",
                  static_cast<double>(c.steam_voltage_), static_cast<double>(c.integrator_b_), c.active_limit_.c_str());
    }
  }
  return 0;
}
