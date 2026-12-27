// =============================================================================
// HAPSIC v2.19.1 — C++ Soft-PLC Physics Engine
// Target: M5Stack StamPLC (ESP32-S3) | ESPHome 2026.x External Component
//
// Header: class declarations, data structures, constants
// Implementation: hapsic.cpp
//
// NOTE: Forward declarations are used instead of #include <esphome.h> so
//       this header can be safely included from any compilation unit
//       (including the Zehnder component) without include-order issues.
// =============================================================================

#pragma once

#include <cmath>
#include <cstdint>
#include <limits>
#include <string>

#include "duct_recovery.h"
#include "esphome/core/component.h"
#include "esphome/core/preferences.h"

// Forward declarations for ESPHome types used in our interface.
// This avoids dependency on include order within the generated esphome.h.
namespace esphome {

namespace sensor {
class Sensor;
}

namespace binary_sensor {
class BinarySensor;
}

namespace text_sensor {
class TextSensor;
}

namespace number {
class Number;
}

namespace button {
class Button;
}

namespace output {
class FloatOutput;
}

namespace switch_ {
class Switch;
}

namespace mqtt {
class MQTTClientComponent;
extern MQTTClientComponent *global_mqtt_client;
}  // namespace mqtt

}  // namespace esphome

namespace esphome {
namespace hapsic {

// =============================================================================
// PSYCHROMETRICS
// =============================================================================

struct PsychResult {
  float dew_point_c;
  float mixing_ratio_g_kg;
  bool is_valid;
};

class MagnusTetens {
 public:
  static constexpr float A = 17.625f;
  static constexpr float B = 243.04f;

  static PsychResult calculate(float temp_c, float rh_percent, float pressure_kpa);
  static float target_w_from_dp(float target_dp_c, float pressure_kpa);
  static float target_dp_from_w(float w_g_kg, float pressure_kpa);
};

// =============================================================================
// NVS Persistence Structure
// =============================================================================

struct HapsicPersist {
  float chi_ema;
  float cached_target_rh;
  float boiler_curve[4];  // [2-4V), [4-6V), [6-8V), [8-10V] EMA lbs/hr
  uint32_t magic;         // 0xABCD1235 = valid data (bumped from 1234 for migration)
};

struct HapsicLearningV2 {
  uint32_t version = 2;
  float chi_ema = 1;
  float target_dp_c = 4.4f;
  float curve[4] = {};
  uint32_t counts[4] = {};
};

struct HapsicLeakageV2 {
  uint32_t version = 2;
  float leakage_m3_h = 30.0f / 0.5886f;
  float ema_num = (30.0f / 0.5886f) * 0.004f;
  float ema_grad = 0.004f;
  uint32_t windows = 0;
};

struct SensorLossCache {
  float value = std::numeric_limits<float>::quiet_NaN();
  uint32_t last_valid_ms = 0;
  uint32_t missing_since_ms = 0;
  bool has_value = false;
};

// =============================================================================
// HAPSIC CONTROLLER — ESPHome External PollingComponent
// =============================================================================

class HapsicController : public PollingComponent {
 public:
  HapsicController() : PollingComponent(5000) {}  // 5-second tick

  // =========================================================================
  // FSM STATES
  // =========================================================================
  enum State {
    INITIALIZING,
    STANDBY,
    ACTIVE_CRUISE,
    TURBO_PENDING,
    ACTIVE_TURBO,
    HYGIENIC_PURGE,
    FAULT,
    MAINTENANCE_LOCKOUT
  };

  // =========================================================================
  // SENSOR / OUTPUT WIRING (called from codegen)
  // =========================================================================

  // Local hardware sensors
  void set_duct_temp_sensor(sensor::Sensor *s) { duct_temp_sensor_ = s; }
  void set_duct_rh_sensor(sensor::Sensor *s) { duct_rh_sensor_ = s; }
  void set_supply_flow_sensor(sensor::Sensor *s) { supply_flow_sensor_ = s; }
  void set_supply_flow_sensor_ha(sensor::Sensor *s) { supply_ha_flow_sensor_ = s; }
  void set_extract_flow_sensor(sensor::Sensor *s) { extract_flow_sensor_ = s; }
  void set_extract_flow_sensor_ha(sensor::Sensor *s) { extract_ha_flow_sensor_ = s; }
  void set_bypass_sensor(sensor::Sensor *s) { bypass_sensor_ = s; }
  void set_bypass_sensor_ha(sensor::Sensor *s) { bypass_ha_sensor_ = s; }

  // Outdoor
  void set_outdoor_sensors(sensor::Sensor *t, sensor::Sensor *rh) {
    outdoor_temp_sensor_ = t;
    outdoor_rh_sensor_ = rh;
  }
  void set_wind_speed_sensor(sensor::Sensor *s) { wind_speed_sensor_ = s; }

  // -------------------------------------------------------------------------
  // 1. House Averaged (from HA — Primary)
  // -------------------------------------------------------------------------
  void set_house_sensors(sensor::Sensor *t, sensor::Sensor *rh) {
    house_temp_sensor_ = t;
    house_rh_sensor_ = rh;
  }

  // -------------------------------------------------------------------------
  // 2. Extract (from CAN — First Fallback) and (from HA — Second Fallback)
  // -------------------------------------------------------------------------
  void set_extract_sensors_can(sensor::Sensor *t, sensor::Sensor *rh) {
    extract_can_temp_sensor_ = t;
    extract_can_rh_sensor_ = rh;
  }

  void set_extract_sensors_ha(sensor::Sensor *t, sensor::Sensor *rh) {
    extract_ha_temp_sensor_ = t;
    extract_ha_rh_sensor_ = rh;
  }

  // -------------------------------------------------------------------------
  // 3. Supply / Pre-Steam (from CAN — Primary) and (from HA — Fallback)
  // -------------------------------------------------------------------------
  void set_supply_sensors_can(sensor::Sensor *t, sensor::Sensor *rh) {
    supply_can_temp_sensor_ = t;
    supply_can_rh_sensor_ = rh;
  }

  void set_supply_sensors_ha(sensor::Sensor *t, sensor::Sensor *rh) {
    supply_ha_temp_sensor_ = t;
    supply_ha_rh_sensor_ = rh;
  }

  // Target Setpoint (from HA)
  void set_target_dew_point_sensor(sensor::Sensor *s) { target_dew_point_sensor = s; }

  // Max capacity (ESPHome sensor component)
  void set_max_capacity_sensor(sensor::Sensor *s) { max_capacity_sensor_ = s; }

  // Read-only observation seam. Diagnostics never receive an actuator handle.
  float diagnostic_commanded_voltage() const { return steam_voltage_; }
  bool diagnostic_faulted() const { return fsm_state_ == FAULT; }

  // Manual reset (ESPHome button component)
  void set_manual_reset_button(button::Button *b) { manual_reset_button_ = b; }

  // PID Tuning (ESPHome number components)
  void set_kp_a_number(number::Number *n) { kp_a_number_ = n; }
  void set_ki_a_number(number::Number *n) { ki_a_number_ = n; }
  void set_kp_b_number(number::Number *n) { kp_b_number_ = n; }
  void set_ki_b_number(number::Number *n) { ki_b_number_ = n; }

  // Outputs
  void set_steam_dac(output::FloatOutput *o) { steam_dac_ = o; }
  void set_fan_dac(output::FloatOutput *o) { fan_dac_ = o; }
  void set_fan_speed_callback(std::function<void(const char *)> cb) { fan_speed_callback_ = std::move(cb); }
  void set_fan_optimizer_enabled(bool enabled) { fan_optimizer_enabled_ = enabled; }
  void set_fan_high_enabled(bool enabled) { fan_high_enabled_ = enabled; }
  void set_fan_high_m3h(float flow_m3h) { fan_high_m3h_ = flow_m3h; }
  void set_eco_auto_target_enabled(bool enabled) { eco_auto_target_enabled_ = enabled; }
  void set_adaptive_leakage_pinned(bool pinned) { adaptive_leakage_pinned_ = pinned; }
  void set_natural_infiltration_cfm(float cfm) {
    if (std::isfinite(cfm) && cfm > 0.0f) {
      natural_infiltration_cfm_ = cfm;
      effective_leakage_m3_h_ = cfm / 0.5886f;
    }
  }

  // Text sensors for HA visibility
  void set_fsm_text(text_sensor::TextSensor *s) { fsm_text_ = s; }
  void set_fault_text(text_sensor::TextSensor *s) { fault_text_ = s; }

  // =========================================================================
  // Opt-in Telemetry Sensors
  // =========================================================================
  void set_tel_feasibility_max_achievable_dp(sensor::Sensor *s) { tel_feasibility_max_achievable_dp_ = s; }
  void set_tel_feasibility_total_loss_cfm(sensor::Sensor *s) { tel_feasibility_total_loss_cfm_ = s; }
  void set_tel_loop_a_pv_room_dp(sensor::Sensor *s) { tel_loop_a_pv_room_dp_ = s; }
  void set_tel_loop_a_error(sensor::Sensor *s) { tel_loop_a_error_ = s; }
  void set_tel_loop_a_p_term(sensor::Sensor *s) { tel_loop_a_p_term_ = s; }
  void set_tel_loop_a_i_term(sensor::Sensor *s) { tel_loop_a_i_term_ = s; }
  void set_tel_loop_a_integrator(sensor::Sensor *s) { tel_loop_a_integrator_ = s; }
  void set_tel_loop_a_output_target(sensor::Sensor *s) { tel_loop_a_output_target_ = s; }
  void set_tel_loop_b_pv_duct_dp(sensor::Sensor *s) { tel_loop_b_pv_duct_dp_ = s; }
  void set_tel_loop_b_error(sensor::Sensor *s) { tel_loop_b_error_ = s; }
  void set_tel_loop_b_v_ff(sensor::Sensor *s) { tel_loop_b_v_ff_ = s; }
  void set_tel_loop_b_p_term(sensor::Sensor *s) { tel_loop_b_p_term_ = s; }
  void set_tel_loop_b_i_term(sensor::Sensor *s) { tel_loop_b_i_term_ = s; }
  void set_tel_loop_b_integrator(sensor::Sensor *s) { tel_loop_b_integrator_ = s; }
  void set_tel_loop_b_ideal_voltage(sensor::Sensor *s) { tel_loop_b_ideal_voltage_ = s; }
  void set_tel_batch_stasis_timer_sec(sensor::Sensor *s) { tel_batch_stasis_timer_sec_ = s; }
  void set_tel_batch_zero_volt_ticks(sensor::Sensor *s) { tel_batch_zero_volt_ticks_ = s; }
  void set_tel_limiters_ceiling_volts(sensor::Sensor *s) { tel_limiters_ceiling_volts_ = s; }
  void set_tel_physics_duct_derivative(sensor::Sensor *s) { tel_physics_duct_derivative_ = s; }
  void set_tel_physics_structure_velocity(sensor::Sensor *s) { tel_physics_structure_velocity_ = s; }
  void set_tel_psychro_pre_steam_dp(sensor::Sensor *s) { tel_psychro_pre_steam_dp_ = s; }
  void set_tel_psychro_outdoor_dp(sensor::Sensor *s) { tel_psychro_outdoor_dp_ = s; }
  void set_tel_psychro_duct_rh_ema(sensor::Sensor *s) { tel_psychro_duct_rh_ema_ = s; }
  void set_tel_io_volts_out(sensor::Sensor *s) { tel_io_volts_out_ = s; }
  void set_tel_io_steam_mass_lbs(sensor::Sensor *s) { tel_io_steam_mass_lbs_ = s; }
  void set_tel_health_chi_ema(sensor::Sensor *s) { tel_health_chi_ema_ = s; }
  void set_tel_health_chi_instant(sensor::Sensor *s) { tel_health_chi_instant_ = s; }
  void set_tel_health_effective_max(sensor::Sensor *s) { tel_health_effective_max_ = s; }
  void set_tel_health_measured_steam(sensor::Sensor *s) { tel_health_measured_steam_ = s; }
  void set_tel_health_production_efficiency(sensor::Sensor *s) { tel_health_production_efficiency_ = s; }
  void set_tel_health_boil_status(text_sensor::TextSensor *s) { tel_health_boil_status_ = s; }

  void set_tel_feasibility_is_infeasible(binary_sensor::BinarySensor *s) { tel_feasibility_is_infeasible_ = s; }
  void set_tel_batch_boil_achieved(binary_sensor::BinarySensor *s) { tel_batch_boil_achieved_ = s; }
  void set_tel_batch_stasis_active(binary_sensor::BinarySensor *s) { tel_batch_stasis_active_ = s; }
  void set_tel_psychro_duct_temp_fallback_active(binary_sensor::BinarySensor *s) {
    tel_psychro_duct_temp_fallback_active_ = s;
  }

  void set_tel_limiters_active_limit(text_sensor::TextSensor *s) { tel_limiters_active_limit_ = s; }

  // =========================================================================
  // COMPONENT LIFECYCLE
  // =========================================================================
  void setup() override;
  void update() override;

 private:
  // =========================================================================
  // CONSTANTS
  // =========================================================================
  static constexpr float P_ATM = 88.6f;
  static constexpr float RHO = 1.041f;      // kg/m^3 (SI — used in feasibility horizon)
  static constexpr float RHO_IMP = 0.065f;  // lbs/ft^3 (imperial — used in diagnostics / boiler curve)
  static constexpr float EMA_ALPHA = 0.1f;
  static constexpr float CHI_ALPHA = 0.00006f;
  static constexpr float MAX_DUCT_DP = 15.56f;  // 60F in C
  static constexpr float MIN_DUCT_DP = -1.11f;  // 30F in C
  static constexpr float SLEW_RATE = 0.5f;
  static constexpr float SOLENOID_MIN = 3.5f;      // v2.3.1 hardware constraint
  static constexpr float DEADBAND = 1.5f / 1.8f;   // Exact 1.5F in C
  static constexpr int DUCT_DP_HISTORY_LEN = 13;   // 13 samples = 12 intervals (60s delta)
  static constexpr int STASIS_DURATION_SEC = 900;  // 15 min = 180 ticks * 5s
  static constexpr float TURBO_STEAM_THRESH = 9.5f;
  static constexpr float TURBO_RH_THRESH = 82.0f;
  static constexpr float TURBO_DEFICIT_THRESH = 1.67f;  // 3.0F in C
  static constexpr float TURBO_FLOW_CONFIRM = 340.0f;   // 200 CFM in m3/h
  static constexpr int TURBO_TIMEOUT_TICKS = 12;
  static constexpr int TURBO_LOCKOUT_DURATION = 360;
  static constexpr int FAULT_CLEAR_TICKS = 12;
  static constexpr int PURGE_MAX_TICKS = 120;
  static constexpr int CLOGGED_FILTER_TICKS = 2880;
  static constexpr int DEADMAN_TIMEOUT_MS = 120000;
  static constexpr uint32_t SENSOR_LOSS_GRACE_MS = 60000;
  static constexpr int BOILING_MIN_TICKS = 120;
  static constexpr float BOILING_MIN_VOLTAGE = 1.0f;
  static constexpr float DEFAULT_TARGET_DP = 4.44f;       // 40.0F in C default
  static constexpr float DEFAULT_MAX_CAPACITY = 2.0911f;  // 4.61 lbs/hr in kg/hr
  static constexpr int NVS_PERSIST_TICKS = 60;
  static constexpr float ADAPTIVE_LEAKAGE_DEFAULT_CFM = 30.0f;
  static constexpr float ADAPTIVE_LEAKAGE_MIN_M3H = 20.0f;
  static constexpr float ADAPTIVE_LEAKAGE_MAX_M3H = 200.0f;
  static constexpr float ADAPTIVE_LEAKAGE_WINDOW_H = 2.0f;
  static constexpr float ADAPTIVE_LEAKAGE_TAU_H = 72.0f;
  static constexpr float ADAPTIVE_LEAKAGE_VOLUME_M3 = 1060.5f;
  static constexpr float ADAPTIVE_LEAKAGE_U_EFF = 6.351412f;  // 1 + 11 * (1 - exp(-2/3))
  static constexpr float ADAPTIVE_LEAKAGE_MIN_GRAD = 1.041f * 0.0012f;
  static constexpr float ADAPTIVE_LEAKAGE_MIN_STEAM_KG_H = 0.30f;
  static constexpr float ADAPTIVE_LEAKAGE_WIN_CLIP_LO = 0.0f;
  static constexpr float ADAPTIVE_LEAKAGE_WIN_CLIP_HI = 260.0f;
  static constexpr float ADAPTIVE_LEAKAGE_PRIOR_GRAD = 0.004f;
  static constexpr float BOILER_CURVE_RAMP_UP_SETTLE_SEC = 300.0f;
  static constexpr float BOILER_CURVE_STEP_DOWN_SETTLE_SEC = 1800.0f;
  static constexpr float STASIS_MIN_IGNITION_VOLTS = 4.5f;
  static constexpr float WARM_RESTART_STEAM_LB_H = 1.0f;
  static constexpr float WARM_RESTART_MIN_DUCT_RH = 45.0f;
  static constexpr float LOW_DOWNSHIFT_MAX_DUCT_DERIV_C = 1.0f / 1.8f;  // 1.0 F/min in C/min
  static constexpr int IGNITION_FAN_SETTLE_TICKS = 24;                  // 120s post-shatter / warm-restart settle
  static constexpr float REFILL_DIP_STEP_RH = 4.0f;
  static constexpr float REFILL_DIP_DROP_RH = 6.0f;
  static constexpr int REFILL_FREEZE_TICKS = 24;
  static constexpr int REFILL_DRAIN_MAX_TICKS = 72;
  static constexpr float REFILL_COLLAPSED_STEAM_LB_H = 0.60f;
  static constexpr int REFILL_REBOUND_GRACE_TICKS = 18;
  static constexpr float REFILL_REBOUND_MIN_RH = 77.5f;
  static constexpr float REFILL_REBOUND_SLOPE_RH = 80.0f;
  static constexpr float BOILER_CURVE_REFILL_SETTLE_SEC = 180.0f;
  static constexpr float QUANTIZED_RH_STEP_MAX = 1.5f;
  static constexpr int UP_SLEW_TICKS = 9;
  static constexpr float NEAR_CEILING_RH = 74.0f;
  static constexpr int NEAR_CEILING_UP_SLEW_TICKS = 36;
  static constexpr float CEILING_HOLD_UP_RH = 76.5f;
  static constexpr int DOWN_SLEW_TICKS = 4;
  static constexpr float CEILING_TRIM_DEADBAND_C = 0.3f / 1.8f;
  static constexpr float ECO_TARGET_MARGIN_C = 0.0f;
  static constexpr float ECO_TARGET_FLOOR_C = (35.0f - 32.0f) / 1.8f;
  static constexpr float ECO_TARGET_STEP_HYSTERESIS_C = 0.5f / 1.8f;
  static constexpr int ECO_TARGET_ENGAGE_TICKS = 60;
  static constexpr int ECO_TARGET_REVERT_TICKS = 60;
  static constexpr float ECO_TARGET_HIGH_INFIL_M3H = 90.0f;
  static constexpr float ECO_ANTI_DRYOUT_MARGIN_C = 1.1f / 1.8f;
  static constexpr float SUSTAINED_DUTY_FACTOR = 0.90f;
  static constexpr int DUTY_OBS_MIN_TICKS = 360;
  static constexpr int DUTY_OBS_WINDOW_TICKS = 720;
  static constexpr float DUTY_OBS_MIN_FACTOR = 0.65f;
  static constexpr int DUTY_IDLE_RESET_TICKS = 180;
  static constexpr int DUTY_REHEAT_PAUSE_TICKS = 12;
  static constexpr float DUTY_REHEAT_SETTLE_SEC = 180.0f;
  static constexpr int FAN_HANDBACK_MAX_RETRIES = 12;
  static constexpr float WIND_STACK_CS = 0.0299f;
  static constexpr float WIND_STACK_CW = 0.0086f;
  static constexpr float WIND_STACK_REF_DT_F = 25.0f;
  static constexpr float WIND_STACK_REF_WIND_MPH = 5.0f;
  static constexpr float WIND_SPEED_MAX_VALID_MPH = 150.0f;
  static constexpr float WIND_FACTOR_MIN = 0.55f;
  static constexpr float WIND_FACTOR_MAX = 2.50f;
  static constexpr float VELOCITY_SAMPLE_INTERVAL_SEC = 60.0f;
  static constexpr int VELOCITY_MIN_SAMPLES = 15;
  static constexpr double VELOCITY_MIN_SPAN_SEC = 840.0;
  static constexpr double VELOCITY_WINDOW_SEC = 3600.0;
  static constexpr int VELOCITY_MAX_SAMPLES = 64;
  static constexpr float ERV_ETA_L_DEFAULT = 0.55f;
  static constexpr float ERV_ETA_L_MIN = 0.35f;  // Enthalpy/ERV core lower bound
  static constexpr float ERV_ETA_L_MAX = 0.70f;  // Enthalpy/ERV core upper bound
  static constexpr float ERV_ETA_L_MIN_GRAD_G_KG = 1.5f;

  // =========================================================================
  // STATE VARIABLES
  // =========================================================================

  // Tick management
  uint32_t tick_counter_ = 0;
  float dt_ = 5.0f;
  uint32_t last_tick_ms_ = 0;
  uint32_t last_ha_update_ms_ = 0;

  // Duct DP History for derivative (60s = 12 intervals across 13 samples)
  float duct_dp_history_[DUCT_DP_HISTORY_LEN] = {0.0f};
  int history_idx_ = 0;
  bool history_filled_ = false;

  // Timers
  int turbo_lockout_ticks_ = 0;
  int fault_clear_ticks_ = 0;
  int turbo_wait_ticks_ = 0;
  int purge_ticks_ = 0;
  int clogged_filter_ticks_ = 0;
  int active_cruise_ticks_ = 0;

  // FSM
  State fsm_state_ = STANDBY;
  std::string fault_reason_ = "NONE";
  std::string pending_sensor_fault_reason_ = "Sensor Failure";

  // Feasibility Horizon & Transient Eco Target
  bool is_target_infeasible_ = false;
  float max_achievable_dp_ = 0.0f;
  float total_loss_cfm_ = 0.0f;
  float last_boiler_max_lb_h_ = NAN;
  float last_duct_cap_78_lb_h_ = NAN;
  bool eco_auto_target_enabled_ = false;
  float effective_target_dp_ = DEFAULT_TARGET_DP;
  bool eco_target_active_ = false;
  std::string eco_target_reason_ = "NONE";
  std::string eco_target_last_transition_ = "NONE";
  float eco_target_prev_dp_ = NAN;
  int eco_infeasible_ticks_ = 0;
  int eco_feasible_ticks_ = 0;

  // Batch Sequencer (Loop B)
  uint32_t zero_volt_ticks_ = 0;
  bool boil_achieved_ = false;
  bool stasis_active_ = false;
  int stasis_timer_sec_ = 0;
  float stasis_voltage_ = 9.5f;
  float ideal_voltage_ = 0.0f;
  int upward_rate_ticks_ = 0;
  int downward_rate_ticks_ = 0;

#if defined(DESK_MODE) || defined(LEGACY_BASELINE)
  // Shadow Integrator (Mode C — Desk Mode only)
  float shadow_prod_voltage_ = -1.0f;
  bool shadow_mode_active_ = false;
  uint32_t shadow_last_update_ms_ = 0;
#endif

  // Physical Metrics & Limiters
  float duct_derivative_ = 0.0f;
  float structure_velocity_ = 0.0f;
  std::string active_limit_ = "NONE";
  float ceiling_volts_ = 0.0f;

  // Control
  float steam_voltage_ = 0.0f;
  float fan_voltage_ = 0.0f;
  float integrator_a_ = 0.0f;
  float integrator_b_ = 0.0f;
  float loop_b_active_error_ = 0.0f;
  bool loop_b_error_valid_ = false;
  float target_duct_dp_ = DEFAULT_TARGET_DP;  // Default 40.0F (4.44C)

  // =========================================================================
  // PSYCHROMETRIC INTERNAL STATE TRACKING & TIMEOUTS
  // =========================================================================
  float house_temp_avg_ = 0.0f;
  float house_rh_avg_ = 0.0f;
  float room_dp_ = 0.0f;  // Represents the calculated "Inside" condition
  float room_w_ = 0.0f;
  uint32_t last_valid_room_dp_time_ = 0;

  float target_room_dp_ = 0.0f;

  float supply_t_ = 0.0f;  // Represents the physical pre-steam air
  float supply_rh_ = 0.0f;
  float supply_dp_ = 0.0f;
  float supply_w_ = 0.0f;
  uint32_t last_valid_supply_w_time_ = 0;

  float outdoor_t_ = NAN;
  float outdoor_dp_ = 0.0f;
  float outdoor_w_ = 0.0f;
  float supply_flow_ = 0.0f;
  float extract_flow_ = 0.0f;
  float bypass_pct_ = 0.0f;
  float max_capacity_ = DEFAULT_MAX_CAPACITY;
  bool using_fallback_ = false;

  float duct_dp_ = 0.0f;
  float duct_w_ = 0.0f;
  float duct_temp_ = 0.0f;
  float duct_rh_ = 0.0f;
  float raw_duct_rh_ = 0.0f;
  bool duct_temp_fallback_active_ = false;
  bool duct_rh_cached_ = false;

  // EMA state
  float ema_duct_temp_ = 0.0f;
  float ema_duct_rh_ = 0.0f;
  bool ema_duct_initialized_ = false;
  float ema_supply_flow_ = 0.0f;
  bool ema_flow_initialized_ = false;

  // Cached HA values (survive disconnect)
  float cached_target_dp_ = DEFAULT_TARGET_DP;
#ifdef LEGACY_BASELINE
  float cached_extract_temp_ = NAN;
  float cached_extract_rh_ = NAN;
#endif

  // Short raw-sensor debounce cache for transient HA/CAN dropouts.
  SensorLossCache duct_temp_cache_;
  SensorLossCache duct_rh_cache_;
  SensorLossCache supply_flow_cache_;
  SensorLossCache extract_flow_cache_;
  SensorLossCache bypass_cache_;
  SensorLossCache bypass_ha_cache_;
  SensorLossCache outdoor_temp_cache_;
  SensorLossCache outdoor_rh_cache_;
  SensorLossCache house_temp_cache_;
  SensorLossCache house_rh_cache_;
  SensorLossCache extract_can_temp_cache_;
  SensorLossCache extract_can_rh_cache_;
  SensorLossCache extract_ha_temp_cache_;
  SensorLossCache extract_ha_rh_cache_;
  SensorLossCache supply_can_temp_cache_;
  SensorLossCache supply_can_rh_cache_;
  SensorLossCache supply_ha_temp_cache_;
  SensorLossCache supply_ha_rh_cache_;
  SensorLossCache target_dew_point_cache_;
  SensorLossCache max_capacity_cache_;

  // Diagnostics
  float chi_ema_ = 1.0f;
  float chi_instant_ = 0.0f;
  bool chi_eligible_ = false;
  std::string boil_status_ = "COLD";
  float steam_mass_kg_hr_ = 0.0f;
  float net_flux_ = 0.0f;
  float vent_loss_ = 0.0f;
  float loss_infil_ = 0.0f;
  float effective_steam_lbs_hr_ = 0.0f;
  float v_ff_ = 0.0f;
  float last_measured_steam_ = 0.0f;
  float natural_infiltration_cfm_ = ADAPTIVE_LEAKAGE_DEFAULT_CFM;
  double ema_leak_grad_ = ADAPTIVE_LEAKAGE_PRIOR_GRAD;
  double ema_leak_num_ = (ADAPTIVE_LEAKAGE_DEFAULT_CFM / 0.5886) * ADAPTIVE_LEAKAGE_PRIOR_GRAD;
  uint32_t adaptive_leakage_windows_ = 0;
  double leak_window_sec_ = 0.0;
  double leak_w_start_ = NAN;
  double leak_int_steam_kg_ = 0.0;
  double leak_int_vent_kg_ = 0.0;
  double leak_int_grad_ = 0.0;
  double leak_int_grad_wf_ = 0.0;
  bool adaptive_leakage_pinned_ = false;
  float wind_speed_mph_ = NAN;
  float leakage_wind_factor_ = 1.0f;
  float effective_leakage_m3_h_ = ADAPTIVE_LEAKAGE_DEFAULT_CFM / 0.5886f;
  float effective_duty_factor_ = SUSTAINED_DUTY_FACTOR;
  float duty_ratios_[DUTY_OBS_WINDOW_TICKS] = {};
  int duty_ratio_head_ = 0;
  int duty_ratio_count_ = 0;
  int duty_idle_ticks_ = 0;
  float duty_last_volts_ = 0.0f;
  int duty_zero_ticks_ = 0;
  float duty_reheat_settle_sec_ = 0.0f;
  double vel_sample_t_[VELOCITY_MAX_SAMPLES] = {};
  float vel_sample_dp_[VELOCITY_MAX_SAMPLES] = {};
  int vel_sample_head_ = 0;
  int vel_sample_count_ = 0;

  // Economy advisory (observe-only; never changes target)
  float economy_negative_streak_sec_ = 0.0f;
  float economy_severe_streak_sec_ = 0.0f;
  float economy_recovery_streak_sec_ = 0.0f;
  bool economy_advisory_active_ = false;
  bool economy_advisory_severe_ = false;
  bool economy_steaming_active_ = false;
  bool economy_useful_demand_ = false;
  bool economy_passive_import_candidate_ = false;
  float economy_passive_import_lbs_hr_ = 0.0f;
  float economy_passive_export_lbs_hr_ = 0.0f;
  float economy_advisory_target_delta_ = 0.0f;
  std::string economy_advisory_reason_ = "CLEAR";

  // Persisted order. Minimum fire is the only normal half-volt step below 4 V.
  static constexpr int BOILER_CURVE_BINS = 4;
#ifdef LEGACY_BASELINE
  // The offline comparison compiles the archived controller against this header.
  static constexpr float BOILER_CURVE_V_MIN = 2.0f;
  static constexpr float BOILER_CURVE_V_STEP = 2.0f;
#endif
  struct BoilerCurveBand {
    float lower_v;
    float anchor_v;
  };
  static constexpr BoilerCurveBand BOILER_CURVE_BANDS[BOILER_CURVE_BINS] = {
      {SOLENOID_MIN, SOLENOID_MIN}, {4.0f, 5.0f}, {6.0f, 7.0f}, {8.0f, 9.0f}};
  static constexpr int BOILER_CURVE_MIN_SAMPLES = 50;
  static constexpr float BOILER_CURVE_ALPHA = 0.002f;
  float boiler_curve_[4] = {0.0f, 0.0f, 0.0f, 0.0f};
  uint32_t boiler_curve_counts_[4] = {0, 0, 0, 0};
  int curve_last_bin_ = -1;
  float curve_bin_dwell_sec_ = 0.0f;
  float curve_settle_required_sec_ = 0.0f;
  float curve_refill_recover_sec_ = 0.0f;

  // Adaptive anti-cycling state (matches Python Digital Twin)
  bool ever_fired_ = false;
  bool boot_steaming_checked_ = false;
  bool warm_boot_pending_ = false;
  float last_raw_duct_rh_ = NAN;
  float raw_rh_unchanged_sec_ = 0.0f;
  float refill_peak_rh_ = NAN;
  float refill_min_rh_ = NAN;
  int refill_freeze_ticks_ = 0;
  int refill_total_ticks_ = 0;
  bool refill_deep_drain_ = false;
  int refill_rebound_grace_ticks_ = 0;
  int anti_cycle_run_ticks_ = 0;
  bool anti_cycle_braked_ = false;
  float startup_pulse_lb_h_ = 0.0f;
  bool startup_screen_blocked_ = false;
  float startup_pulse_hardware_cap() const;
  float baseline_startup_pulse() const;
  bool is_settled_steaming_cruise() const;
  bool startup_plume_saturates_at(float flow_m3h) const;
  bool startup_plume_saturates() const;
  bool duct_is_already_steaming() const;
  float stasis_ignition_voltage();
  void update_anti_cycle_state(bool was_firing);

  // Built-in Low(290) <-> Medium(355) <-> High(547) mass-balance fan optimizer (HA-independent via CAN PDOs)
  bool fan_optimizer_enabled_ = true;
  float fan_low_m3h_ = 290.0f;
  float fan_medium_m3h_ = 355.0f;
  float fan_high_m3h_ = 547.0f;
  bool fan_high_enabled_ = true;
  float fan_optimizer_margin_lb_h_ = 0.15f;
  int fan_optimizer_dwell_ticks_ = 180;
  int fan_optimizer_last_switch_ticks_ = -180;
  float fan_low_brake_cap_lb_h_ = -1.0f;
  float fan_medium_brake_cap_lb_h_ = -1.0f;
  int fan_ignition_settle_until_ticks_ = -1;
  std::string fan_optimizer_recommended_ = "Medium";
  std::string fan_optimizer_reason_ = "UNINITIALIZED";
  float fan_net_low_lb_h_ = 0.0f;
  float fan_net_medium_lb_h_ = 0.0f;
  float fan_net_high_lb_h_ = 0.0f;
  float fan_low_cap_lb_h_ = 0.0f;
  float fan_medium_cap_lb_h_ = 0.0f;
  bool fan_optimizer_owned_high_ = false;
  int fan_handback_retry_ticks_ = 0;
  std::string fan_optimizer_pre_high_speed_ = "Medium";
  std::function<void(const char *)> fan_speed_callback_;
  float get_min_fire_steam_rate() const;
  bool release_owned_high(const char *reason);
  std::string evaluate_optimal_fan_speed(const std::string &current_speed);
  void run_fan_optimizer();

  // NVS persistence
  ESPPreferenceObject pref_, recovery_pref_, leakage_pref_;
  bool leakage_pref_ready_ = false;
  DuctRecovery recovery_;
  struct FlowSample {
    double time = -100;
    float flow = 0;
  };
  FlowSample shadow_samples_[13]{};
  unsigned shadow_index_ = 0;
  float airflow_shadow_v_ = NAN;
  void update_airflow_shadow();
  RecoveryCheckpoint saved_recovery_{};
  double rh_report_ = NAN, flow_report_ = NAN;
  bool recovery_firing_ = false, recovery_demand_ = false, recovery_error_ = false;
  void apply_recovery(bool enabled);
  void setup_recovery();
  int nvs_persist_counter_ = 0;

  // Manual reset flag
  bool manual_reset_requested_ = false;

  // =========================================================================
  // SENSOR REFERENCES
  // =========================================================================
  // // Hardware
  sensor::Sensor *duct_temp_sensor_{nullptr};
  sensor::Sensor *duct_rh_sensor_{nullptr};
  sensor::Sensor *supply_flow_sensor_{nullptr};
  sensor::Sensor *supply_ha_flow_sensor_{nullptr};
  sensor::Sensor *extract_flow_sensor_{nullptr};
  sensor::Sensor *extract_ha_flow_sensor_{nullptr};
  sensor::Sensor *bypass_sensor_{nullptr};
  sensor::Sensor *bypass_ha_sensor_{nullptr};

  // Outdoor
  sensor::Sensor *outdoor_temp_sensor_{nullptr};
  sensor::Sensor *outdoor_rh_sensor_{nullptr};
  sensor::Sensor *wind_speed_sensor_{nullptr};

  // Tier 1: House Avg (Home Assistant)
  sensor::Sensor *house_temp_sensor_{nullptr};
  sensor::Sensor *house_rh_sensor_{nullptr};

  // Tier 2: Extract Air (CAN Bus -> HA Backup)
  sensor::Sensor *extract_can_temp_sensor_{nullptr};
  sensor::Sensor *extract_can_rh_sensor_{nullptr};
  sensor::Sensor *extract_ha_temp_sensor_{nullptr};
  sensor::Sensor *extract_ha_rh_sensor_{nullptr};

  // Tier 3: Supply Air / Pre-Steam (CAN Bus -> HA Backup)
  sensor::Sensor *supply_can_temp_sensor_{nullptr};
  sensor::Sensor *supply_can_rh_sensor_{nullptr};
  sensor::Sensor *supply_ha_temp_sensor_{nullptr};
  sensor::Sensor *supply_ha_rh_sensor_{nullptr};

  // Settings
  sensor::Sensor *max_capacity_sensor_{nullptr};
  sensor::Sensor *target_dew_point_sensor{nullptr};

  // PID Tuning Entity Numbersences
  number::Number *kp_a_number_ = nullptr;
  number::Number *ki_a_number_ = nullptr;
  number::Number *kp_b_number_ = nullptr;
  number::Number *ki_b_number_ = nullptr;
  button::Button *manual_reset_button_ = nullptr;

  // Output references
  output::FloatOutput *steam_dac_ = nullptr;
  output::FloatOutput *fan_dac_ = nullptr;

  // Text sensor references
  text_sensor::TextSensor *fsm_text_ = nullptr;
  text_sensor::TextSensor *fault_text_ = nullptr;

  // Opt-in Telemetry Pointers
  sensor::Sensor *tel_feasibility_max_achievable_dp_ = nullptr;
  sensor::Sensor *tel_feasibility_total_loss_cfm_ = nullptr;
  sensor::Sensor *tel_loop_a_pv_room_dp_ = nullptr;
  sensor::Sensor *tel_loop_a_error_ = nullptr;
  sensor::Sensor *tel_loop_a_p_term_ = nullptr;
  sensor::Sensor *tel_loop_a_i_term_ = nullptr;
  sensor::Sensor *tel_loop_a_integrator_ = nullptr;
  sensor::Sensor *tel_loop_a_output_target_ = nullptr;
  sensor::Sensor *tel_loop_b_pv_duct_dp_ = nullptr;
  sensor::Sensor *tel_loop_b_error_ = nullptr;
  sensor::Sensor *tel_loop_b_v_ff_ = nullptr;
  sensor::Sensor *tel_loop_b_p_term_ = nullptr;
  sensor::Sensor *tel_loop_b_i_term_ = nullptr;
  sensor::Sensor *tel_loop_b_integrator_ = nullptr;
  sensor::Sensor *tel_loop_b_ideal_voltage_ = nullptr;
  sensor::Sensor *tel_batch_stasis_timer_sec_ = nullptr;
  sensor::Sensor *tel_batch_zero_volt_ticks_ = nullptr;
  sensor::Sensor *tel_limiters_ceiling_volts_ = nullptr;
  sensor::Sensor *tel_physics_duct_derivative_ = nullptr;
  sensor::Sensor *tel_physics_structure_velocity_ = nullptr;
  sensor::Sensor *tel_psychro_pre_steam_dp_ = nullptr;
  sensor::Sensor *tel_psychro_outdoor_dp_ = nullptr;
  sensor::Sensor *tel_psychro_duct_rh_ema_ = nullptr;
  sensor::Sensor *tel_io_volts_out_ = nullptr;
  sensor::Sensor *tel_io_steam_mass_lbs_ = nullptr;
  sensor::Sensor *tel_health_chi_ema_ = nullptr;
  sensor::Sensor *tel_health_chi_instant_ = nullptr;
  sensor::Sensor *tel_health_effective_max_ = nullptr;
  sensor::Sensor *tel_health_measured_steam_ = nullptr;
  sensor::Sensor *tel_health_production_efficiency_ = nullptr;

  binary_sensor::BinarySensor *tel_feasibility_is_infeasible_ = nullptr;
  binary_sensor::BinarySensor *tel_batch_boil_achieved_ = nullptr;
  binary_sensor::BinarySensor *tel_batch_stasis_active_ = nullptr;
  binary_sensor::BinarySensor *tel_psychro_duct_temp_fallback_active_ = nullptr;

  text_sensor::TextSensor *tel_limiters_active_limit_ = nullptr;
  text_sensor::TextSensor *tel_health_boil_status_ = nullptr;

  // =========================================================================
  // PRIVATE METHODS (implemented in hapsic.cpp)
  // =========================================================================
  float ema(float current, float previous, bool initialized);
  float sensor_value(sensor::Sensor *s);
  float cached_sensor_value(sensor::Sensor *s, SensorLossCache &cache);

  bool read_sensors();
  bool execute_interlocks();
  void trigger_fault(const std::string &reason);
  void force_safe_outputs();
  void reset_control_state();
  void reset_refill_and_slope_state(bool clear_curve_recover = true);
  static float quantize_half_volt(float volts);
  void evaluate_fsm();
  std::string classify_eco_target_reason() const;
  void update_eco_target();
  static float normalize_wind_speed_mph(float raw_val, const char *unit_cstr);
  static float calc_wind_leakage_factor(float wind_mph, float room_t_c, float outdoor_t_c);
  float effective_leakage_m3_h() const;
  float effective_infiltration_cfm() const;
  float expected_steam_at_voltage(float voltage);
  void reset_observed_duty_factor();
  void update_observed_duty_factor();
  void record_velocity_sample(float room_dp_c, double now_sec);
  float calc_structure_velocity() const;
  void execute_loop_a();
  void execute_loop_b();
  float effective_loop_b_target_dp() const;
  void write_output();
  void run_diagnostics();
  void reset_adaptive_leakage_window();
  float adaptive_leakage_steam_lb_h() const;
  void update_adaptive_leakage();
  void restore_learning();
  void checkpoint_learning();
  std::string legacy_telemetry_json();
  void update_economy_advisory();
  void publish_telemetry();
  void update_display();
  void update_buttons();
  void publish_terminal_heartbeat();
  const char *state_name(State s);
  const char *reported_state();

  // Boiler characterization
  int boiler_curve_bin_idx(float voltage);
  float voltage_for_steam_rate(float target_lbs_hr);
  float get_effective_max_capacity();
};

}  // namespace hapsic
}  // namespace esphome
