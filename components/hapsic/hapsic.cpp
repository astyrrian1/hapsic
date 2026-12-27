// =============================================================================
// HAPSIC v2.19.1 — C++ Soft-PLC Physics Engine
// Target: M5Stack StamPLC (ESP32-S3) | ESPHome 2026.x External Component
//
// Implementation file — all method bodies
// =============================================================================

#include "hapsic.h"
#include <cctype>
#include "esphome/components/button/button.h"
#ifdef USE_MQTT
#include "esphome/components/mqtt/mqtt_client.h"
#endif
#include "esphome/components/binary_sensor/binary_sensor.h"
#include "esphome/components/number/number.h"
#include "esphome/components/output/float_output.h"
#include "esphome/components/sensor/sensor.h"
#include "esphome/components/switch/switch.h"
#include "esphome/components/text_sensor/text_sensor.h"
#include "esphome/core/hal.h"
#include "esphome/core/helpers.h"
#include "esphome/core/log.h"
#include "esphome/core/preferences.h"
#ifdef USE_ESP32
#include "M5StamPLC.h"
#include <M5GFX.h>
#include <M5Unified.h>
#include <esp_task_wdt.h>
#include <esp_timer.h>
#endif

namespace esphome {
namespace hapsic {

#ifdef USE_ESP32
using namespace m5gfx;
#else
#ifdef HAPSIC_CUSTOM_ESP_TIMER
uint64_t esp_timer_get_time();
#else
inline uint64_t esp_timer_get_time() {
  return millis() * 1000ULL;
}
#endif
#endif

// Native UI Canvas removed for debugging early-boot memory crashes
// M5Canvas ui_canvas(&M5StamPLC.Display);

// =============================================================================
// PSYCHROMETRICS
// =============================================================================

PsychResult MagnusTetens::calculate(float temp_c, float rh_percent, float pressure_kpa) {
  PsychResult result = {-40.0f, 0.0f, false};

  if (!std::isfinite(temp_c) || !std::isfinite(rh_percent) || !std::isfinite(pressure_kpa) || temp_c <= -B ||
      rh_percent < 0.0f || rh_percent > 100.0f || pressure_kpa <= 0.0f)
    return result;

  float es = 0.61121f * expf((A * temp_c) / (temp_c + B));
  float ea = es * (rh_percent / 100.0f);
  if (!std::isfinite(ea) || ea >= pressure_kpa)
    return result;

  if (ea <= 0.001f) {
    result.dew_point_c = -40.0f;
    result.mixing_ratio_g_kg = 0.0f;
    result.is_valid = true;
    return result;
  }

  float alpha = logf(ea / 0.61121f);
  float dp_c = (B * alpha) / (A - alpha);
  float mixing_ratio = 0.62198f * (ea / (pressure_kpa - ea)) * 1000.0f;
  if (!std::isfinite(dp_c) || !std::isfinite(mixing_ratio) || mixing_ratio < 0.0f)
    return result;
  result.dew_point_c = dp_c;
  result.mixing_ratio_g_kg = mixing_ratio;

  result.is_valid = true;
  return result;
}

float MagnusTetens::target_w_from_dp(float target_dp_c, float pressure_kpa) {
  float vp = 0.61121f * expf((A * target_dp_c) / (target_dp_c + B));
  if (pressure_kpa - vp > 0.01f) {
    return 0.62198f * (vp / (pressure_kpa - vp)) * 1000.0f;
  }
  return 0.0f;
}

float MagnusTetens::target_dp_from_w(float w_g_kg, float pressure_kpa) {
  if (std::isnan(w_g_kg) || w_g_kg < 0.0f)
    w_g_kg = 0.0f;
  float k = w_g_kg / 621.98f;
  float ea = (k * pressure_kpa) / (1.0f + k);
  if (ea <= 0.001f)
    return -40.0f;
  float alpha = logf(ea / 0.61121f);
  float dp_c = (243.04f * alpha) / (17.625f - alpha);
  return dp_c;
}

// =============================================================================
// SETUP — Safety Park Boot
// =============================================================================

void HapsicController::setup() {
  force_safe_outputs();
  ESP_LOGI("hapsic", "HAPSIC v2.19.1 — Safety Park Boot");

  // Allow hardware to settle before probing M5 internal buses
  delay(500);

#ifdef USE_ESP32
  // Initialize the M5StamPLC underlying hardware (Display, PMIC, Internal I2C)
  M5StamPLC_ptr = new m5::M5_STAMPLC();
  M5StamPLC.begin();
#endif

#ifdef USE_ESP32
  // Initialize watchdog (5 seconds, panic/reset on timeout)
  esp_task_wdt_config_t wdt_config = {
      .timeout_ms = 5000,
      .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,  // Monitor all idle tasks
      .trigger_panic = true,
  };
  esp_task_wdt_init(&wdt_config);
  esp_task_wdt_add(NULL);  // Add current task (main loop)
#endif

  fsm_state_ = INITIALIZING;
  fault_reason_ = "NONE";
  steam_voltage_ = 0.0f;
  fan_voltage_ = 0.0f;
  integrator_a_ = 0.0f;
  integrator_b_ = 0.0f;
  target_duct_dp_ = DEFAULT_TARGET_DP;
  tick_counter_ = 0;
  history_idx_ = 0;
  history_filled_ = false;
  duct_derivative_ = 0.0f;
  last_tick_ms_ = esp_timer_get_time() / 1000;
  last_ha_update_ms_ = esp_timer_get_time() / 1000;

  restore_learning();
  setup_recovery();

  // Reset PRD batch timers
  boil_achieved_ = false;
  ever_fired_ = false;
  boot_steaming_checked_ = false;
  warm_boot_pending_ = false;
  zero_volt_ticks_ = 0;
  stasis_active_ = false;
  stasis_timer_sec_ = 0;
  upward_rate_ticks_ = 0;
  downward_rate_ticks_ = 0;

  // Register button press callback for manual reset
  if (manual_reset_button_) {
    manual_reset_button_->add_on_press_callback([this]() {
      this->manual_reset_requested_ = true;
      ESP_LOGI("hapsic", "Manual reset button pressed");
    });
  }

#ifdef USE_ESP32
  M5StamPLC.Display.fillRect(0, 0, M5StamPLC.Display.width(), M5StamPLC.Display.height());
#endif
#ifdef DESK_MODE
  // Shadow Integrator: Subscribe to production MQTT for voltage tracking
#ifdef USE_MQTT
  if (mqtt::global_mqtt_client != nullptr) {
    mqtt::global_mqtt_client->subscribe(
        "hapsic/telemetry/state",
        [this](const std::string &topic, const std::string &payload) {
          // Parse io.steam_volts from production JSON
          // Simple extraction without full JSON parser
          auto pos = payload.find("\"steam_volts\":");
          if (pos == std::string::npos)
            pos = payload.find("\"volts_out\":");
          if (pos != std::string::npos) {
            auto colon = payload.find(':', pos);
            if (colon != std::string::npos) {
              float v = atof(payload.c_str() + colon + 1);
              if (v >= 0.0f && v <= 10.0f) {
                shadow_prod_voltage_ = v;
                shadow_mode_active_ = true;
                shadow_last_update_ms_ = millis();
              }
            }
          }
        },
        0);
    ESP_LOGI("hapsic",
             "SHADOW MODE: Subscribed to hapsic/telemetry/state for "
             "production voltage tracking");
  }
#endif
#endif

  ESP_LOGI("hapsic", "Boot complete. State=INITIALIZING, Steam=0V, Relay=OPEN");
}

// =============================================================================
// UPDATE — Master Tick (every 5 seconds)
// =============================================================================

void HapsicController::update() {
  chi_instant_ = 0;
  chi_eligible_ = false;
  last_measured_steam_ = 0;
  net_flux_ = NAN;
  vent_loss_ = NAN;
  boil_status_ = "COLD";

#ifdef USE_ESP32
  esp_task_wdt_reset();  // Pet the watchdog
#endif

  // Run the super-fast UI updates
  update_buttons();
  update_display();

  ESP_LOGI("hapsic", "HAPSIC Heartbeat - State: %s", reported_state());

  uint32_t now = esp_timer_get_time() / 1000;
  dt_ = (now - last_tick_ms_) / 1000.0f;
  if (dt_ > 10.0f)
    dt_ = 5.0f;
  if (dt_ < 0.1f)
    dt_ = 5.0f;
  last_tick_ms_ = now;

  tick_counter_++;

  if (turbo_lockout_ticks_ > 0)
    turbo_lockout_ticks_--;
  if (fsm_state_ == FAULT && fault_clear_ticks_ > 0)
    fault_clear_ticks_--;
  if (fsm_state_ == TURBO_PENDING)
    turbo_wait_ticks_++;
  if (fsm_state_ == HYGIENIC_PURGE)
    purge_ticks_++;
  if (fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO || fsm_state_ == TURBO_PENDING) {
    active_cruise_ticks_++;
  } else {
    active_cruise_ticks_ = 0;
  }

  recovery_firing_ = steam_voltage_ >= 3.5f;
  recovery_demand_ = false;
  bool sensors_ok = read_sensors();
  if (!sensors_ok) {
    reset_adaptive_leakage_window();
    steam_voltage_ = 0.0f;
    stasis_active_ = false;
    stasis_timer_sec_ = 0;
    upward_rate_ticks_ = 0;
    downward_rate_ticks_ = 0;
    startup_screen_blocked_ = false;
    fan_low_brake_cap_lb_h_ = -1.0f;
    fan_medium_brake_cap_lb_h_ = -1.0f;
    zero_volt_ticks_++;
    if (zero_volt_ticks_ >= 180) {
      boil_achieved_ = false;
      warm_boot_pending_ = false;
    }
    if (fsm_state_ != INITIALIZING) {
      trigger_fault(pending_sensor_fault_reason_);
    }
    apply_recovery(false);
    write_output();
    publish_telemetry();
    return;
  }

  if (!boot_steaming_checked_) {
    boot_steaming_checked_ = true;
    const float boot_ceiling = std::clamp(9.5f - ((duct_rh_ - 82.0f) * 1.6f), 0.0f, 9.5f);
    if (recovery_.record.mode == RecoveryMode::NORMAL && boot_ceiling >= SOLENOID_MIN && !ever_fired_ &&
        !boil_achieved_ && duct_is_already_steaming()) {
      boil_achieved_ = true;
      ever_fired_ = true;
      warm_boot_pending_ = true;
    }
  }

  // Update 13-sample Duct DP History ring buffer (12 intervals = 60s delta) after valid sensor read
  duct_dp_history_[history_idx_] = duct_dp_;
  history_idx_ = (history_idx_ + 1) % DUCT_DP_HISTORY_LEN;
  if (history_idx_ == 0)
    history_filled_ = true;
  if (history_filled_) {
    duct_derivative_ = duct_dp_ - duct_dp_history_[history_idx_];
  } else {
    duct_derivative_ = 0.0f;
  }

  record_velocity_sample(room_dp_, static_cast<double>(esp_timer_get_time()) / 1e6);
  structure_velocity_ = calc_structure_velocity();

  if (execute_interlocks()) {
    steam_voltage_ = 0.0f;
    stasis_active_ = false;
    stasis_timer_sec_ = 0;
    upward_rate_ticks_ = 0;
    downward_rate_ticks_ = 0;
    startup_screen_blocked_ = false;
    fan_low_brake_cap_lb_h_ = -1.0f;
    fan_medium_brake_cap_lb_h_ = -1.0f;
    zero_volt_ticks_++;
    if (zero_volt_ticks_ >= 180 || fsm_state_ == FAULT || fsm_state_ == MAINTENANCE_LOCKOUT) {
      boil_achieved_ = false;
      warm_boot_pending_ = false;
    }
    apply_recovery(false);
    write_output();
    publish_telemetry();
    return;
  }

  update_eco_target();
  evaluate_fsm();

  if (tick_counter_ % 12 == 0) {
    execute_loop_a();
  }

  if (fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO || fsm_state_ == TURBO_PENDING) {
    execute_loop_b();
  } else {
    steam_voltage_ = 0.0f;
    stasis_active_ = false;
    stasis_timer_sec_ = 0;
    upward_rate_ticks_ = 0;
    downward_rate_ticks_ = 0;
    startup_screen_blocked_ = false;
    fan_low_brake_cap_lb_h_ = -1.0f;
    fan_medium_brake_cap_lb_h_ = -1.0f;
    zero_volt_ticks_++;
    if (zero_volt_ticks_ >= 180 || fsm_state_ == FAULT || fsm_state_ == MAINTENANCE_LOCKOUT) {
      boil_achieved_ = false;
      warm_boot_pending_ = false;
    }
    loop_b_active_error_ = 0.0f;
    loop_b_error_valid_ = false;
    reset_refill_and_slope_state(true);
  }

  apply_recovery(fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO || fsm_state_ == TURBO_PENDING);
  update_anti_cycle_state(recovery_firing_);
  run_fan_optimizer();
  write_output();
  run_diagnostics();
  update_observed_duty_factor();
  update_economy_advisory();
  publish_telemetry();
}

// =============================================================================
// HELPERS
// =============================================================================

float HapsicController::ema(float current, float previous, bool initialized) {
  if (!initialized)
    return current;
  return (EMA_ALPHA * current) + ((1.0f - EMA_ALPHA) * previous);
}

float HapsicController::sensor_value(sensor::Sensor *s) {
  if (s == nullptr)
    return NAN;
  return s->state;
}

float HapsicController::cached_sensor_value(sensor::Sensor *s, SensorLossCache &cache) {
  uint32_t now_ms = esp_timer_get_time() / 1000;
  float raw_value = sensor_value(s);

  if (std::isfinite(raw_value)) {
    cache.value = raw_value;
    cache.last_valid_ms = now_ms;
    cache.missing_since_ms = 0;
    cache.has_value = true;
    return raw_value;
  }

  if (cache.missing_since_ms == 0)
    cache.missing_since_ms = now_ms;

  uint32_t last_valid_age_ms = cache.last_valid_ms > 0 ? now_ms - cache.last_valid_ms : SENSOR_LOSS_GRACE_MS;
  if (cache.has_value && last_valid_age_ms < SENSOR_LOSS_GRACE_MS)
    return cache.value;

  return NAN;
}

const char *HapsicController::state_name(State s) {
  switch (s) {
    case INITIALIZING:
      return "INITIALIZING";
    case STANDBY:
      return "STANDBY";
    case ACTIVE_CRUISE:
      return "ACTIVE_CRUISE";
    case TURBO_PENDING:
      return "TURBO_PENDING";
    case ACTIVE_TURBO:
      return "ACTIVE_TURBO";
    case HYGIENIC_PURGE:
      return "HYGIENIC_PURGE";
    case FAULT:
      return "FAULT";
    case MAINTENANCE_LOCKOUT:
      return "MAINTENANCE_LOCKOUT";
    default:
      return "UNKNOWN";
  }
}

// =============================================================================
// SENSOR READING
// =============================================================================

bool HapsicController::read_sensors() {
  pending_sensor_fault_reason_ = "Sensor Failure";
  for (auto *gain : {kp_a_number_, ki_a_number_, kp_b_number_, ki_b_number_}) {
    if (gain != nullptr && (!std::isfinite(gain->state) || gain->state < 0.0f)) {
      pending_sensor_fault_reason_ = "Invalid configured control gain";
      return false;
    }
  }

  // Fresh impossible RH is an input fault, not a missing report eligible for
  // cache/EMA substitution. Check before updating any valid-sample timestamps.
  for (auto *s : {house_rh_sensor_, extract_can_rh_sensor_, extract_ha_rh_sensor_, supply_can_rh_sensor_,
                  supply_ha_rh_sensor_, duct_rh_sensor_, outdoor_rh_sensor_}) {
    float rh = sensor_value(s);
    if (std::isfinite(rh) && (rh < 0.0f || rh > 100.0f)) {
      pending_sensor_fault_reason_ = "Relative humidity outside 0..100 percent";
      return false;
    }
  }

  // --- Supply flow & bypass (CAN) ---
  float raw_flow = cached_sensor_value(supply_flow_sensor_, supply_flow_cache_);
  if (std::isnan(raw_flow) || raw_flow < 20.0f) {
    pending_sensor_fault_reason_ = "Supply flow unavailable or unsafe";
    ESP_LOGW("hapsic", "CRITICAL: Supply flow sensor NaN");
    return false;
  }
  ema_supply_flow_ = ema(raw_flow, ema_supply_flow_, ema_flow_initialized_);
  ema_flow_initialized_ = true;
  supply_flow_ = ema_supply_flow_;

  float raw_extract = cached_sensor_value(extract_flow_sensor_, extract_flow_cache_);
  if (!std::isnan(raw_extract))
    extract_flow_ = raw_extract;

  // --- Bypass state ---
  float raw_bypass = cached_sensor_value(bypass_sensor_, bypass_cache_);
  float raw_ha_bypass = cached_sensor_value(bypass_ha_sensor_, bypass_ha_cache_);
  if (std::isnan(raw_bypass) && !std::isnan(raw_ha_bypass)) {
    raw_bypass = raw_ha_bypass;
  }

  if (!std::isnan(raw_bypass)) {
    bypass_pct_ = raw_bypass;
  }
  if (!std::isnan(raw_bypass) && (raw_bypass < 0.0f || raw_bypass > 5.0f)) {
    pending_sensor_fault_reason_ = "Unsafe Economizer Bypass";
    return false;
  }
  if (std::isnan(raw_extract) || raw_extract < 0.0f || std::isnan(raw_bypass)) {
    pending_sensor_fault_reason_ = "Extract flow or bypass unavailable";
    return false;
  }

  // --- Inside Conditions (Primary: House HA, Fallback 1: Extract CAN, Fallback
  // 2: Extract HA, Fallback 3: Cache) ---
  float house_t = cached_sensor_value(house_temp_sensor_, house_temp_cache_);
  float house_rh = cached_sensor_value(house_rh_sensor_, house_rh_cache_);
  float ext_can_t = cached_sensor_value(extract_can_temp_sensor_, extract_can_temp_cache_);
  float ext_can_rh = cached_sensor_value(extract_can_rh_sensor_, extract_can_rh_cache_);
  float ext_ha_t = cached_sensor_value(extract_ha_temp_sensor_, extract_ha_temp_cache_);
  float ext_ha_rh = cached_sensor_value(extract_ha_rh_sensor_, extract_ha_rh_cache_);

  float effective_room_temp = NAN;
  float effective_room_rh = NAN;
  uint32_t now_ms = esp_timer_get_time() / 1000;

  if (!std::isnan(house_t) && !std::isnan(house_rh)) {
    effective_room_temp = house_t;
    effective_room_rh = house_rh;
    using_fallback_ = false;
  } else if (!std::isnan(ext_can_t) && !std::isnan(ext_can_rh)) {
    effective_room_temp = ext_can_t;
    effective_room_rh = ext_can_rh;
    using_fallback_ = true;
    ESP_LOGW("hapsic", "House sensors NaN. Using Extract CAN fallback.");
  } else if (!std::isnan(ext_ha_t) && !std::isnan(ext_ha_rh)) {
    effective_room_temp = ext_ha_t;
    effective_room_rh = ext_ha_rh;
    using_fallback_ = true;
    ESP_LOGW("hapsic", "House & Extract CAN NaN. Using Extract HA fallback.");
  }

  if (!std::isnan(effective_room_temp) && !std::isnan(effective_room_rh)) {
    auto room_psych = MagnusTetens::calculate(effective_room_temp, effective_room_rh, P_ATM);
    if (!room_psych.is_valid)
      return false;
    if (room_psych.is_valid) {
      room_dp_ = room_psych.dew_point_c;
      room_w_ = room_psych.mixing_ratio_g_kg;
      house_temp_avg_ = effective_room_temp;
      house_rh_avg_ = effective_room_rh;
      last_valid_room_dp_time_ = now_ms;
    }
  } else {
    if (now_ms - last_valid_room_dp_time_ < 1800000 && last_valid_room_dp_time_ > 0) {
      ESP_LOGW("hapsic", "All Inside sensors NaN! Using cached DP (%.1fC). Expires in %u s", room_dp_,
               1800 - ((now_ms - last_valid_room_dp_time_) / 1000));
      using_fallback_ = true;
    } else {
      ESP_LOGE("hapsic", "CRITICAL: All Inside sensors failed and cache expired (>30m).");
      return false;  // Triggers "Sensor Failure" FAULT
    }
  }

  // --- Supply Conditions (Primary: Supply CAN, Fallback: Supply HA, Fallback
  // 3: Cache) ---
  float sup_can_t = cached_sensor_value(supply_can_temp_sensor_, supply_can_temp_cache_);
  float sup_can_rh = cached_sensor_value(supply_can_rh_sensor_, supply_can_rh_cache_);
  float sup_ha_t = cached_sensor_value(supply_ha_temp_sensor_, supply_ha_temp_cache_);
  float sup_ha_rh = cached_sensor_value(supply_ha_rh_sensor_, supply_ha_rh_cache_);

  float effective_supply_temp = NAN;
  float effective_supply_rh = NAN;

  if (!std::isnan(sup_can_t) && !std::isnan(sup_can_rh)) {
    effective_supply_temp = sup_can_t;
    effective_supply_rh = sup_can_rh;
  } else if (!std::isnan(sup_ha_t) && !std::isnan(sup_ha_rh)) {
    effective_supply_temp = sup_ha_t;
    effective_supply_rh = sup_ha_rh;
    ESP_LOGW("hapsic", "Supply CAN NaN. Using Supply HA fallback.");
  }

  if (!std::isnan(effective_supply_temp) && !std::isnan(effective_supply_rh)) {
    auto sup_psych = MagnusTetens::calculate(effective_supply_temp, effective_supply_rh, P_ATM);
    if (!sup_psych.is_valid)
      return false;
    if (sup_psych.is_valid) {
      supply_dp_ = sup_psych.dew_point_c;
      supply_w_ = sup_psych.mixing_ratio_g_kg;
      supply_t_ = effective_supply_temp;
      supply_rh_ = effective_supply_rh;
      last_valid_supply_w_time_ = now_ms;
    }
  }

  if (std::isnan(effective_supply_temp) || std::isnan(effective_supply_rh)) {
    if (now_ms - last_valid_supply_w_time_ < 1800000 && last_valid_supply_w_time_ > 0) {
      ESP_LOGW("hapsic",
               "All Supply sensors NaN! Using cached Supply W (%.1fg/kg). "
               "Expires in %u s",
               supply_w_, 1800 - ((now_ms - last_valid_supply_w_time_) / 1000));
    } else {
      ESP_LOGE("hapsic", "CRITICAL: All Supply sensors failed and cache expired (>30m).");
      return false;
    }
  }

  // --- Duct RH is critical; duct temperature can degrade to a warm fallback. ---
  float raw_duct_temp = cached_sensor_value(duct_temp_sensor_, duct_temp_cache_);
  float raw_duct_rh = cached_sensor_value(duct_rh_sensor_, duct_rh_cache_);

  if (std::isnan(raw_duct_rh)) {
    pending_sensor_fault_reason_ = "Duct RH Sensor Failure";
    ESP_LOGE("hapsic", "CRITICAL: Duct RH sensor NaN — temp=%.1f rh=%.1f", raw_duct_temp, raw_duct_rh);
    return false;
  }
  if (std::isfinite(raw_duct_temp) && !MagnusTetens::calculate(raw_duct_temp, raw_duct_rh, P_ATM).is_valid)
    return false;

  raw_duct_rh_ = raw_duct_rh;
  duct_rh_cached_ = (duct_rh_cache_.missing_since_ms != 0);
  ema_duct_rh_ = ema(raw_duct_rh, ema_duct_rh_, ema_duct_initialized_);
  duct_rh_ = ema_duct_rh_;

  if (std::isnan(raw_duct_temp)) {
    float fallback_temp = 21.1f;
    if (!std::isnan(duct_temp_))
      fallback_temp = std::max(fallback_temp, duct_temp_);
    if (!std::isnan(supply_t_))
      fallback_temp = std::max(fallback_temp, supply_t_);
    if (!std::isnan(house_temp_avg_))
      fallback_temp = std::max(fallback_temp, house_temp_avg_);

    duct_temp_fallback_active_ = true;
    duct_temp_ = fallback_temp;
    ema_duct_temp_ = std::max(ema_duct_temp_, fallback_temp);
    ESP_LOGW("hapsic", "Duct temp NaN. Using conservative fallback %.1fC with RH %.1f%%.", duct_temp_, duct_rh_);
  } else {
    duct_temp_fallback_active_ = false;
    ema_duct_temp_ = ema(raw_duct_temp, ema_duct_temp_, ema_duct_initialized_);
    duct_temp_ = ema_duct_temp_;
  }
  ema_duct_initialized_ = true;

  auto duct_psych = MagnusTetens::calculate(duct_temp_, duct_rh_, P_ATM);
  if (!duct_psych.is_valid)
    return false;
  if (duct_psych.is_valid) {
    duct_dp_ = duct_psych.dew_point_c;
    duct_w_ = duct_psych.mixing_ratio_g_kg;
  }

  // --- Outdoor conditions (CAN — reports in °C after filter) ---
  float od_temp_c = cached_sensor_value(outdoor_temp_sensor_, outdoor_temp_cache_);
  float od_rh = cached_sensor_value(outdoor_rh_sensor_, outdoor_rh_cache_);

  if (std::isnan(od_temp_c) || std::isnan(od_rh)) {
    od_temp_c = 10.0f;  // 50F in C
    od_rh = 50.0f;      // 50%
    ESP_LOGW("hapsic", "Outdoor sensor NaN, using DEFAULT (10C, 50%%)");
  }

  auto od_psych = MagnusTetens::calculate(od_temp_c, od_rh, P_ATM);
  if (!od_psych.is_valid)
    return false;
  if (od_psych.is_valid) {
    outdoor_t_ = od_temp_c;
    outdoor_dp_ = od_psych.dew_point_c;
    outdoor_w_ = od_psych.mixing_ratio_g_kg;
  }

  // --- Target setpoint (from HA, absolute DEW POINT format) ---
  float target_dp = sensor_value(target_dew_point_sensor);
  if (!std::isfinite(target_dp) || target_dp > 40.0f) {
    pending_sensor_fault_reason_ = "Invalid target dew point";
    return false;
  }
  cached_target_dp_ = target_dp;
  target_room_dp_ = cached_target_dp_;

  // --- Max capacity (from HA sensor) ---
  float mc = sensor_value(max_capacity_sensor_);
  if (!std::isfinite(mc) || mc <= 0.0f) {
    pending_sensor_fault_reason_ = "Invalid nameplate capacity";
    return false;
  }
  max_capacity_ = mc;

  // --- Mass Balance & Feasibility Horizon ---
  if (wind_speed_sensor_ != nullptr) {
    const auto unit_ref = wind_speed_sensor_->get_unit_of_measurement_ref();
    wind_speed_mph_ = normalize_wind_speed_mph(wind_speed_sensor_->state, unit_ref.c_str());
  }
  leakage_wind_factor_ =
      adaptive_leakage_pinned_ ? 1.0f : calc_wind_leakage_factor(wind_speed_mph_, house_temp_avg_, outdoor_t_);
  effective_leakage_m3_h_ = effective_leakage_m3_h();
  total_loss_cfm_ = effective_leakage_m3_h_ * 0.5886f;
  float total_m3h = supply_flow_ + effective_leakage_m3_h_;
  float duty_factor = (std::isfinite(effective_duty_factor_) && effective_duty_factor_ > 0.0f) ? effective_duty_factor_
                                                                                               : SUSTAINED_DUTY_FACTOR;

  if (total_m3h > 0.1f) {
    // Estimate live ERV latent recovery effectiveness (eta_l) so steady-state equilibrium is solved
    // directly from exogenous outdoor_w_ and stays invariant to room_w_ drift during STANDBY.
    float eta_l = ERV_ETA_L_DEFAULT;
    if (std::isfinite(room_w_) && std::isfinite(outdoor_w_) && std::isfinite(supply_w_) &&
        (room_w_ - outdoor_w_) > ERV_ETA_L_MIN_GRAD_G_KG) {
      eta_l = std::max(ERV_ETA_L_MIN, std::min(ERV_ETA_L_MAX, (supply_w_ - outdoor_w_) / (room_w_ - outdoor_w_)));
    }

    float vent_dry_air_kg_hr = supply_flow_ * 0.5886f * 60.0f * RHO_IMP * 0.453592f;
    float infil_dry_air_kg_hr = total_loss_cfm_ * 60.0f * RHO_IMP * 0.453592f;
    float eff_dry_air_kg_hr = vent_dry_air_kg_hr * (1.0f - eta_l) + infil_dry_air_kg_hr;

    float boiler_max_lb_hr = get_effective_max_capacity();
    float sustained_boiler_kg_hr = (boiler_max_lb_hr * duty_factor) * 0.453592f;
    float max_room_w = outdoor_w_ + ((sustained_boiler_kg_hr * 1000.0f) / eff_dry_air_kg_hr);

    float duct_cap_lb_hr = NAN;
    if (std::isfinite(supply_t_)) {
      double duct_t_c = static_cast<double>(supply_t_) + (1.5 / 1.8);
      if (std::isfinite(ema_duct_temp_))
        duct_t_c = std::max(static_cast<double>(ema_duct_temp_), duct_t_c);
      auto cap_psych = MagnusTetens::calculate(static_cast<float>(duct_t_c), 78.0f, P_ATM);
      if (cap_psych.is_valid) {
        // Closed-form steady-state equilibrium under 78%-RH duct cap at sustained duty D
        float duct_denom_kg_hr = vent_dry_air_kg_hr * (1.0f - (1.0f - duty_factor) * eta_l) + infil_dry_air_kg_hr;
        float max_room_w_duct =
            outdoor_w_ + (duty_factor * vent_dry_air_kg_hr * std::max(0.0f, cap_psych.mixing_ratio_g_kg - outdoor_w_)) /
                             duct_denom_kg_hr;
        duct_cap_lb_hr =
            (eff_dry_air_kg_hr * std::max(0.0f, max_room_w_duct - outdoor_w_) / 1000.0f) / (duty_factor * 0.453592f);
        max_room_w = std::min(max_room_w, max_room_w_duct);
      }
    }
    last_boiler_max_lb_h_ = boiler_max_lb_hr;
    last_duct_cap_78_lb_h_ = duct_cap_lb_hr;
    max_achievable_dp_ = MagnusTetens::target_dp_from_w(max_room_w, P_ATM);
  } else {
    last_boiler_max_lb_h_ = NAN;
    last_duct_cap_78_lb_h_ = NAN;
    max_achievable_dp_ = -40.0f;
  }

  // Hysteresis: SET at +0.5C, CLEAR at -0.25C (deadband prevents chatter)
  if (target_room_dp_ > (max_achievable_dp_ + 0.5f)) {
    is_target_infeasible_ = true;
  } else if (target_room_dp_ < (max_achievable_dp_ - 0.25f)) {
    is_target_infeasible_ = false;
  }
  if (!eco_target_active_) {
    effective_target_dp_ = target_room_dp_;
  }

  return true;
}

// =============================================================================
// INTERLOCKS
// =============================================================================

bool HapsicController::execute_interlocks() {
  if (fsm_state_ == INITIALIZING) {
    return false;  // Skip interlocks until we have valid sensors
  }

  if (fsm_state_ == MAINTENANCE_LOCKOUT) {
    if (manual_reset_requested_) {
      ESP_LOGI("hapsic", "Manual reset — exiting MAINTENANCE_LOCKOUT");
      fsm_state_ = STANDBY;
      clogged_filter_ticks_ = 0;
      manual_reset_requested_ = false;
      reset_control_state();
    }
    return true;
  }

  if (bypass_pct_ > 5.0f) {
    trigger_fault("Economizer Bypass Active");
    return true;
  }

  if (supply_flow_ < 20.0f) {
    trigger_fault("Zero Flow");
    return true;
  }

  if ((extract_flow_ - supply_flow_) > 50.0f) {
    clogged_filter_ticks_++;
    if (clogged_filter_ticks_ > CLOGGED_FILTER_TICKS) {
      ESP_LOGE("hapsic", "MAINTENANCE LOCKOUT: Clogged filter > 4 hours");
      fsm_state_ = MAINTENANCE_LOCKOUT;
      fault_reason_ = "Clogged Filter";
      stasis_active_ = false;
      stasis_timer_sec_ = 0;
      upward_rate_ticks_ = 0;
      downward_rate_ticks_ = 0;
      boil_achieved_ = false;
      warm_boot_pending_ = false;
      reset_observed_duty_factor();
      force_safe_outputs();
      return true;
    }
    trigger_fault("Defrost Imbalance");
    return true;
  } else {
    clogged_filter_ticks_ = 0;
  }

  if (fsm_state_ == FAULT) {
    if (fault_clear_ticks_ <= 0) {
      ESP_LOGI("hapsic", "Fault cleared — returning to STANDBY");
      fsm_state_ = STANDBY;
      fault_reason_ = "NONE";
      reset_control_state();
    }
    return true;
  }

  return false;
}

void HapsicController::trigger_fault(const std::string &reason) {
  stasis_active_ = false;
  stasis_timer_sec_ = 0;
  upward_rate_ticks_ = 0;
  downward_rate_ticks_ = 0;
  startup_screen_blocked_ = false;
  fan_low_brake_cap_lb_h_ = -1.0f;
  fan_medium_brake_cap_lb_h_ = -1.0f;
  boil_achieved_ = false;
  warm_boot_pending_ = false;
  reset_adaptive_leakage_window();
  reset_observed_duty_factor();
  release_owned_high("FAULT_HANDBACK");
  force_safe_outputs();
  if (fsm_state_ != FAULT && fsm_state_ != MAINTENANCE_LOCKOUT) {
    ESP_LOGW("hapsic", "FAULT: %s", reason.c_str());
    fsm_state_ = FAULT;
    fault_reason_ = reason;
    fault_clear_ticks_ = FAULT_CLEAR_TICKS;
  }
}

float HapsicController::quantize_half_volt(float volts) {
  const float scaled = volts * 2.0f;
  const float q = (scaled >= 0.0f) ? std::floor(scaled + 0.5f) : -std::floor(-scaled + 0.5f);
  return q / 2.0f;
}

void HapsicController::reset_refill_and_slope_state(bool clear_curve_recover) {
  last_raw_duct_rh_ = NAN;
  raw_rh_unchanged_sec_ = 0.0f;
  refill_peak_rh_ = NAN;
  refill_min_rh_ = NAN;
  refill_freeze_ticks_ = 0;
  refill_total_ticks_ = 0;
  refill_deep_drain_ = false;
  refill_rebound_grace_ticks_ = 0;
  if (clear_curve_recover) {
    curve_refill_recover_sec_ = 0.0f;
  }
}

void HapsicController::force_safe_outputs() {
  steam_voltage_ = 0.0f;
  fan_voltage_ = 0.0f;
  integrator_a_ = 0.0f;
  integrator_b_ = 0.0f;
  loop_b_active_error_ = 0.0f;
  loop_b_error_valid_ = false;
  reset_refill_and_slope_state(true);
  write_output();
}

void HapsicController::reset_control_state() {
  integrator_a_ = 0.0f;
  integrator_b_ = 0.0f;
  loop_b_active_error_ = 0.0f;
  loop_b_error_valid_ = false;
  steam_voltage_ = 0.0f;
  fan_voltage_ = 0.0f;
  stasis_active_ = false;
  stasis_timer_sec_ = 0;
  upward_rate_ticks_ = 0;
  downward_rate_ticks_ = 0;
  turbo_wait_ticks_ = 0;
  purge_ticks_ = 0;
  startup_screen_blocked_ = false;
  fan_low_brake_cap_lb_h_ = -1.0f;
  fan_medium_brake_cap_lb_h_ = -1.0f;
  reset_refill_and_slope_state(true);
}

// =============================================================================
// TRANSIENT ECO TARGET (Auto-Shed & Auto-Revert)
// =============================================================================

float HapsicController::normalize_wind_speed_mph(float raw_val, const char *unit_cstr) {
  if (!std::isfinite(raw_val) || raw_val < 0.0f) {
    return NAN;
  }
  std::string unit;
  if (unit_cstr != nullptr) {
    for (const char *p = unit_cstr; *p != '\0'; ++p) {
      unsigned char ch = static_cast<unsigned char>(*p);
      if (!std::isspace(ch)) {
        unit.push_back(static_cast<char>(std::tolower(ch)));
      }
    }
  }
  float mph = raw_val;
  if (unit.empty() || unit == "mph" || unit == "mi/h") {
    // Already mph
  } else if (unit == "km/h" || unit == "kmh" || unit == "kph") {
    mph = raw_val * 0.621371f;
  } else if (unit == "m/s" || unit == "mps") {
    mph = raw_val * 2.23694f;
  } else if (unit == "kn" || unit == "kt" || unit == "kts" || unit == "knots") {
    mph = raw_val * 1.15078f;
  } else if (unit == "ft/s" || unit == "fps") {
    mph = raw_val * 0.681818f;
  } else {
    return NAN;
  }
  if (!std::isfinite(mph) || mph < 0.0f || mph > WIND_SPEED_MAX_VALID_MPH) {
    return NAN;
  }
  return mph;
}

float HapsicController::calc_wind_leakage_factor(float wind_mph, float room_t_c, float outdoor_t_c) {
  if (!std::isfinite(wind_mph) || wind_mph < 0.0f || wind_mph > WIND_SPEED_MAX_VALID_MPH || !std::isfinite(room_t_c) ||
      !std::isfinite(outdoor_t_c)) {
    return 1.0f;
  }
  const float dt_f = std::min(150.0f, std::fabs(room_t_c - outdoor_t_c) * 1.8f);
  const float ref = std::sqrt(WIND_STACK_CS * WIND_STACK_REF_DT_F +
                              WIND_STACK_CW * WIND_STACK_REF_WIND_MPH * WIND_STACK_REF_WIND_MPH);
  const float cur = std::sqrt(WIND_STACK_CS * dt_f + WIND_STACK_CW * wind_mph * wind_mph);
  if (ref <= 0.0f) {
    return 1.0f;
  }
  return std::max(WIND_FACTOR_MIN, std::min(WIND_FACTOR_MAX, cur / ref));
}

float HapsicController::effective_leakage_m3_h() const {
  const float base_m3h = std::max(0.0f, natural_infiltration_cfm_ / 0.5886f);
  if (adaptive_leakage_pinned_) {
    return base_m3h;
  }
  if (!std::isfinite(wind_speed_mph_) || wind_speed_mph_ < 0.0f || wind_speed_mph_ > WIND_SPEED_MAX_VALID_MPH ||
      base_m3h <= 0.0f) {
    return base_m3h;
  }
  const float factor =
      (std::isfinite(leakage_wind_factor_) && leakage_wind_factor_ > 0.0f) ? leakage_wind_factor_ : 1.0f;
  const float max_eff = ADAPTIVE_LEAKAGE_MAX_M3H * WIND_FACTOR_MAX;
  return std::max(ADAPTIVE_LEAKAGE_MIN_M3H, std::min(max_eff, base_m3h * factor));
}

float HapsicController::effective_infiltration_cfm() const {
  return effective_leakage_m3_h() * 0.5886f;
}

float HapsicController::expected_steam_at_voltage(float voltage) {
  if (!std::isfinite(voltage) || voltage < 3.5f) {
    return 0.0f;
  }
  float trained_v[BOILER_CURVE_BINS] = {};
  float trained_r[BOILER_CURVE_BINS] = {};
  int n_trained = 0;
  for (int i = 0; i < BOILER_CURVE_BINS; ++i) {
    if (boiler_curve_counts_[i] >= BOILER_CURVE_MIN_SAMPLES && std::isfinite(boiler_curve_[i]) &&
        boiler_curve_[i] > 0.0f) {
      trained_v[n_trained] = BOILER_CURVE_BANDS[i].anchor_v;
      trained_r[n_trained] = boiler_curve_[i];
      n_trained++;
    }
  }
  if (n_trained == 0) {
    const float cap = get_effective_max_capacity();
    return std::isfinite(cap) ? std::max(0.0f, (voltage / 10.0f) * cap) : 0.0f;
  }
  const float v_clamped = std::min(9.5f, voltage);
  if (v_clamped <= trained_v[0]) {
    return std::max(0.0f, (v_clamped / trained_v[0]) * trained_r[0]);
  }
  for (int idx = 1; idx < n_trained; ++idx) {
    if (v_clamped <= trained_v[idx]) {
      const float v_lo = trained_v[idx - 1];
      const float r_lo = trained_r[idx - 1];
      const float v_hi = trained_v[idx];
      const float r_hi = trained_r[idx];
      const float frac = (v_clamped - v_lo) / (v_hi - v_lo);
      return std::max(0.0f, r_lo + frac * (r_hi - r_lo));
    }
  }
  const float v_last = trained_v[n_trained - 1];
  const float r_last = trained_r[n_trained - 1];
  float scaled = r_last * (v_clamped / v_last);
  const float nameplate = max_capacity_ / 0.453592f;
  const float eff_cap = get_effective_max_capacity();
  const float max_cap = std::max(std::isfinite(nameplate) ? nameplate : 0.0f, std::isfinite(eff_cap) ? eff_cap : 0.0f);
  if (max_cap > 0.0f) {
    scaled = std::min(scaled, max_cap);
  }
  return std::max(0.0f, scaled);
}

void HapsicController::reset_observed_duty_factor() {
  duty_ratio_head_ = 0;
  duty_ratio_count_ = 0;
  duty_idle_ticks_ = 0;
  duty_last_volts_ = 0.0f;
  duty_zero_ticks_ = 0;
  duty_reheat_settle_sec_ = 0.0f;
  effective_duty_factor_ = SUSTAINED_DUTY_FACTOR;
}

void HapsicController::update_observed_duty_factor() {
  if (fsm_state_ == FAULT || fsm_state_ == MAINTENANCE_LOCKOUT) {
    reset_observed_duty_factor();
    return;
  }
  const float volts = (std::isfinite(steam_voltage_) && steam_voltage_ > 0.0f) ? steam_voltage_ : 0.0f;
  if (volts < 3.5f) {
    duty_zero_ticks_++;
    duty_reheat_settle_sec_ = 0.0f;
  } else if (duty_last_volts_ < 3.5f) {
    const int paused_ticks = std::max(duty_zero_ticks_, static_cast<int>(zero_volt_ticks_));
    if (paused_ticks >= DUTY_REHEAT_PAUSE_TICKS) {
      duty_reheat_settle_sec_ = DUTY_REHEAT_SETTLE_SEC;
    }
    duty_zero_ticks_ = 0;
  }
  duty_last_volts_ = volts;

  const float dt_s = (std::isfinite(dt_) && dt_ > 0.0f && dt_ <= 120.0f) ? dt_ : 5.0f;
  const bool recovery_normal = (recovery_.record.mode == RecoveryMode::NORMAL);
  const bool demanding = (fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO) && recovery_normal &&
                         boil_achieved_ && !stasis_active_ && !duct_temp_fallback_active_ &&
                         std::isfinite(supply_flow_) && supply_flow_ >= 20.0f && std::isfinite(steam_voltage_) &&
                         steam_voltage_ >= 3.5f && std::isfinite(room_dp_) && std::isfinite(target_room_dp_) &&
                         room_dp_ < (target_room_dp_ - (0.5f / 1.8f));
  if (volts >= 3.5f && duty_reheat_settle_sec_ > 0.0f) {
    duty_reheat_settle_sec_ = std::max(0.0f, duty_reheat_settle_sec_ - dt_s);
    if (!demanding) {
      if (fsm_state_ == STANDBY || fsm_state_ == HYGIENIC_PURGE) {
        duty_idle_ticks_++;
        if (duty_idle_ticks_ >= DUTY_IDLE_RESET_TICKS) {
          reset_observed_duty_factor();
        }
      }
      return;
    }
    duty_idle_ticks_ = 0;
    return;
  }
  if (!demanding) {
    if (fsm_state_ == STANDBY || fsm_state_ == HYGIENIC_PURGE) {
      duty_idle_ticks_++;
      if (duty_idle_ticks_ >= DUTY_IDLE_RESET_TICKS) {
        reset_observed_duty_factor();
      }
    }
    return;
  }
  duty_idle_ticks_ = 0;
  const float theo_grains = (((volts / 10.0f) * max_capacity_) / 0.453592f) * (7000.0f / 60.0f);
  if (!std::isfinite(theo_grains) || theo_grains <= 100.0f) {
    return;
  }
  const float expected = expected_steam_at_voltage(steam_voltage_);
  if (!std::isfinite(expected) || expected < 0.5f) {
    return;
  }
  const float meas = (std::isfinite(last_measured_steam_) && last_measured_steam_ > 0.0f) ? last_measured_steam_ : 0.0f;
  const float ratio = std::max(0.0f, std::min(1.0f, meas / expected));
  duty_ratios_[duty_ratio_head_] = ratio;
  duty_ratio_head_ = (duty_ratio_head_ + 1) % DUTY_OBS_WINDOW_TICKS;
  if (duty_ratio_count_ < DUTY_OBS_WINDOW_TICKS) {
    duty_ratio_count_++;
  }
  if (duty_ratio_count_ >= DUTY_OBS_MIN_TICKS) {
    double sum = 0.0;
    for (int i = 0; i < duty_ratio_count_; ++i) {
      sum += static_cast<double>(duty_ratios_[i]);
    }
    const float avg_ratio = static_cast<float>(sum / static_cast<double>(duty_ratio_count_));
    effective_duty_factor_ = std::max(DUTY_OBS_MIN_FACTOR, std::min(SUSTAINED_DUTY_FACTOR, avg_ratio));
  } else {
    effective_duty_factor_ = SUSTAINED_DUTY_FACTOR;
  }
}

void HapsicController::record_velocity_sample(float room_dp_c, double now_sec) {
  if (!std::isfinite(room_dp_c) || !std::isfinite(now_sec)) {
    return;
  }
  if (vel_sample_count_ > 0) {
    const int newest = (vel_sample_head_ + VELOCITY_MAX_SAMPLES - 1) % VELOCITY_MAX_SAMPLES;
    if (now_sec < vel_sample_t_[newest]) {
      vel_sample_head_ = 0;
      vel_sample_count_ = 0;
    }
  }
  const double cutoff = now_sec - VELOCITY_WINDOW_SEC;
  while (vel_sample_count_ > 0) {
    const int oldest = (vel_sample_head_ + VELOCITY_MAX_SAMPLES - vel_sample_count_) % VELOCITY_MAX_SAMPLES;
    if (vel_sample_t_[oldest] < cutoff) {
      vel_sample_count_--;
    } else {
      break;
    }
  }
  bool should_append = (vel_sample_count_ == 0);
  if (!should_append) {
    const int newest = (vel_sample_head_ + VELOCITY_MAX_SAMPLES - 1) % VELOCITY_MAX_SAMPLES;
    should_append = (now_sec - vel_sample_t_[newest]) >= static_cast<double>(VELOCITY_SAMPLE_INTERVAL_SEC) - 1e-6;
  }
  if (should_append) {
    vel_sample_t_[vel_sample_head_] = now_sec;
    vel_sample_dp_[vel_sample_head_] = room_dp_c;
    vel_sample_head_ = (vel_sample_head_ + 1) % VELOCITY_MAX_SAMPLES;
    if (vel_sample_count_ < VELOCITY_MAX_SAMPLES) {
      vel_sample_count_++;
    }
  }
}

float HapsicController::calc_structure_velocity() const {
  if (vel_sample_count_ < VELOCITY_MIN_SAMPLES) {
    return 0.0f;
  }
  const int n = vel_sample_count_;
  const int oldest = (vel_sample_head_ + VELOCITY_MAX_SAMPLES - n) % VELOCITY_MAX_SAMPLES;
  const int newest = (vel_sample_head_ + VELOCITY_MAX_SAMPLES - 1) % VELOCITY_MAX_SAMPLES;
  const double t0 = vel_sample_t_[oldest];
  if ((vel_sample_t_[newest] - t0) < VELOCITY_MIN_SPAN_SEC) {
    return 0.0f;
  }
  const double dn = static_cast<double>(n);
  double sum_x = 0.0;
  double sum_x2 = 0.0;
  double sum_y = 0.0;
  double sum_xy = 0.0;
  for (int i = 0; i < n; ++i) {
    const int idx = (oldest + i) % VELOCITY_MAX_SAMPLES;
    const double x = (vel_sample_t_[idx] - t0) / 60.0;
    const double y = static_cast<double>(vel_sample_dp_[idx]);
    sum_x += x;
    sum_x2 += x * x;
    sum_y += y;
    sum_xy += x * y;
  }
  const double denom = dn * sum_x2 - sum_x * sum_x;
  if (denom <= 1e-9) {
    return 0.0f;
  }
  return static_cast<float>(((dn * sum_xy - sum_x * sum_y) / denom) * 60.0);
}

std::string HapsicController::classify_eco_target_reason() const {
  const bool duct_limited = std::isfinite(last_duct_cap_78_lb_h_) && std::isfinite(last_boiler_max_lb_h_) &&
                            (last_duct_cap_78_lb_h_ + 0.05f) < last_boiler_max_lb_h_;
  const float leak_m3h = effective_leakage_m3_h();
  const bool high_infil = std::isfinite(leak_m3h) && leak_m3h >= ECO_TARGET_HIGH_INFIL_M3H;
  if (duct_limited && high_infil)
    return "COLD_SUPPLY_AND_INFILTRATION";
  if (duct_limited)
    return "COLD_SUPPLY_DUCT_CAP";
  if (high_infil)
    return "HIGH_INFILTRATION";
  return "BOILER_CAPACITY";
}

void HapsicController::update_eco_target() {
  if (!eco_auto_target_enabled_ || !std::isfinite(target_room_dp_) || !std::isfinite(max_achievable_dp_)) {
    if (eco_target_active_) {
      eco_target_prev_dp_ = effective_target_dp_;
      eco_target_active_ = false;
      eco_target_last_transition_ = "DISABLED";
    }
    effective_target_dp_ = target_room_dp_;
    eco_target_reason_ = "NONE";
    eco_infeasible_ticks_ = 0;
    eco_feasible_ticks_ = 0;
    return;
  }

  // Quantize to 0.1 F increments (clamped <= target_room_dp_) for exact parity with Python Digital Twin.
  float raw_base_c = std::max(ECO_TARGET_FLOOR_C, std::min(target_room_dp_, max_achievable_dp_ - ECO_TARGET_MARGIN_C));
  float base_f = roundf(((raw_base_c * 1.8f) + 32.0f) * 10.0f) / 10.0f;
  float base_c = std::min(target_room_dp_, (base_f - 32.0f) / 1.8f);
  float anti_dryout_c = base_c;
  if (std::isfinite(room_dp_)) {
    float raw_floor_c = std::min(target_room_dp_, room_dp_ + ECO_ANTI_DRYOUT_MARGIN_C);
    float anti_dryout_f = roundf(((raw_floor_c * 1.8f) + 32.0f) * 10.0f) / 10.0f;
    anti_dryout_c = std::min(target_room_dp_, (anti_dryout_f - 32.0f) / 1.8f);
  }
  float proposed_c = std::max(base_c, anti_dryout_c);

  if (eco_target_active_ && target_room_dp_ <= effective_target_dp_) {
    eco_target_prev_dp_ = effective_target_dp_;
    eco_target_active_ = false;
    effective_target_dp_ = target_room_dp_;
    eco_target_reason_ = "NONE";
    eco_target_last_transition_ = "REVERTED";
    eco_infeasible_ticks_ = 0;
    eco_feasible_ticks_ = 0;
    ESP_LOGI("hapsic", "ECO TARGET REVERTED: User lowered goal to %.1fC", target_room_dp_);
    return;
  }

  if (!eco_target_active_) {
    effective_target_dp_ = target_room_dp_;
    eco_target_reason_ = "NONE";
    eco_feasible_ticks_ = 0;
    if (is_target_infeasible_ && proposed_c < (target_room_dp_ - (0.1f / 1.8f))) {
      eco_infeasible_ticks_++;
      if (eco_infeasible_ticks_ >= ECO_TARGET_ENGAGE_TICKS) {
        eco_target_active_ = true;
        eco_target_prev_dp_ = target_room_dp_;
        effective_target_dp_ = proposed_c;
        eco_target_reason_ = classify_eco_target_reason();
        eco_target_last_transition_ = "REDUCED";
        eco_infeasible_ticks_ = 0;
        eco_feasible_ticks_ = 0;
        ESP_LOGI("hapsic", "ECO TARGET ENGAGED: Goal %.1fC -> Eco %.1fC (reason=%s)", target_room_dp_,
                 effective_target_dp_, eco_target_reason_.c_str());
      }
    } else {
      eco_infeasible_ticks_ = 0;
    }
    return;
  }

  eco_infeasible_ticks_ = 0;
  if (!is_target_infeasible_) {
    eco_feasible_ticks_++;
    if (eco_feasible_ticks_ >= ECO_TARGET_REVERT_TICKS) {
      eco_target_prev_dp_ = effective_target_dp_;
      eco_target_active_ = false;
      effective_target_dp_ = target_room_dp_;
      eco_target_reason_ = "NONE";
      eco_target_last_transition_ = "REVERTED";
      eco_feasible_ticks_ = 0;
      ESP_LOGI("hapsic", "ECO TARGET REVERTED: Restored human goal %.1fC", target_room_dp_);
      return;
    }
  } else {
    eco_feasible_ticks_ = 0;
  }

  eco_target_reason_ = classify_eco_target_reason();
  bool anti_dryout_lift = std::isfinite(room_dp_) && effective_target_dp_ < (anti_dryout_c - (0.01f / 1.8f));
  bool has_new_target = false;
  float new_target_c = effective_target_dp_;
  if (is_target_infeasible_ && std::abs(proposed_c - effective_target_dp_) >= ECO_TARGET_STEP_HYSTERESIS_C) {
    new_target_c = proposed_c;
    has_new_target = true;
  } else if (anti_dryout_lift) {
    new_target_c = is_target_infeasible_ ? proposed_c : anti_dryout_c;
    has_new_target = true;
  }
  if (has_new_target) {
    if (new_target_c >= (target_room_dp_ - (0.05f / 1.8f))) {
      eco_target_prev_dp_ = effective_target_dp_;
      eco_target_active_ = false;
      effective_target_dp_ = target_room_dp_;
      eco_target_reason_ = "NONE";
      eco_target_last_transition_ = "REVERTED";
      eco_infeasible_ticks_ = 0;
      eco_feasible_ticks_ = 0;
      ESP_LOGI("hapsic", "ECO TARGET REVERTED: Anti-dryout floor reached human goal %.1fC", target_room_dp_);
    } else {
      effective_target_dp_ = new_target_c;
    }
  }
}

// =============================================================================
// FINITE STATE MACHINE
// =============================================================================

void HapsicController::evaluate_fsm() {
  float active_target_dp = std::isfinite(effective_target_dp_) ? effective_target_dp_ : target_room_dp_;
  float room_deficit = active_target_dp - room_dp_;
  float human_deficit = target_room_dp_ - room_dp_;

  switch (fsm_state_) {
    case INITIALIZING:
      steam_voltage_ = 0.0f;
      fan_voltage_ = 0.0f;
      if (!std::isnan(duct_temp_) && !std::isnan(duct_rh_) && !std::isnan(room_dp_)) {
        ESP_LOGI("hapsic", "INITIALIZING → STANDBY (All critical sensors available)");
        fsm_state_ = STANDBY;
      } else {
        // Periodic log to show what we are waiting on
        if (tick_counter_ % 6 == 0) {
          ESP_LOGI("hapsic",
                   "INITIALIZING... waiting for sensors (Duct Temp: %.1f, Duct "
                   "RH: %.1f, Room DP: %.1f)",
                   duct_temp_, duct_rh_, room_dp_);
        }
      }
      break;

    case STANDBY:
      steam_voltage_ = 0.0f;
      fan_voltage_ = 0.0f;

      if (room_deficit > 0.555f) {  // 1.0 F
        ESP_LOGI("hapsic", "STANDBY → ACTIVE_CRUISE (deficit=%.1f)", room_deficit);
        fsm_state_ = ACTIVE_CRUISE;
        reset_control_state();
        fan_voltage_ = 5.0f;
        const int old_tick = static_cast<int>(tick_counter_);
        tick_counter_ = ((tick_counter_ / 12) * 12);
        const int new_tick = static_cast<int>(tick_counter_);
        const int elapsed = std::max(0, old_tick - fan_optimizer_last_switch_ticks_);
        fan_optimizer_last_switch_ticks_ = new_tick - elapsed;
        const int rem_ign = fan_ignition_settle_until_ticks_ - old_tick;
        fan_ignition_settle_until_ticks_ = (rem_ign > 0) ? (new_tick + rem_ign) : -1;
      }
      break;

    case ACTIVE_CRUISE:
      fan_voltage_ = 5.0f;

      if (human_deficit <= -(1.0f / 1.8f) && outdoor_dp_ <= room_dp_) {  // >= 1.0 F above human goal & dry outdoor air
        ESP_LOGI("hapsic", "ACTIVE_CRUISE → HYGIENIC_PURGE (surplus=%.2f)", -human_deficit);
        fsm_state_ = HYGIENIC_PURGE;
        purge_ticks_ = 0;
        steam_voltage_ = 0.0f;
        fan_voltage_ = 9.0f;
        integrator_a_ = 0.0f;
        integrator_b_ = 0.0f;
      } else if (room_deficit <= 0.0f) {
        ESP_LOGI("hapsic", "ACTIVE_CRUISE → STANDBY (target met, deficit=%.2f <= 0)", room_deficit);
        fsm_state_ = STANDBY;
        steam_voltage_ = 0.0f;
        fan_voltage_ = 0.0f;
      } else if (steam_voltage_ == 0.0f && room_deficit < (0.5f / 1.8f)) {
        ESP_LOGI("hapsic", "ACTIVE_CRUISE → STANDBY (satisfaction coasting, deficit=%.2f < 0.28)", room_deficit);
        fsm_state_ = STANDBY;
        steam_voltage_ = 0.0f;
        fan_voltage_ = 0.0f;
      } else if (steam_voltage_ > TURBO_STEAM_THRESH && duct_rh_ > TURBO_RH_THRESH &&
                 room_deficit > TURBO_DEFICIT_THRESH && turbo_lockout_ticks_ == 0) {
        ESP_LOGI("hapsic", "ACTIVE_CRUISE → TURBO_PENDING");
        fsm_state_ = TURBO_PENDING;
        turbo_wait_ticks_ = 0;
      }
      break;

    case TURBO_PENDING:
      fan_voltage_ = 5.0f;

      if ((supply_flow_ * 0.5886f) > TURBO_FLOW_CONFIRM) {
        ESP_LOGI("hapsic", "TURBO_PENDING → ACTIVE_TURBO (flow=%.0f CFM)", supply_flow_ * 0.5886f);
        fsm_state_ = ACTIVE_TURBO;
        fan_voltage_ = 9.0f;
      } else if (turbo_wait_ticks_ > TURBO_TIMEOUT_TICKS) {
        ESP_LOGW("hapsic", "TURBO_PENDING timeout — lockout 30min");
        fsm_state_ = ACTIVE_CRUISE;
        turbo_lockout_ticks_ = TURBO_LOCKOUT_DURATION;
        turbo_wait_ticks_ = 0;
      }
      break;

    case ACTIVE_TURBO:
      fan_voltage_ = 9.0f;

      if (room_deficit < 0.555f) {  // 1.0 F
        ESP_LOGI("hapsic", "ACTIVE_TURBO → ACTIVE_CRUISE (deficit=%.1f)", room_deficit);
        fsm_state_ = ACTIVE_CRUISE;
        fan_voltage_ = 5.0f;
      }
      break;

    case HYGIENIC_PURGE:
      steam_voltage_ = 0.0f;
      fan_voltage_ = 9.0f;

      if (purge_ticks_ >= PURGE_MAX_TICKS) {
        ESP_LOGI("hapsic", "HYGIENIC_PURGE → STANDBY (10 min elapsed)");
        fsm_state_ = STANDBY;
        fan_voltage_ = 0.0f;
      } else if (human_deficit > 1.111f) {  // 2.0 F
        ESP_LOGI("hapsic", "HYGIENIC_PURGE → STANDBY (over-drying, deficit=%.1f)", human_deficit);
        fsm_state_ = STANDBY;
        fan_voltage_ = 0.0f;
      } else if (outdoor_dp_ > room_dp_) {
        ESP_LOGW("hapsic", "HYGIENIC_PURGE → STANDBY (Swamp Trap: outdoor DP > room)");
        fsm_state_ = STANDBY;
        fan_voltage_ = 0.0f;
      }
      break;

    case FAULT:
    case MAINTENANCE_LOCKOUT:
      steam_voltage_ = 0.0f;
      fan_voltage_ = 0.0f;
      break;
  }
}

// =============================================================================
// LOOP A — STRATEGIST (every 60s)
// =============================================================================

void HapsicController::execute_loop_a() {
  if (fsm_state_ != ACTIVE_CRUISE && fsm_state_ != ACTIVE_TURBO && fsm_state_ != TURBO_PENDING) {
    return;
  }

  float active_target_dp = std::isfinite(effective_target_dp_) ? effective_target_dp_ : target_room_dp_;
  float error = active_target_dp - room_dp_;
  float dt_factor = (dt_ * 12.0f) / 60.0f;

  float KP_A = 2.0f;
  float KI_A = 0.1f;

  if (kp_a_number_ && !std::isnan(kp_a_number_->state)) {
    KP_A = kp_a_number_->state;
  }
  if (ki_a_number_ && !std::isnan(ki_a_number_->state)) {
    KI_A = ki_a_number_->state;
  }

  // PRD Strict Eq: Output_DP = Active_Target_DP + (2.0 * Error) + (0.1 *
  // Integrator_A)
  float p_term = KP_A * error;
  float proposed_val = active_target_dp + p_term + (KI_A * (integrator_a_ + (error * dt_factor)));

  float min_clamp = std::max(MIN_DUCT_DP, supply_dp_);
  float max_clamp = MAX_DUCT_DP;

  float effective_upper = max_clamp;
  if (ema_duct_initialized_ && std::isfinite(ema_duct_temp_)) {
    auto cap_psych = MagnusTetens::calculate(ema_duct_temp_, 78.0f, P_ATM);
    if (cap_psych.is_valid && std::isfinite(cap_psych.dew_point_c)) {
      effective_upper = std::min(max_clamp, cap_psych.dew_point_c);
    }
  }

  bool saturated_low = proposed_val <= min_clamp;
  bool physically_saturated_high = (proposed_val >= effective_upper) || (steam_voltage_ >= 9.5f);

  // Anti-Windup Strict Directional Freeze (physical saturation only; never freeze
  // solely on is_target_infeasible while the duct and boiler still have headroom)
  if (physically_saturated_high && error > 0) {
    // Freeze
  } else if (saturated_low && error < 0) {
    // Freeze
  } else if (recovery_.record.mode == RecoveryMode::NORMAL) {
    integrator_a_ += error * dt_factor;
  }

  target_duct_dp_ =
      std::max(min_clamp, std::min(max_clamp, active_target_dp + (KP_A * error) + (KI_A * integrator_a_)));

  ESP_LOGD("hapsic",
           "LoopA: err=%.2f proposed=%.2f target_duct_dp=%.2f int=%.2f "
           "infeasible=%d",
           error, proposed_val, target_duct_dp_, integrator_a_, is_target_infeasible_);
}

// =============================================================================
// LOOP B — TACTICIAN (every tick)
// =============================================================================

float HapsicController::startup_pulse_hardware_cap() const {
  float best = 0.0f;
  for (int i = 0; i < BOILER_CURVE_BINS; i++) {
    if (boiler_curve_counts_[i] >= BOILER_CURVE_MIN_SAMPLES && boiler_curve_[i] > best) {
      best = boiler_curve_[i];
    }
  }
  const float nameplate = max_capacity_ / 0.453592f;
  const float eff_cap = (best > 0.0f) ? best : (nameplate * chi_ema_);
  float hw_cap = 0.0f;
  if (std::isfinite(eff_cap) && eff_cap > 0.0f)
    hw_cap = std::max(hw_cap, eff_cap);
  if (std::isfinite(nameplate) && nameplate > 0.0f)
    hw_cap = std::max(hw_cap, nameplate);
  return hw_cap;
}

float HapsicController::baseline_startup_pulse() const {
  const float min_fire = get_min_fire_steam_rate();
  const float hw_cap = startup_pulse_hardware_cap();
  const float raw_base = std::max(2.0f, min_fire * 1.15f);
  if (hw_cap > 0.0f) {
    return std::min(hw_cap, raw_base);
  }
  return raw_base;
}

bool HapsicController::is_settled_steaming_cruise() const {
  if (!boil_achieved_ || stasis_active_ || steam_voltage_ < SOLENOID_MIN || refill_freeze_ticks_ > 0 ||
      refill_rebound_grace_ticks_ > 0 || duct_temp_fallback_active_) {
    return false;
  }
  const float eff_rh = (std::isfinite(duct_rh_) && std::isfinite(raw_duct_rh_))
                           ? std::max(duct_rh_, raw_duct_rh_)
                           : (std::isfinite(raw_duct_rh_) ? raw_duct_rh_ : duct_rh_);
  if (!std::isfinite(eff_rh) || eff_rh >= 74.0f || !std::isfinite(duct_derivative_) ||
      std::abs(duct_derivative_) >= (0.5f / 1.8f)) {
    return false;
  }
  if (!std::isfinite(duct_w_) || !std::isfinite(supply_w_) || !std::isfinite(supply_flow_) || supply_flow_ < 20.0f ||
      duct_w_ <= supply_w_) {
    return false;
  }
  const double live_lb_h =
      (1.041 / 0.45359237) * static_cast<double>(supply_flow_) * static_cast<double>(duct_w_ - supply_w_) / 1000.0;
  return live_lb_h >= 0.75 * static_cast<double>(get_min_fire_steam_rate());
}

bool HapsicController::startup_plume_saturates_at(float flow_m3h) const {
  if (!std::isfinite(flow_m3h) || flow_m3h < 20.0f || !std::isfinite(supply_t_) || !std::isfinite(supply_w_))
    return false;
  const double pulse = std::max(baseline_startup_pulse(), startup_pulse_lb_h_);
  const double temp_c = static_cast<double>(supply_t_) - 0.25;
  const double sat_vp = 0.61121 * std::exp(17.625 * temp_c / (temp_c + 243.04));
  if (sat_vp <= 0.0)
    return false;
  const double w_kg_kg =
      static_cast<double>(supply_w_) / 1000.0 + pulse * 0.45359237 / (1.041 * static_cast<double>(flow_m3h));
  const double vapor_p = static_cast<double>(P_ATM) * w_kg_kg / (0.62198 + w_kg_kg);
  return (100.0 * vapor_p / sat_vp) >= 100.0;
}

bool HapsicController::startup_plume_saturates() const {
  return startup_plume_saturates_at(supply_flow_);
}

bool HapsicController::duct_is_already_steaming() const {
  if (duct_temp_fallback_active_)
    return false;
  if (!std::isfinite(supply_flow_) || supply_flow_ < 20.0f || !std::isfinite(duct_w_) || !std::isfinite(supply_w_) ||
      !std::isfinite(duct_rh_) || duct_rh_ < WARM_RESTART_MIN_DUCT_RH || duct_w_ <= supply_w_) {
    return false;
  }
  const double live_lb_h =
      (1.041 / 0.45359237) * static_cast<double>(supply_flow_) * static_cast<double>(duct_w_ - supply_w_) / 1000.0;
  return live_lb_h >= static_cast<double>(WARM_RESTART_STEAM_LB_H);
}

float HapsicController::stasis_ignition_voltage() {
  if (!std::isfinite(supply_flow_) || supply_flow_ < 20.0f || !std::isfinite(supply_t_) || !std::isfinite(supply_w_))
    return 9.5f;
  double duct_t_c = static_cast<double>(supply_t_) + (1.5 / 1.8);
  if (std::isfinite(ema_duct_temp_))
    duct_t_c = std::max(static_cast<double>(ema_duct_temp_), duct_t_c);
  auto cap_psych = MagnusTetens::calculate(static_cast<float>(duct_t_c), 78.0f, P_ATM);
  if (!cap_psych.is_valid)
    return 9.5f;
  const double w_78 = cap_psych.mixing_ratio_g_kg / 1000.0;
  const double w_in = static_cast<double>(supply_w_) / 1000.0;
  const double duct_cap_78 =
      std::max(0.0, (1.041 / 0.45359237) * static_cast<double>(supply_flow_) * std::max(0.0, w_78 - w_in));
  const float v_cap = voltage_for_steam_rate(static_cast<float>(duct_cap_78));
  if (!std::isfinite(v_cap))
    return 9.5f;
  const float q_v = roundf(v_cap * 2.0f) / 2.0f;
  return std::clamp(q_v, STASIS_MIN_IGNITION_VOLTS, 9.5f);
}

bool HapsicController::release_owned_high(const char *reason) {
  if (!fan_optimizer_owned_high_)
    return false;
  const bool valid_flows = std::isfinite(supply_flow_) && std::isfinite(extract_flow_) && supply_flow_ > 0.0f;
  const bool balanced = valid_flows && std::abs(extract_flow_ - supply_flow_) <= 0.05f * supply_flow_;
  const bool in_ramp_grace = (static_cast<int>(tick_counter_) - fan_optimizer_last_switch_ticks_) < 12;
  if (balanced && (supply_flow_ > 420.0f || (in_ramp_grace && supply_flow_ >= 220.0f))) {
    fan_optimizer_owned_high_ = false;
    fan_handback_retry_ticks_ = 0;
    const std::string restore = (fan_optimizer_pre_high_speed_ == "Low" || fan_optimizer_pre_high_speed_ == "Medium")
                                    ? fan_optimizer_pre_high_speed_
                                    : "Medium";
    fan_optimizer_last_switch_ticks_ = static_cast<int>(tick_counter_);
    fan_optimizer_recommended_ = restore;
    fan_optimizer_reason_ = reason;
    if (fan_speed_callback_) {
      fan_speed_callback_(restore.c_str());
    }
    ESP_LOGI("hapsic", "FAN OPTIMIZER HANDBACK: High -> %s (reason=%s)", restore.c_str(), reason);
    return true;
  }
  if (balanced && !in_ramp_grace && supply_flow_ <= 420.0f) {
    fan_optimizer_owned_high_ = false;
    fan_handback_retry_ticks_ = 0;
    return false;
  }
  fan_handback_retry_ticks_++;
  if (fan_handback_retry_ticks_ >= FAN_HANDBACK_MAX_RETRIES) {
    fan_optimizer_owned_high_ = false;
    fan_handback_retry_ticks_ = 0;
  }
  return false;
}

float HapsicController::get_min_fire_steam_rate() const {
  if (boiler_curve_counts_[0] >= BOILER_CURVE_MIN_SAMPLES && boiler_curve_[0] > 0.0f) {
    return boiler_curve_[0];
  }
  return 0.35f * (max_capacity_ / 0.453592f);
}

std::string HapsicController::evaluate_optimal_fan_speed(const std::string &current_speed) {
  constexpr double k_lb_m3 = 1.041 / 0.45359237;
  const double q_cur = supply_flow_;
  const double w_in = supply_w_ / 1000.0;
  const double w_room = room_w_ / 1000.0;
  const double w_out = outdoor_w_ / 1000.0;
  if (!std::isfinite(q_cur) || q_cur < 20.0 || !std::isfinite(supply_t_) || !std::isfinite(w_in) ||
      !std::isfinite(w_room) || !std::isfinite(w_out)) {
    fan_optimizer_reason_ = "INVALID_INPUTS";
    return current_speed;
  }

  double duct_t_c = static_cast<double>(supply_t_) + (1.5 / 1.8);
  if (std::isfinite(ema_duct_temp_))
    duct_t_c = std::max(static_cast<double>(ema_duct_temp_), duct_t_c);
  auto cap_psych = MagnusTetens::calculate(static_cast<float>(duct_t_c), 78.0f, P_ATM);
  if (!cap_psych.is_valid) {
    fan_optimizer_reason_ = "INVALID_INPUTS";
    return current_speed;
  }
  const double w_78 = cap_psych.mixing_ratio_g_kg / 1000.0;
  const double boiler_max = get_effective_max_capacity();

  const double delta_w = w_room - w_out;
  const bool has_eta = delta_w > 0.0005;
  const double eta_cur = has_eta ? std::clamp((w_in - w_out) / delta_w, 0.0, 0.90) : 0.0;

  auto eval_at = [&](double q_target, double &duct_cap_out) {
    double w_q = w_in;
    if (has_eta) {
      double eta_q = std::clamp(eta_cur - 0.000527 * (q_target - q_cur), 0.0, 0.90);
      w_q = w_out + eta_q * delta_w;
    }
    duct_cap_out = std::max(0.0, k_lb_m3 * q_target * std::max(0.0, w_78 - w_q));
    double cap = std::min(boiler_max, duct_cap_out);
    double loss = k_lb_m3 * q_target * std::max(0.0, w_room - w_q);
    return cap - loss;
  };

  double cap_lo_78 = 0.0, cap_med_78 = 0.0, cap_hi_78 = 0.0;
  const double net_lo = eval_at(fan_low_m3h_, cap_lo_78);
  const double net_med = eval_at(fan_medium_m3h_, cap_med_78);
  const double net_hi = eval_at(fan_high_m3h_, cap_hi_78);
  fan_net_low_lb_h_ = static_cast<float>(net_lo);
  fan_net_medium_lb_h_ = static_cast<float>(net_med);
  fan_net_high_lb_h_ = static_cast<float>(net_hi);
  fan_low_cap_lb_h_ = static_cast<float>(cap_lo_78);
  fan_medium_cap_lb_h_ = static_cast<float>(cap_med_78);

  const double min_fire = get_min_fire_steam_rate();
  const double threshold = (current_speed == "Low") ? (min_fire - fan_optimizer_margin_lb_h_) : min_fire;
  const bool low_choked = cap_lo_78 < threshold;

  const bool min_fire_learned = (boiler_curve_counts_[0] >= BOILER_CURVE_MIN_SAMPLES) && (boiler_curve_[0] > 0.0f);
  if (fan_high_enabled_ && fan_high_m3h_ > fan_medium_m3h_) {
    const double med_threshold = (current_speed == "Medium") ? (min_fire - fan_optimizer_margin_lb_h_) : min_fire;
    const double hi_threshold = (current_speed == "High") ? (min_fire - fan_optimizer_margin_lb_h_) : min_fire;
    const bool med_choked = min_fire_learned && (current_speed == "Medium" || current_speed == "High") &&
                            (cap_med_78 < med_threshold) && (cap_hi_78 >= hi_threshold);
    if (med_choked) {
      fan_optimizer_recommended_ = "High";
      fan_optimizer_reason_ = "MED_MIN_FIRE_CHOKED";
      return "High";
    }
    const double best_lower_net = low_choked ? net_med : std::max(net_lo, net_med);
    if (current_speed == "High") {
      if (net_hi > best_lower_net) {
        fan_optimizer_recommended_ = "High";
        fan_optimizer_reason_ = "MASS_BALANCE";
        return "High";
      }
    } else if (net_hi > best_lower_net + fan_optimizer_margin_lb_h_) {
      fan_optimizer_recommended_ = "High";
      fan_optimizer_reason_ = "MASS_BALANCE";
      return "High";
    }
  }

  if (low_choked) {
    fan_optimizer_recommended_ = "Medium";
    fan_optimizer_reason_ = "LOW_MIN_FIRE_CHOKED";
    return "Medium";
  }

  std::string choice;
  if (current_speed == "Low") {
    choice = (net_med > net_lo + fan_optimizer_margin_lb_h_) ? "Medium" : "Low";
  } else {
    choice = (net_lo >= net_med - fan_optimizer_margin_lb_h_) ? "Low" : "Medium";
  }
  fan_optimizer_recommended_ = choice;
  fan_optimizer_reason_ = "MASS_BALANCE";
  return choice;
}

void HapsicController::run_fan_optimizer() {
  if (!fan_optimizer_enabled_) {
    release_owned_high("DISABLED");
    fan_low_brake_cap_lb_h_ = -1.0f;
    fan_medium_brake_cap_lb_h_ = -1.0f;
    fan_optimizer_reason_ = "DISABLED";
    return;
  }
  if (fsm_state_ == HYGIENIC_PURGE || fsm_state_ == TURBO_PENDING || fsm_state_ == ACTIVE_TURBO) {
    // Preserve owned_high_ across temporary Purge/Turbo boost so returning to cruise/standby still hands back.
    fan_optimizer_reason_ = "NOT_CRUISING";
    return;
  }
  if (fsm_state_ != ACTIVE_CRUISE || recovery_.record.mode != RecoveryMode::NORMAL) {
    if (!release_owned_high("HANDBACK"))
      fan_optimizer_reason_ = "NOT_CRUISING";
    return;
  }
  if (!(bypass_pct_ >= 0.0f && bypass_pct_ <= 5.0f)) {
    if (!release_owned_high("BYPASS_HANDBACK"))
      fan_optimizer_reason_ = "BYPASS_OPEN";
    return;
  }
  if (!std::isfinite(supply_flow_) || !std::isfinite(extract_flow_) ||
      std::abs(extract_flow_ - supply_flow_) > 0.05f * supply_flow_) {
    return;
  }
  // Infer Low / Medium / owned High directly from local CAN supply flow (works without HA).
  // Flows <220 indicate Away -> stand down. Flows >420 indicate High/Boost -> only manage if HAPSIC owns High.
  if (supply_flow_ < 220.0f) {
    fan_optimizer_owned_high_ = false;
    return;
  }
  if (supply_flow_ > 420.0f && !fan_optimizer_owned_high_) {
    fan_optimizer_reason_ = "OVERRIDE_ACTIVE";
    return;
  }
  const float midpoint = 0.5f * (fan_low_m3h_ + fan_medium_m3h_);
  std::string current;
  if (supply_flow_ > 420.0f) {
    current = "High";
  } else {
    // Allow 60s (12 ticks) blower ramp grace after switching to High before clearing ownership.
    if (fan_optimizer_owned_high_ && (static_cast<int>(tick_counter_) - fan_optimizer_last_switch_ticks_) >= 12) {
      fan_optimizer_owned_high_ = false;
    }
    current = (supply_flow_ < midpoint) ? "Low" : "Medium";
  }
  std::string choice = evaluate_optimal_fan_speed(current);
  const bool low_min_fire_choked = (fan_optimizer_reason_ == "LOW_MIN_FIRE_CHOKED");
  const bool med_min_fire_choked = (fan_optimizer_reason_ == "MED_MIN_FIRE_CHOKED");
  const bool high_enabled = fan_high_enabled_ && (fan_high_m3h_ > fan_medium_m3h_);
  const bool low_startup_blocked =
      (steam_voltage_ < SOLENOID_MIN) && (startup_screen_blocked_ || startup_plume_saturates_at(fan_low_m3h_));
  const bool med_startup_blocked =
      high_enabled && (steam_voltage_ < SOLENOID_MIN) &&
      (((current == "Medium") && startup_screen_blocked_) || startup_plume_saturates_at(fan_medium_m3h_)) &&
      !startup_plume_saturates_at(fan_high_m3h_);
  const bool low_braked = (current == "Low") && anti_cycle_braked_;
  const bool med_braked = (current == "Medium") && anti_cycle_braked_ && high_enabled;
  const float effective_rh = (std::isfinite(duct_rh_) && std::isfinite(raw_duct_rh_))
                                 ? std::max(duct_rh_, raw_duct_rh_)
                                 : (std::isfinite(raw_duct_rh_) ? raw_duct_rh_ : duct_rh_);

  auto live_min_fire_load_exceeds = [&](float cap_lb_h) -> bool {
    if (steam_voltage_ > 0.0f && steam_voltage_ <= SOLENOID_MIN && boil_achieved_ && std::isfinite(duct_w_) &&
        std::isfinite(supply_w_) && std::isfinite(supply_flow_) && duct_w_ > supply_w_) {
      const double live_lb_h =
          (1.041 / 0.45359237) * static_cast<double>(supply_flow_) * static_cast<double>(duct_w_ - supply_w_) / 1000.0;
      return live_lb_h > static_cast<double>(cap_lb_h);
    }
    return false;
  };

  // Condition-based brake guard release (no fixed cooldown clocks):
  // clear when duct 78%-RH capacity gains >=0.30 lb/h OR settled steaming cruise (learned min-fire) proves >=0.50 lb/h.
  const float min_fire = get_min_fire_steam_rate();
  const bool min_fire_learned = (boiler_curve_counts_[0] >= BOILER_CURVE_MIN_SAMPLES) && (boiler_curve_[0] > 0.0f);
  const bool settled_cruise = min_fire_learned && is_settled_steaming_cruise();
  if (fan_low_brake_cap_lb_h_ >= 0.0f) {
    if (fan_low_cap_lb_h_ >= fan_low_brake_cap_lb_h_ + 0.30f ||
        (settled_cruise && fan_low_cap_lb_h_ >= min_fire + 0.50f &&
         !live_min_fire_load_exceeds(fan_low_cap_lb_h_ - 0.30f))) {
      fan_low_brake_cap_lb_h_ = -1.0f;
    }
  }
  if (fan_medium_brake_cap_lb_h_ >= 0.0f) {
    if (fan_medium_cap_lb_h_ >= fan_medium_brake_cap_lb_h_ + 0.30f ||
        (settled_cruise && fan_medium_cap_lb_h_ >= min_fire + 0.50f &&
         !live_min_fire_load_exceeds(fan_medium_cap_lb_h_ - 0.30f))) {
      fan_medium_brake_cap_lb_h_ = -1.0f;
    }
  }

  auto low_block_reason = [&]() -> const char * {
    if (low_startup_blocked)
      return "HOLD_MED_FOR_START";
    if (fan_low_brake_cap_lb_h_ >= 0.0f)
      return "LOW_BRAKE_GUARD";
    if (stasis_active_ || static_cast<int>(tick_counter_) < fan_ignition_settle_until_ticks_)
      return "HOLD_MED_FOR_IGNITION";
    if (steam_voltage_ >= SOLENOID_MIN && std::isfinite(effective_rh) && effective_rh >= 78.0f)
      return "HOLD_MED_HIGH_RH";
    if (steam_voltage_ >= SOLENOID_MIN && std::isfinite(duct_derivative_) &&
        duct_derivative_ >= LOW_DOWNSHIFT_MAX_DUCT_DERIV_C)
      return "HOLD_MED_RISING_PLUME";
    if (live_min_fire_load_exceeds(fan_low_cap_lb_h_))
      return "HOLD_MED_LIVE_LOAD";
    return nullptr;
  };

  auto med_block_reason = [&]() -> const char * {
    if (steam_voltage_ >= SOLENOID_MIN && std::isfinite(effective_rh) && effective_rh >= 78.0f)
      return "HOLD_HIGH_RH";
    if (med_startup_blocked)
      return "HOLD_HIGH_FOR_START";
    if (fan_medium_brake_cap_lb_h_ >= 0.0f)
      return "MED_BRAKE_GUARD";
    if (live_min_fire_load_exceeds(fan_medium_cap_lb_h_))
      return "HOLD_HIGH_LIVE_LOAD";
    return nullptr;
  };

  bool urgent = false;
  if (low_braked) {
    choice = "Medium";
    fan_optimizer_recommended_ = "Medium";
    fan_low_brake_cap_lb_h_ = std::max(0.0f, fan_low_cap_lb_h_);
    fan_optimizer_reason_ = "LOW_EARLY_BRAKE";
    urgent = true;
  } else if (med_braked) {
    choice = "High";
    fan_optimizer_recommended_ = "High";
    fan_medium_brake_cap_lb_h_ = std::max(0.0f, fan_medium_cap_lb_h_);
    fan_optimizer_reason_ = "MED_EARLY_BRAKE";
    urgent = true;
  } else if (current == "Low" && low_startup_blocked) {
    choice = "Medium";
    fan_optimizer_recommended_ = "Medium";
    fan_optimizer_reason_ = "LOW_STARTUP_BLOCKED";
    urgent = true;
  } else if (current == "Medium" && med_startup_blocked) {
    choice = "High";
    fan_optimizer_recommended_ = "High";
    fan_optimizer_reason_ = "MED_STARTUP_BLOCKED";
    urgent = true;
  } else if (current == "Low" && low_min_fire_choked && steam_voltage_ >= SOLENOID_MIN && std::isfinite(effective_rh) &&
             effective_rh >= 76.0f) {
    choice = "Medium";
    fan_optimizer_recommended_ = "Medium";
    fan_optimizer_reason_ = "LOW_MIN_FIRE_RESCUE";
    urgent = true;
  } else if (current == "Medium" && med_min_fire_choked && steam_voltage_ >= SOLENOID_MIN &&
             std::isfinite(effective_rh) && effective_rh >= 76.0f) {
    choice = "High";
    fan_optimizer_recommended_ = "High";
    fan_optimizer_reason_ = "MED_MIN_FIRE_RESCUE";
    urgent = true;
  } else if (current == "High" && (choice == "Low" || choice == "Medium")) {
    const char *high_blocked = med_block_reason();
    if (high_blocked != nullptr) {
      choice = "High";
      fan_optimizer_recommended_ = "High";
      fan_optimizer_reason_ = high_blocked;
    } else if (choice == "Low" && low_block_reason() != nullptr) {
      choice = "Medium";
      fan_optimizer_recommended_ = "Medium";
    }
  } else if (current == "Medium" && choice == "Low") {
    const char *blocked = low_block_reason();
    if (blocked != nullptr) {
      choice = "Medium";
      fan_optimizer_recommended_ = "Medium";
      fan_optimizer_reason_ = blocked;
    }
  } else if (current == "Medium" && choice == "High" && med_min_fire_choked && steam_voltage_ < SOLENOID_MIN &&
             startup_plume_saturates_at(fan_high_m3h_)) {
    choice = "Medium";
    fan_optimizer_recommended_ = "Medium";
    fan_optimizer_reason_ = "HIGH_STARTUP_SATURATES";
  }
  if (choice == current)
    return;
  if (!urgent && (static_cast<int>(tick_counter_) - fan_optimizer_last_switch_ticks_) < fan_optimizer_dwell_ticks_) {
    fan_optimizer_reason_ = "DWELL_HOLD";
    return;
  }
  auto speed_rank = [](const std::string &s) { return (s == "Low") ? 0 : ((s == "High") ? 2 : 1); };
  if (speed_rank(choice) < speed_rank(current) && steam_voltage_ > SOLENOID_MIN && std::isfinite(effective_rh) &&
      effective_rh >= 68.0f) {
    steam_voltage_ = SOLENOID_MIN;
    upward_rate_ticks_ = 0;
  }
  if (choice == "High") {
    fan_optimizer_owned_high_ = true;
    fan_optimizer_pre_high_speed_ = "Medium";
    fan_handback_retry_ticks_ = 0;
  } else {
    fan_optimizer_owned_high_ = false;
    fan_handback_retry_ticks_ = 0;
  }
  fan_optimizer_last_switch_ticks_ = static_cast<int>(tick_counter_);
  reset_refill_and_slope_state(false);
  if (fan_speed_callback_) {
    fan_speed_callback_(choice.c_str());
  }
  ESP_LOGI("hapsic", "FAN OPTIMIZER: %s -> %s (net_low=%.2f, net_med=%.2f, net_high=%.2f lb/h, reason=%s)",
           current.c_str(), choice.c_str(), fan_net_low_lb_h_, fan_net_medium_lb_h_, fan_net_high_lb_h_,
           fan_optimizer_reason_.c_str());
}

void HapsicController::update_anti_cycle_state(bool was_firing) {
  const float baseline = baseline_startup_pulse();
  const float hw_cap = startup_pulse_hardware_cap();
  float max_pulse = baseline + 1.0f;
  if (hw_cap > 0.0f) {
    max_pulse = std::min(hw_cap, max_pulse);
  }
  float pulse = std::max(baseline, startup_pulse_lb_h_);
  if (steam_voltage_ >= SOLENOID_MIN) {
    ever_fired_ = true;
    anti_cycle_run_ticks_++;
    if (is_settled_steaming_cruise()) {
      pulse = baseline;
    }
  } else {
    if (was_firing) {
      const float raw_rh = std::isfinite(raw_duct_rh_) ? raw_duct_rh_ : duct_rh_;
      const bool early_wet_stop =
          anti_cycle_braked_ || (anti_cycle_run_ticks_ < 36 && std::isfinite(raw_rh) && raw_rh >= 80.0f);
      if (early_wet_stop) {
        pulse = std::min(max_pulse, pulse + 0.35f);
      }
    } else if (!boil_achieved_ && (recovery_.record.mode == RecoveryMode::NORMAL || recovery_.remaining <= 0)) {
      pulse = baseline;
    }
    anti_cycle_run_ticks_ = 0;
  }
  startup_pulse_lb_h_ = pulse;
}

void HapsicController::execute_loop_b() {
  float KP_B = 0.10f;
  float KI_B = 0.02f;
  if (kp_b_number_ && std::isfinite(kp_b_number_->state)) {
    KP_B = kp_b_number_->state;
  }
  if (ki_b_number_ && std::isfinite(ki_b_number_->state)) {
    KI_B = ki_b_number_->state;
  }

  // 1. Phase 0 (Memory)
  if (steam_voltage_ == 0.0f) {
    zero_volt_ticks_++;
  } else {
    zero_volt_ticks_ = 0;
  }
  if (zero_volt_ticks_ >= 180) {
    boil_achieved_ = false;
    warm_boot_pending_ = false;
  }

  const float prev_voltage = steam_voltage_;
  float pre_integrator_b = integrator_b_;
  const bool pre_stasis = stasis_active_;

  // Warmed-duct 78% RH cap while boiled and steaming in normal cruise
  float effective_target_dp = target_duct_dp_;
  bool cap_78_active = false;
  if (fsm_state_ == ACTIVE_CRUISE && recovery_.record.mode == RecoveryMode::NORMAL && boil_achieved_ &&
      !stasis_active_ && prev_voltage >= SOLENOID_MIN && std::isfinite(ema_duct_temp_)) {
    auto cap_psych = MagnusTetens::calculate(ema_duct_temp_, 78.0f, P_ATM);
    if (cap_psych.is_valid) {
      cap_78_active = cap_psych.dew_point_c < effective_target_dp;
      effective_target_dp = std::min(effective_target_dp, cap_psych.dew_point_c);
    }
  }

  const float raw_rh = std::isfinite(raw_duct_rh_) ? raw_duct_rh_ : duct_rh_;
  const float last_raw = last_raw_duct_rh_;
  const float dt_factor = dt_ / 5.0f;

  // Feed-Forward — compute moisture demand then invert learned boiler curve
  float target_w = MagnusTetens::target_w_from_dp(effective_target_dp, P_ATM);
  float w_req = std::max(0.0f, target_w - supply_w_);
  // Imperial path (parity with Python): CFM * 60 * RHO_IMP = lbs/hr dry air
  float cfm = supply_flow_ * 0.5886f;
  float w_req_grains = w_req * (7000.0f / 1000.0f);  // g/kg → grains/lb
  float lbs_hr_req = (w_req_grains * cfm * 60.0f * RHO_IMP) / 7000.0f;

  // Use learned boiler curve when trained, falls back to linear model
  v_ff_ = voltage_for_steam_rate(lbs_hr_req);

  // Error & Deadband (convert C error to F so KP_B / KI_B match Python Digital Twin volts/degF,
  // with tight +/-0.3F ceiling-trim deadband above 78% cap and ungated negative-trim unwind)
  const float raw_error_c = effective_target_dp - duct_dp_;
  if (integrator_b_ < 0.0f && (cap_78_active || raw_error_c > -DEADBAND) && KI_B > 1e-6f) {
    integrator_b_ = std::max(std::min(0.0f, (SOLENOID_MIN - v_ff_) / KI_B), integrator_b_);
    pre_integrator_b = integrator_b_;
  }
  bool unwinding_neg_trim = false;
  float error_c = 0.0f;
  if (cap_78_active && raw_error_c < -CEILING_TRIM_DEADBAND_C) {
    error_c = raw_error_c;
  } else if (pre_integrator_b < 0.0f && raw_error_c > CEILING_TRIM_DEADBAND_C) {
    error_c = raw_error_c;
    unwinding_neg_trim = true;
  } else if (std::abs(raw_error_c) < DEADBAND) {
    error_c = 0.0f;
  } else {
    error_c = raw_error_c;
  }
  loop_b_active_error_ = error_c;
  loop_b_error_valid_ = true;
  const float error_f = error_c * 1.8f;

  // 2. Continuous Ideal PID
  float p_term = KP_B * error_f;
  float raw_ideal_voltage = v_ff_ + p_term + (KI_B * integrator_b_);
  ideal_voltage_ = std::min(9.5f, raw_ideal_voltage);

#ifdef DESK_MODE
  // Shadow Integrator (Mode C): Override integrator to track production
  uint32_t now_ms = millis();
  if (recovery_.record.mode == RecoveryMode::NORMAL && shadow_mode_active_ && shadow_prod_voltage_ >= 0.0f &&
      (now_ms - shadow_last_update_ms_) < 30000) {
    // Back-compute integrator so ideal_voltage matches production output
    if (KI_B > 1e-6f) {
      integrator_b_ = (shadow_prod_voltage_ - v_ff_ - p_term) / KI_B;
    }
    raw_ideal_voltage = v_ff_ + p_term + (KI_B * integrator_b_);
    ideal_voltage_ = std::min(9.5f, raw_ideal_voltage);
    ESP_LOGD("hapsic", "SHADOW: prod=%.1fV → integ=%.1f ideal=%.1fV", shadow_prod_voltage_, integrator_b_,
             ideal_voltage_);
  }
#endif

  float quantized_target = quantize_half_volt(raw_ideal_voltage);
  recovery_demand_ = raw_ideal_voltage >= 3.5f;
  if (recovery_.record.mode != RecoveryMode::NORMAL) {
    reset_refill_and_slope_state(true);
    anti_cycle_braked_ = false;
    return;
  }

  // Track canister cold-water refill dips (45-75s top-offs) and hourly full drain/refills (up to 360s
  // when live raw steam collapses < 0.60 lb/h and remains depressed) without synthetic fallback distortion.
  bool post_refill_grace_active = refill_rebound_grace_ticks_ > 0;
  bool raw_steam_valid = false;
  float raw_steam_lb_h = 0.0f;
  if (!duct_temp_fallback_active_ && std::isfinite(ema_duct_temp_) && std::isfinite(raw_rh) &&
      std::isfinite(supply_w_) && std::isfinite(supply_flow_) && supply_flow_ > 0.0f) {
    auto raw_psych = MagnusTetens::calculate(ema_duct_temp_, raw_rh, P_ATM);
    if (raw_psych.is_valid && std::isfinite(raw_psych.mixing_ratio_g_kg)) {
      raw_steam_valid = true;
      raw_steam_lb_h = std::max(0.0f, (raw_psych.mixing_ratio_g_kg - supply_w_) * 7.0f *
                                          (supply_flow_ * 0.5886f * 60.0f * RHO_IMP) / 7000.0f);
    }
  }
  const bool raw_steam_collapsed = raw_steam_valid && raw_steam_lb_h < REFILL_COLLAPSED_STEAM_LB_H;
  const float expected_at_prev = expected_steam_at_voltage(prev_voltage);
  const bool raw_steam_still_depressed =
      raw_steam_valid && raw_steam_lb_h < std::max(REFILL_COLLAPSED_STEAM_LB_H, 0.75f * expected_at_prev);

  if (prev_voltage >= SOLENOID_MIN && boil_achieved_ && !stasis_active_ && std::isfinite(raw_rh)) {
    if (refill_freeze_ticks_ > 0) {
      refill_freeze_ticks_--;
      refill_total_ticks_++;
      refill_min_rh_ = std::isfinite(refill_min_rh_) ? std::min(refill_min_rh_, raw_rh) : raw_rh;
      if (raw_steam_collapsed) {
        refill_deep_drain_ = true;
      }
      const bool recovered = std::isfinite(refill_peak_rh_) && raw_rh >= (refill_peak_rh_ - 2.0f) &&
                             (!std::isfinite(last_raw) || raw_rh >= last_raw);
      if (!recovered && refill_freeze_ticks_ == 0 && refill_deep_drain_ && raw_steam_still_depressed &&
          refill_total_ticks_ < REFILL_DRAIN_MAX_TICKS) {
        refill_freeze_ticks_ = std::min(REFILL_FREEZE_TICKS, REFILL_DRAIN_MAX_TICKS - refill_total_ticks_);
      }
      if (recovered || refill_freeze_ticks_ == 0) {
        const bool rising_on_exit = std::isfinite(last_raw) && raw_rh > last_raw;
        const bool rebounded_from_trough = std::isfinite(refill_min_rh_) && raw_rh >= (refill_min_rh_ + 2.0f) &&
                                           (!std::isfinite(last_raw) || raw_rh >= last_raw);
        refill_freeze_ticks_ = 0;
        refill_total_ticks_ = 0;
        refill_deep_drain_ = false;
        refill_peak_rh_ = raw_rh;
        refill_min_rh_ = NAN;
        if (recovered || rising_on_exit || rebounded_from_trough) {
          refill_rebound_grace_ticks_ = REFILL_REBOUND_GRACE_TICKS;
          post_refill_grace_active = true;
        }
      }
    } else {
      refill_min_rh_ = NAN;
      if (refill_rebound_grace_ticks_ > 0) {
        refill_rebound_grace_ticks_--;
      }
      if (std::isfinite(refill_peak_rh_)) {
        refill_peak_rh_ = std::max(raw_rh, refill_peak_rh_ - 0.15f * std::max(0.0f, dt_factor));
      } else {
        refill_peak_rh_ = raw_rh;
      }
      const bool sudden_plunge = std::isfinite(last_raw) && (last_raw - raw_rh) >= REFILL_DIP_STEP_RH;
      const bool peak_drop = (refill_peak_rh_ - raw_rh) >= REFILL_DIP_DROP_RH;
      if (sudden_plunge || peak_drop) {
        refill_freeze_ticks_ = REFILL_FREEZE_TICKS;
        refill_total_ticks_ = 0;
        refill_deep_drain_ = raw_steam_collapsed;
        refill_min_rh_ = raw_rh;
        refill_rebound_grace_ticks_ = 0;
        post_refill_grace_active = false;
      }
    }
  } else {
    refill_peak_rh_ = NAN;
    refill_min_rh_ = NAN;
    refill_freeze_ticks_ = 0;
    refill_total_ticks_ = 0;
    refill_deep_drain_ = false;
    refill_rebound_grace_ticks_ = 0;
    post_refill_grace_active = false;
  }
  const bool refill_freeze_active = refill_freeze_ticks_ > 0;
  if (refill_freeze_active) {
    curve_refill_recover_sec_ = BOILER_CURVE_REFILL_SETTLE_SEC;
  }

  float next_voltage = prev_voltage;
  bool shattered_this_tick = false;
  bool warm_restarted_this_tick = false;
  const bool pre_boil = boil_achieved_;
  const bool pre_warm_boot_pending = warm_boot_pending_;
  bool anti_short_cycle_active = false;
  active_limit_ = "NONE";

  // 3. Universal 5-minute ASCT lockout after any prior firing + Phase 1/2/3 sequencer
  if (prev_voltage == 0.0f && quantized_target >= 3.5f) {
    if ((warm_boot_pending_ && boil_achieved_) || (!boil_achieved_ && !ever_fired_ && duct_is_already_steaming())) {
      warm_boot_pending_ = false;
      next_voltage = SOLENOID_MIN;
      stasis_active_ = false;
      stasis_timer_sec_ = 0;
      boil_achieved_ = true;
      shattered_this_tick = true;
      warm_restarted_this_tick = true;
      integrator_b_ = (KI_B > 1e-6f) ? std::max(0.0f, (SOLENOID_MIN - v_ff_ - p_term) / KI_B) : 0.0f;
      upward_rate_ticks_ = 0;
      downward_rate_ticks_ = 0;
      curve_last_bin_ = 0;
      curve_bin_dwell_sec_ = 0.0f;
      curve_settle_required_sec_ = BOILER_CURVE_STEP_DOWN_SETTLE_SEC;
      fan_ignition_settle_until_ticks_ = static_cast<int>(tick_counter_) + IGNITION_FAN_SETTLE_TICKS;
      active_limit_ = "WARM_RESTART";
    } else if (ever_fired_ && zero_volt_ticks_ < 60) {
      anti_short_cycle_active = true;
      next_voltage = 0.0f;
      active_limit_ = "ASCT_LOCKOUT";
    } else if (!boil_achieved_) {
      stasis_voltage_ = stasis_ignition_voltage();
      next_voltage = stasis_voltage_;
      stasis_active_ = true;
      stasis_timer_sec_ = STASIS_DURATION_SEC;
      upward_rate_ticks_ = 0;
      downward_rate_ticks_ = 0;
    } else if (zero_volt_ticks_ >= 60) {
      warm_boot_pending_ = false;
      next_voltage = 3.5f;  // Min-Fire Bypass
      upward_rate_ticks_ = 0;
      downward_rate_ticks_ = 0;
    } else {
      anti_short_cycle_active = true;
      next_voltage = 0.0f;
      active_limit_ = "ASCT_LOCKOUT";
    }
  }
  // 4. Phase 2 (Dynamic Shatter)
  else if (stasis_active_) {
    next_voltage = stasis_voltage_;
    integrator_b_ = 0.0f;
    stasis_timer_sec_ -= std::max(1, static_cast<int>(std::lround(dt_)));

    if (duct_derivative_ >= LOW_DOWNSHIFT_MAX_DUCT_DERIV_C || stasis_timer_sec_ <= 0) {
      // Shatter
      integrator_b_ = (KI_B > 1e-6f) ? std::max(0.0f, (stasis_voltage_ - v_ff_ - p_term) / KI_B) : 0.0f;
      stasis_active_ = false;
      boil_achieved_ = true;
      shattered_this_tick = true;
      next_voltage = stasis_voltage_;
      fan_ignition_settle_until_ticks_ = static_cast<int>(tick_counter_) + IGNITION_FAN_SETTLE_TICKS;
      active_limit_ = "STASIS_SHATTER";
    } else {
      active_limit_ = "STASIS_LOCK";
    }
  }
  // 5. Phase 3 (Glide-Path Asymmetric Slew)
  else if (quantized_target != prev_voltage) {
    if (refill_freeze_active) {
      upward_rate_ticks_ = 0;
      downward_rate_ticks_ = 0;
      active_limit_ = "REFILL_FREEZE";
    } else if (quantized_target > prev_voltage) {
      downward_rate_ticks_ = 0;
      const float eff_rh = std::isfinite(raw_rh) ? std::max(duct_rh_, raw_rh) : duct_rh_;
      if (cap_78_active && boil_achieved_ && std::isfinite(eff_rh) && eff_rh >= CEILING_HOLD_UP_RH) {
        upward_rate_ticks_ = 0;
        active_limit_ = "CEILING_HOLD";
      } else {
        const int up_ticks_req = (boil_achieved_ && std::isfinite(eff_rh) && eff_rh >= NEAR_CEILING_RH)
                                     ? NEAR_CEILING_UP_SLEW_TICKS
                                     : UP_SLEW_TICKS;
        upward_rate_ticks_++;
        if (upward_rate_ticks_ >= up_ticks_req) {
          next_voltage = prev_voltage + 0.5f;
          upward_rate_ticks_ = 0;
        }
        active_limit_ = "UP_SLEW";
      }
    } else {
      upward_rate_ticks_ = 0;
      const float eff_rh = std::isfinite(raw_rh) ? std::max(duct_rh_, raw_rh) : duct_rh_;
      const float active_room_target = std::isfinite(effective_target_dp_) ? effective_target_dp_ : target_room_dp_;
      const bool room_needs_moisture = std::isfinite(room_dp_) && std::isfinite(active_room_target) &&
                                       room_dp_ < (active_room_target - (0.1f / 1.8f));
      const bool duct_safe_for_min_fire = std::isfinite(eff_rh) && eff_rh < 76.0f;
      const bool min_fire_hold_allowed =
          prev_voltage >= SOLENOID_MIN && boil_achieved_ && !stasis_active_ &&
          recovery_.record.mode == RecoveryMode::NORMAL &&
          (fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO || fsm_state_ == TURBO_PENDING) &&
          room_needs_moisture && duct_safe_for_min_fire;
      if (min_fire_hold_allowed && prev_voltage <= SOLENOID_MIN) {
        downward_rate_ticks_ = 0;
        next_voltage = SOLENOID_MIN;
        active_limit_ = "MIN_FIRE_HOLD";
      } else {
        downward_rate_ticks_++;
        if (downward_rate_ticks_ >= DOWN_SLEW_TICKS) {
          next_voltage = prev_voltage - 0.5f;
          if (min_fire_hold_allowed && next_voltage < SOLENOID_MIN) {
            next_voltage = SOLENOID_MIN;
            active_limit_ = "MIN_FIRE_HOLD";
          } else {
            active_limit_ = "DOWN_SLEW";
          }
          downward_rate_ticks_ = 0;
        } else {
          active_limit_ = "DOWN_SLEW";
        }
      }
    }
  } else {
    upward_rate_ticks_ = 0;
    downward_rate_ticks_ = 0;
  }

  // Safety Ceiling & Minimum-Fire Clamps (parity with Python, including stasis curtailment)
  ceiling_volts_ = std::clamp(9.5f - ((duct_rh_ - 82.0f) * 1.6f), 0.0f, 9.5f);
  if (next_voltage > ceiling_volts_) {
    next_voltage = ceiling_volts_;
    active_limit_ = "SAFETY_CEILING";
    if (stasis_active_) {
      stasis_active_ = false;
      stasis_timer_sec_ = 0;
      if (next_voltage >= SOLENOID_MIN)
        boil_achieved_ = true;
    }
  }
  if (next_voltage > 0.0f && next_voltage < SOLENOID_MIN) {
    next_voltage = 0.0f;
    stasis_active_ = false;
    stasis_timer_sec_ = 0;
    active_limit_ = "MIN_FIRE_DEADZONE";
  }
  next_voltage = std::clamp(next_voltage, 0.0f, 9.5f);

  // 15-second predictive RH taper and 80% early brake at minimum fire.
  // Normalize report-on-change (~1% deadband) steps over true unchanged dwell in boiled cruise,
  // and grant a 90s post-refill rebound grace (<77.5% unconditioned, <80% for <=1.5% quantized steps)
  // so freshly refilled electrode re-boil steps trim smoothly without slamming to 3.5 V.
  const bool was_boiled_cruise = (prev_voltage >= SOLENOID_MIN && pre_boil && !pre_stasis);
  float unchanged_sec = (was_boiled_cruise && std::isfinite(raw_rh_unchanged_sec_) && raw_rh_unchanged_sec_ >= 0.0f)
                            ? raw_rh_unchanged_sec_
                            : 0.0f;
  float delta_rh = 0.0f;
  float slope_dt = dt_;
  float next_unchanged_sec = 0.0f;
  if (std::isfinite(raw_rh) && std::isfinite(last_raw) && dt_ > 0.0f && dt_ <= 120.0f) {
    delta_rh = raw_rh - last_raw;
    if (std::fabs(delta_rh) <= 1e-4f) {
      slope_dt = dt_;
      next_unchanged_sec = was_boiled_cruise ? std::min(300.0f, unchanged_sec + dt_) : 0.0f;
    } else {
      const float accum_dt = unchanged_sec + dt_;
      next_unchanged_sec = 0.0f;
      if (was_boiled_cruise && boil_achieved_ && !stasis_active_ && delta_rh > 0.0f &&
          delta_rh <= QUANTIZED_RH_STEP_MAX) {
        slope_dt = accum_dt;
      } else {
        slope_dt = dt_;
      }
    }
  }
  if (duct_rh_cached_) {
    next_unchanged_sec = 0.0f;
  }
  const bool in_refill_recovery = refill_freeze_active || post_refill_grace_active;
  const bool skip_slope_projection =
      boil_achieved_ && !stasis_active_ && std::isfinite(raw_rh) &&
      (raw_rh < 76.0f || (in_refill_recovery && raw_rh < REFILL_REBOUND_MIN_RH) ||
       (in_refill_recovery && raw_rh < REFILL_REBOUND_SLOPE_RH && delta_rh <= QUANTIZED_RH_STEP_MAX));
  float projected_rh = raw_rh;
  if (!skip_slope_projection && std::isfinite(last_raw) && dt_ > 0.0f && dt_ <= 10.0f && slope_dt > 0.0f) {
    projected_rh = std::min(100.0f, raw_rh + 15.0f * std::max(0.0f, delta_rh) / slope_dt);
  }
  last_raw_duct_rh_ = raw_rh;
  raw_rh_unchanged_sec_ = next_unchanged_sec;

  bool taper_clamped = false;
  anti_cycle_braked_ = false;
  if (prev_voltage >= SOLENOID_MIN && next_voltage > 0.0f) {
    const float risk = std::max(duct_rh_, projected_rh);
    float taper_limit = std::max(SOLENOID_MIN, 9.5f - std::max(0.0f, risk - 76.0f));
    if (risk >= 78.0f)
      taper_limit = std::min(taper_limit, prev_voltage);
    if (raw_rh >= 80.0f && risk >= 88.0f && prev_voltage <= SOLENOID_MIN) {
      taper_limit = 0.0f;
      anti_cycle_braked_ = true;
    }
    if (next_voltage > taper_limit) {
      next_voltage = taper_limit;
      upward_rate_ticks_ = 0;
      taper_clamped = true;
      active_limit_ = anti_cycle_braked_ ? "EARLY_BRAKE" : "RH_TAPER";
      if (stasis_active_ || pre_stasis) {
        stasis_active_ = false;
        stasis_timer_sec_ = 0;
        if (taper_limit >= SOLENOID_MIN)
          boil_achieved_ = true;
      }
    }
  }

  // Adaptive startup plume screen on restarts after any prior firing (skip when boiler is already boiling)
  bool startup_screen_blocked = false;
  if (ever_fired_ && !warm_restarted_this_tick && prev_voltage < SOLENOID_MIN && next_voltage >= SOLENOID_MIN) {
    if (startup_plume_saturates()) {
      next_voltage = 0.0f;
      stasis_active_ = false;
      stasis_timer_sec_ = 0;
      startup_screen_blocked = true;
      active_limit_ = "STARTUP_SCREEN";
    }
  }
  startup_screen_blocked_ = startup_screen_blocked;

  if (warm_restarted_this_tick && next_voltage < SOLENOID_MIN) {
    boil_achieved_ = pre_boil;
    warm_boot_pending_ = pre_warm_boot_pending;
    shattered_this_tick = false;
    integrator_b_ = pre_integrator_b;
    curve_last_bin_ = -2;
    curve_bin_dwell_sec_ = 0.0f;
    curve_settle_required_sec_ = 0.0f;
    fan_ignition_settle_until_ticks_ = -1;
  }

  // Universal Directional Freezing Rule, Rail Anti-Windup & Taper Integrator Rebasing
  if (anti_short_cycle_active || startup_screen_blocked || refill_freeze_active) {
    integrator_b_ = pre_integrator_b;
  } else if (!stasis_active_ && !shattered_this_tick) {
    const bool at_upper_rail = next_voltage >= 9.5f && raw_ideal_voltage >= 9.5f;
    const bool at_lower_rail = next_voltage <= 0.0f && pre_integrator_b <= 0.0f;
    if ((next_voltage < quantized_target || at_upper_rail) && error_f > 0.0f) {
      if (next_voltage == 0.0f) {
        integrator_b_ += error_f * dt_factor;  // Escape min-fire
      }
    } else if ((next_voltage > quantized_target || at_lower_rail) && error_f < 0.0f) {
      // Freeze against 0V rail, HW Min, or Down-Slew
    } else {
      integrator_b_ += error_f * dt_factor;
      if (next_voltage <= 0.0f && error_f < 0.0f) {
        integrator_b_ = std::max(0.0f, integrator_b_);
      }
      if (unwinding_neg_trim && raw_error_c < DEADBAND) {
        integrator_b_ = std::min(0.0f, integrator_b_);
      }
    }
    if (integrator_b_ < 0.0f && (cap_78_active || raw_error_c > -DEADBAND) && KI_B > 1e-6f) {
      const float min_i_floor = std::min(0.0f, (SOLENOID_MIN - v_ff_) / KI_B);
      integrator_b_ = std::max(min_i_floor, integrator_b_);
    }
  }

  if (taper_clamped) {
    integrator_b_ = std::min(integrator_b_, pre_integrator_b);
    if (next_voltage >= SOLENOID_MIN && KI_B > 1e-6f) {
      const float max_i = std::max(0.0f, (next_voltage - v_ff_ - p_term) / KI_B);
      integrator_b_ = std::min(integrator_b_, max_i);
    }
  } else if (cap_78_active && !refill_freeze_active && std::isfinite(raw_rh) &&
             std::max(duct_rh_, raw_rh) >= NEAR_CEILING_RH && KI_B > 1e-6f) {
    const float cruise_v_cap = std::min(9.5f, std::max(prev_voltage, v_ff_) + 0.5f);
    const float max_i_cruise = std::max(0.0f, (cruise_v_cap - v_ff_ - p_term) / KI_B);
    integrator_b_ = std::min(integrator_b_, max_i_cruise);
  }

  if (next_voltage < prev_voltage && std::isfinite(raw_rh) && std::isfinite(refill_peak_rh_)) {
    refill_peak_rh_ = std::min(refill_peak_rh_, raw_rh);
  }

  steam_voltage_ = next_voltage;

  ESP_LOGD("hapsic", "LoopB: ff=%.2f idl=%.2f next=%.2f nxt_fin=%.2f stasis=%d", v_ff_, ideal_voltage_,
           quantized_target, next_voltage, stasis_active_);
}

// =============================================================================
// OUTPUT WRITING
// =============================================================================

void HapsicController::setup_recovery() {
  if (duct_rh_sensor_)
    duct_rh_sensor_->add_on_state_callback(
        [this](float value) { rh_report_ = std::isfinite(value) ? esp_timer_get_time() / 1e6 : NAN; });
  if (supply_flow_sensor_)
    supply_flow_sensor_->add_on_state_callback(
        [this](float value) { flow_report_ = std::isfinite(value) ? esp_timer_get_time() / 1e6 : NAN; });
  recovery_pref_ = global_preferences->make_preference<RecoveryCheckpoint>(fnv1_hash("hapsic_recovery_v1"));
  if (recovery_pref_.load(&saved_recovery_)) {
    auto mode = saved_recovery_.mode;
    recovery_error_ = mode > RecoveryMode::RETRY_BACKOFF || !std::isfinite(saved_recovery_.reference) ||
                      saved_recovery_.reference < 0 ||
                      (mode >= RecoveryMode::MINIMUM_FIRE && !saved_recovery_.reference);
    if (recovery_error_) {
      recovery_.cap = 0;
      return;
    }
    recovery_.record = saved_recovery_;
    if (mode == RecoveryMode::MINIMUM_FIRE || mode == RecoveryMode::LIMITED_FIRE)
      recovery_.record.mode = RecoveryMode::AIRFLOW_HOLD;
    if (mode != RecoveryMode::NORMAL) {
      recovery_.cap = 0;
      recovery_.deadline = esp_timer_get_time() / 1e6 + (mode == RecoveryMode::RETRY_BACKOFF ? 1800 : 300);
      recovery_.reason = "RESTART_HOLD";
    }
  }
}

void HapsicController::apply_recovery(bool enabled) {
  auto previous = recovery_.record.mode;
  float previous_flow = recovery_.record.reference;
  auto rh = sensor_value(duct_rh_sensor_);
  auto flow = sensor_value(supply_flow_sensor_);
  double report = std::isfinite(rh_report_) && std::isfinite(flow_report_) ? std::min(rh_report_, flow_report_) : NAN;
  bool recovery_demand = recovery_demand_;
  if (ever_fired_ && !recovery_firing_ && recovery_demand &&
      (recovery_.record.mode == RecoveryMode::DRYING || recovery_.record.mode == RecoveryMode::AIRFLOW_HOLD ||
       recovery_.record.mode == RecoveryMode::RETRY_BACKOFF) &&
      recovery_.remaining <= 0 && startup_plume_saturates()) {
    recovery_demand = false;
    startup_screen_blocked_ = true;
  } else if (recovery_.record.mode != RecoveryMode::NORMAL) {
    startup_screen_blocked_ = false;
  }
  recovery_.step(esp_timer_get_time() / 1e6, rh, flow, report, enabled, recovery_demand, 9.5f - (duct_rh_ - 82) * 1.6f,
                 recovery_firing_);
  if (previous != RecoveryMode::NORMAL || recovery_.record.mode != RecoveryMode::NORMAL) {
    stasis_active_ = false;
    stasis_timer_sec_ = upward_rate_ticks_ = downward_rate_ticks_ = 0;
    steam_voltage_ = enabled && recovery_demand ? recovery_.cap : 0;
  }
  const auto &record = recovery_.record;
  if (!recovery_error_ && (saved_recovery_.mode != record.mode || saved_recovery_.reference != record.reference)) {
    if (recovery_.cap == 0)
      write_output();
    if (recovery_pref_.save(&record) && global_preferences->sync())
      saved_recovery_ = record;
    else {
      if (record.mode == RecoveryMode::NORMAL) {
        recovery_ = DuctRecovery{};
        recovery_.record = {RecoveryMode::AIRFLOW_HOLD, previous_flow};
        recovery_.deadline = esp_timer_get_time() / 1e6 + 300;
        recovery_.remaining = 300;
      }
      recovery_.cap = steam_voltage_ = 0;
      recovery_.reason = "CHECKPOINT_FAILED";
    }
  }
  if (recovery_error_) {
    recovery_.cap = steam_voltage_ = 0;
    recovery_.reason = "CHECKPOINT_UNREADABLE";
  }
}

void HapsicController::write_output() {
  steam_voltage_ = std::min(steam_voltage_, recovery_.cap);
  if (steam_dac_) {
    steam_dac_->set_level(steam_voltage_ / 10.0f);
  }

  if (fan_dac_) {
    fan_dac_->set_level(fan_voltage_ / 10.0f);
  }
}

// =============================================================================
// DIAGNOSTICS — CHI, Boiling, NVS Persistence
// =============================================================================

void HapsicController::restore_learning() {
  chi_ema_ = 1;
  cached_target_dp_ = DEFAULT_TARGET_DP;
  pref_ = global_preferences->make_preference<HapsicLearningV2>(fnv1_hash("hapsic_learning_v2"));
  bool loaded_v2 = false;
  HapsicLearningV2 data;
  if (pref_.load(&data) && data.version == 2 && std::isfinite(data.chi_ema) && data.chi_ema >= 0 && data.chi_ema <= 2 &&
      std::isfinite(data.target_dp_c) && data.target_dp_c > -40 && data.target_dp_c <= 40) {
    bool valid = true;
    for (unsigned i = 0; i < 4; ++i)
      valid = valid && std::isfinite(data.curve[i]) &&
              ((data.counts[i] == 0 && data.curve[i] == 0) || (data.counts[i] > 0 && data.curve[i] > 0));
    if (valid) {
      chi_ema_ = data.chi_ema;
      cached_target_dp_ = data.target_dp_c;
      for (unsigned i = 0; i < 4; ++i) {
        boiler_curve_[i] = data.curve[i];
        boiler_curve_counts_[i] = data.counts[i];
      }
      loaded_v2 = true;
    }
  }
  if (!loaded_v2) {
    auto legacy = global_preferences->make_preference<HapsicPersist>(fnv1_hash("hapsic_state"));
    HapsicPersist old;
    if (legacy.load(&old) && old.magic == 0xABCD1235 && std::isfinite(old.cached_target_rh) &&
        old.cached_target_rh > -40 && old.cached_target_rh <= 40)
      cached_target_dp_ = old.cached_target_rh;
  }

  // Dedicated adaptive envelope leakage persistence (v2: weather-normalized baseline;
  // deliberately separate from legacy hapsic_leakage_v1 unnormalized effective leakage).
  leakage_pref_ = global_preferences->make_preference<HapsicLeakageV2>(fnv1_hash("hapsic_leakage_v2"));
  leakage_pref_ready_ = true;
  if (!adaptive_leakage_pinned_) {
    HapsicLeakageV2 leak;
    if (leakage_pref_.load(&leak) && leak.version == 2 && std::isfinite(leak.leakage_m3_h) &&
        std::isfinite(leak.ema_num) && std::isfinite(leak.ema_grad) && leak.leakage_m3_h >= ADAPTIVE_LEAKAGE_MIN_M3H &&
        leak.leakage_m3_h <= ADAPTIVE_LEAKAGE_MAX_M3H && leak.ema_grad > 1e-6f) {
      natural_infiltration_cfm_ = leak.leakage_m3_h * 0.5886f;
      effective_leakage_m3_h_ = effective_leakage_m3_h();
      ema_leak_num_ = leak.ema_num;
      ema_leak_grad_ = leak.ema_grad;
      adaptive_leakage_windows_ = leak.windows;
    }
  }
}
void HapsicController::checkpoint_learning() {
  HapsicLearningV2 data;
  data.chi_ema = chi_ema_;
  data.target_dp_c = cached_target_dp_;
  for (unsigned i = 0; i < 4; ++i) {
    data.curve[i] = boiler_curve_[i];
    data.counts[i] = boiler_curve_counts_[i];
  }
  if (!pref_.save(&data))
    ESP_LOGW("hapsic", "Learning checkpoint queue failed");
}

void HapsicController::reset_adaptive_leakage_window() {
  leak_window_sec_ = 0.0;
  leak_w_start_ = NAN;
  leak_int_steam_kg_ = 0.0;
  leak_int_vent_kg_ = 0.0;
  leak_int_grad_ = 0.0;
  leak_int_grad_wf_ = 0.0;
}

float HapsicController::adaptive_leakage_steam_lb_h() const {
  if (steam_voltage_ <= 0.0f) {
    return 0.0f;
  }
  if (boil_achieved_ && !stasis_active_ && last_measured_steam_ > 0.0f) {
    return last_measured_steam_;
  }
  if (!std::isfinite(duct_w_) || !std::isfinite(supply_w_) || !std::isfinite(supply_flow_) || supply_flow_ <= 0.0f) {
    return NAN;
  }
  const float dry_air_mass_lbs_hr = (supply_flow_ * 0.5886f) * 60.0f * RHO_IMP;
  return std::max(0.0f, (duct_w_ - supply_w_) * 7.0f * dry_air_mass_lbs_hr / 7000.0f);
}

void HapsicController::update_adaptive_leakage() {
  if (adaptive_leakage_pinned_) {
    return;
  }
  if (fsm_state_ != FAULT && fsm_state_ != MAINTENANCE_LOCKOUT && std::isfinite(dt_) && dt_ <= 0.0f) {
    return;
  }
  const float steam_lb_h = adaptive_leakage_steam_lb_h();
  if (fsm_state_ == FAULT || fsm_state_ == MAINTENANCE_LOCKOUT || !std::isfinite(dt_) || dt_ <= 0.0f || dt_ > 120.0f ||
      supply_flow_ < 20.0f || bypass_pct_ > 5.0f || !std::isfinite(room_w_) || !std::isfinite(supply_w_) ||
      !std::isfinite(outdoor_w_) || !std::isfinite(steam_lb_h)) {
    reset_adaptive_leakage_window();
    return;
  }
  const double w_room = static_cast<double>(room_w_) / 1000.0;
  const double w_supply = static_cast<double>(supply_w_) / 1000.0;
  const double w_outdoor = static_cast<double>(outdoor_w_) / 1000.0;
  if (!std::isfinite(leak_w_start_)) {
    leak_w_start_ = w_room;
  }
  const double elapsed_h = static_cast<double>(dt_) / 3600.0;
  leak_int_steam_kg_ += (static_cast<double>(steam_lb_h) * 0.45359237) * elapsed_h;
  leak_int_vent_kg_ += (static_cast<double>(RHO) * static_cast<double>(supply_flow_) * (w_room - w_supply)) * elapsed_h;
  const double grad_step = static_cast<double>(RHO) * (w_room - w_outdoor);
  leak_int_grad_ += grad_step * elapsed_h;
  const double cur_wf = (std::isfinite(leakage_wind_factor_) && leakage_wind_factor_ > 0.0f)
                            ? static_cast<double>(leakage_wind_factor_)
                            : 1.0;
  leak_int_grad_wf_ += (grad_step * cur_wf) * elapsed_h;
  leak_window_sec_ += static_cast<double>(dt_);

  if (leak_window_sec_ < (static_cast<double>(ADAPTIVE_LEAKAGE_WINDOW_H) * 3600.0) - 0.01) {
    return;
  }
  const double window_h = leak_window_sec_ / 3600.0;
  const double dw = w_room - leak_w_start_;
  const double d_store_kg = static_cast<double>(ADAPTIVE_LEAKAGE_VOLUME_M3) * static_cast<double>(RHO) *
                            static_cast<double>(ADAPTIVE_LEAKAGE_U_EFF) * dw;
  const double leak_kg = leak_int_steam_kg_ - leak_int_vent_kg_ - d_store_kg;
  const double mean_steam = leak_int_steam_kg_ / window_h;
  const double mean_grad = leak_int_grad_ / window_h;
  const double mean_grad_wf =
      (std::isfinite(leak_int_grad_wf_) && window_h > 0.0) ? (leak_int_grad_wf_ / window_h) : NAN;

  if (std::isfinite(leak_kg) && std::isfinite(mean_steam) && std::isfinite(mean_grad) && std::isfinite(mean_grad_wf) &&
      mean_steam >= static_cast<double>(ADAPTIVE_LEAKAGE_MIN_STEAM_KG_H) &&
      mean_grad >= static_cast<double>(ADAPTIVE_LEAKAGE_MIN_GRAD) &&
      mean_grad_wf >= static_cast<double>(ADAPTIVE_LEAKAGE_MIN_GRAD * WIND_FACTOR_MIN)) {
    const double denom_gwf = leak_int_grad_wf_;
    const double q_win = std::max(static_cast<double>(ADAPTIVE_LEAKAGE_WIN_CLIP_LO),
                                  std::min(static_cast<double>(ADAPTIVE_LEAKAGE_WIN_CLIP_HI), leak_kg / denom_gwf));
    const double alpha_steady = std::min(1.0, window_h / static_cast<double>(ADAPTIVE_LEAKAGE_TAU_H));
    const double alpha = std::max(alpha_steady, 1.0 / static_cast<double>(adaptive_leakage_windows_ + 4));
    ema_leak_num_ = (1.0 - alpha) * ema_leak_num_ + alpha * (q_win * mean_grad);
    ema_leak_grad_ = (1.0 - alpha) * ema_leak_grad_ + alpha * mean_grad;
    if (ema_leak_grad_ > 1e-6) {
      const double est_m3h =
          std::max(static_cast<double>(ADAPTIVE_LEAKAGE_MIN_M3H),
                   std::min(static_cast<double>(ADAPTIVE_LEAKAGE_MAX_M3H), ema_leak_num_ / ema_leak_grad_));
      natural_infiltration_cfm_ = static_cast<float>(est_m3h * 0.5886);
      adaptive_leakage_windows_++;
      if (leakage_pref_ready_) {
        HapsicLeakageV2 saved;
        saved.leakage_m3_h = static_cast<float>(est_m3h);
        saved.ema_num = static_cast<float>(ema_leak_num_);
        saved.ema_grad = static_cast<float>(ema_leak_grad_);
        saved.windows = adaptive_leakage_windows_;
        if (!leakage_pref_.save(&saved))
          ESP_LOGW("hapsic", "Adaptive leakage NVS checkpoint failed");
      }
    }
  }
  reset_adaptive_leakage_window();
  leak_w_start_ = w_room;
}

void HapsicController::run_diagnostics() {
  steam_mass_kg_hr_ = (steam_voltage_ / 10.0f) * max_capacity_;

  float cfm_nat = effective_infiltration_cfm();

  float vent_mass_factor = ((supply_flow_ * 0.5886f) * 60.0f * RHO_IMP) / 7000.0f;
  float infil_mass_factor = (cfm_nat * 60.0f * RHO_IMP) / 7000.0f;

  vent_loss_ = vent_mass_factor * std::max(0.0f, room_w_ - supply_w_) * 7.0f;
  loss_infil_ = infil_mass_factor * std::max(0.0f, room_w_ - outdoor_w_) * 7.0f;

  const float diag_dt_s = (std::isfinite(dt_) && dt_ > 0.0f && dt_ <= 120.0f) ? dt_ : 5.0f;
  if (refill_freeze_ticks_ > 0) {
    curve_refill_recover_sec_ = BOILER_CURVE_REFILL_SETTLE_SEC;
  } else if (curve_refill_recover_sec_ > 0.0f) {
    curve_refill_recover_sec_ = std::max(0.0f, curve_refill_recover_sec_ - diag_dt_s);
  }

  last_measured_steam_ = 0.0f;
  chi_eligible_ = false;
  chi_instant_ = 0;
  boil_status_ = steam_voltage_ > 0 ? "UNCONFIRMED" : "COLD";
  if (boil_achieved_ && steam_voltage_ > BOILING_MIN_VOLTAGE) {
    boil_status_ = "BOILING";

    float dry_air_mass_lbs_hr = (supply_flow_ * 0.5886f) * 60.0f * RHO_IMP;
    float theo_grains = (steam_mass_kg_hr_ / 0.453592f) * (7000.0f / 60.0f);
    float actual_grains = (duct_w_ - supply_w_) * 7.0f * dry_air_mass_lbs_hr / 60.0f;

    // CHI Gating strictly evaluated off physical boil state
    if (theo_grains > 100.0f && boil_achieved_ && !stasis_active_ && std::isfinite(actual_grains) &&
        std::isfinite(theo_grains) && std::isfinite(supply_flow_) && supply_flow_ > 0) {
      chi_eligible_ = true;
      chi_instant_ = actual_grains / theo_grains;
      chi_instant_ = std::max(0.0f, std::min(2.0f, chi_instant_));
      chi_ema_ = (CHI_ALPHA * chi_instant_) + ((1.0f - CHI_ALPHA) * chi_ema_);

      // --- Boiler Curve Learning (steady-state settling gate) ---
      float actual_lbs_hr = actual_grains * 60.0f / 7000.0f;
      last_measured_steam_ = actual_lbs_hr;

      int bin_idx = boiler_curve_bin_idx(steam_voltage_);
      if (bin_idx >= 0) {
        const float dt_s = (std::isfinite(dt_) && dt_ > 0.0f && dt_ <= 120.0f) ? dt_ : 5.0f;
        if (bin_idx != curve_last_bin_) {
          const float remaining = std::max(0.0f, curve_settle_required_sec_ - curve_bin_dwell_sec_);
          float new_req = 0.0f;
          if (curve_last_bin_ == -1) {
            new_req = 0.0f;
          } else if (curve_last_bin_ == -2 || bin_idx > curve_last_bin_) {
            new_req = std::max(BOILER_CURVE_RAMP_UP_SETTLE_SEC, remaining);
          } else {
            new_req = std::max(BOILER_CURVE_STEP_DOWN_SETTLE_SEC, remaining);
          }
          curve_last_bin_ = bin_idx;
          curve_settle_required_sec_ = new_req;
          curve_bin_dwell_sec_ = 0.0f;
        } else {
          curve_bin_dwell_sec_ += dt_s;
        }
        if (actual_lbs_hr > 0.0f && curve_bin_dwell_sec_ >= curve_settle_required_sec_ && refill_freeze_ticks_ == 0 &&
            curve_refill_recover_sec_ <= 0.0f) {
          uint32_t count = boiler_curve_counts_[bin_idx];
          float alpha = count < BOILER_CURVE_MIN_SAMPLES ? 1.0f / (count + 1) : BOILER_CURVE_ALPHA;
          boiler_curve_[bin_idx] += alpha * (actual_lbs_hr - boiler_curve_[bin_idx]);
          if (count < UINT32_MAX)
            boiler_curve_counts_[bin_idx]++;
        }
      } else {
        curve_last_bin_ = -2;
        curve_bin_dwell_sec_ = 0.0f;
        curve_settle_required_sec_ = 0.0f;
      }
    } else {
      curve_last_bin_ = -2;
      curve_bin_dwell_sec_ = 0.0f;
      curve_settle_required_sec_ = 0.0f;
    }
  } else {
    boil_status_ = "COLD";
    curve_last_bin_ = -2;
    curve_bin_dwell_sec_ = 0.0f;
    curve_settle_required_sec_ = 0.0f;
  }

  float effective_steam_lbs_hr = 0.0f;
  if (steam_voltage_ <= 0.0f) {
    effective_steam_lbs_hr = 0.0f;
  } else if (last_measured_steam_ > 0.0f) {
    effective_steam_lbs_hr = last_measured_steam_;
  } else {
    const float expected_curve = expected_steam_at_voltage(steam_voltage_);
    effective_steam_lbs_hr = (expected_curve > 0.0f) ? expected_curve : (steam_mass_kg_hr_ / 0.453592f);
  }
  effective_steam_lbs_hr_ = effective_steam_lbs_hr;
  net_flux_ = effective_steam_lbs_hr - (vent_loss_ + loss_infil_);
  update_adaptive_leakage();

  // Persist to NVS every 5 minutes
  nvs_persist_counter_++;
  if (nvs_persist_counter_ >= NVS_PERSIST_TICKS) {
    nvs_persist_counter_ = 0;
    checkpoint_learning();
  }
}

void HapsicController::update_economy_advisory() {
  float dry_air_kg_hr = std::max(0.0f, supply_flow_) * 0.5886f * 60.0f * RHO_IMP * 0.453592f;
  float outdoor_delta_g_kg = outdoor_w_ - room_w_;
  float passive_import_kg_hr = dry_air_kg_hr * std::max(0.0f, outdoor_delta_g_kg) / 1000.0f;
  float passive_export_kg_hr = dry_air_kg_hr * std::max(0.0f, -outdoor_delta_g_kg) / 1000.0f;
  economy_passive_import_lbs_hr_ = passive_import_kg_hr * 2.20462f;
  economy_passive_export_lbs_hr_ = passive_export_kg_hr * 2.20462f;

  bool active_steam = steam_voltage_ > 0.1f;
  float room_deficit = target_room_dp_ - room_dp_;
  bool useful_demand = room_deficit > (0.2f / 1.8f);
  economy_steaming_active_ = active_steam;
  economy_useful_demand_ = useful_demand;
  economy_passive_import_candidate_ =
      useful_demand && economy_passive_import_lbs_hr_ >= 0.05f && outdoor_dp_ <= (target_room_dp_ + (0.5f / 1.8f));
  bool negative_net = net_flux_ <= 0.0f;
  bool severe_negative_net = net_flux_ <= -0.5f;
  bool recovering = net_flux_ > 0.25f;

  if (active_steam && useful_demand && negative_net) {
    economy_negative_streak_sec_ += dt_;
  } else {
    economy_negative_streak_sec_ = 0.0f;
  }

  if (active_steam && useful_demand && severe_negative_net) {
    economy_severe_streak_sec_ += dt_;
  } else {
    economy_severe_streak_sec_ = 0.0f;
  }

  if (active_steam && recovering) {
    economy_recovery_streak_sec_ += dt_;
  } else {
    economy_recovery_streak_sec_ = 0.0f;
  }

  economy_advisory_active_ = economy_negative_streak_sec_ >= 900.0f;
  economy_advisory_severe_ = economy_severe_streak_sec_ >= 900.0f;

  if (economy_advisory_severe_) {
    economy_advisory_reason_ = "SEVERE_NEGATIVE_NET_FLUX";
    economy_advisory_target_delta_ = -1.0f;
  } else if (economy_advisory_active_) {
    economy_advisory_reason_ = "NEGATIVE_NET_FLUX";
    economy_advisory_target_delta_ = -0.5f;
  } else if (economy_negative_streak_sec_ > 0.0f) {
    economy_advisory_reason_ = "EVALUATING_NEGATIVE_NET_FLUX";
    economy_advisory_target_delta_ = 0.0f;
  } else if (economy_recovery_streak_sec_ >= 900.0f) {
    economy_advisory_reason_ = "RECOVERED";
    economy_advisory_target_delta_ = 0.0f;
  } else {
    economy_advisory_reason_ = "CLEAR";
    economy_advisory_target_delta_ = 0.0f;
  }
}

// =============================================================================
// BOILER CHARACTERIZATION — helpers
// =============================================================================

int HapsicController::boiler_curve_bin_idx(float voltage) {
  for (int i = BOILER_CURVE_BINS - 1; i >= 0; --i) {
    if (voltage >= BOILER_CURVE_BANDS[i].lower_v)
      return i;
  }
  return -1;
}

float HapsicController::voltage_for_steam_rate(float target_lbs_hr) {
  // Check if any bin is trained
  bool any_trained = false;
  for (int i = 0; i < BOILER_CURVE_BINS; i++) {
    if (boiler_curve_counts_[i] >= BOILER_CURVE_MIN_SAMPLES && boiler_curve_[i] > 0.0f) {
      any_trained = true;
      break;
    }
  }

  if (!any_trained) {
    // Fallback: linear nameplate model
    return std::min(9.5f, (target_lbs_hr / (max_capacity_ / 0.453592f)) * 10.0f);
  }

  // Walk bins low→high to find where target falls
  for (int i = 0; i < BOILER_CURVE_BINS; i++) {
    if (boiler_curve_counts_[i] < BOILER_CURVE_MIN_SAMPLES)
      continue;
    if (boiler_curve_[i] <= 0.0f)
      continue;

    float anchor_v = BOILER_CURVE_BANDS[i].anchor_v;

    if (boiler_curve_[i] >= target_lbs_hr) {
      float prev_rate = 0.0f;
      float prev_v = 0.0f;
      for (int j = i - 1; j >= 0; j--) {
        if (boiler_curve_counts_[j] >= BOILER_CURVE_MIN_SAMPLES && boiler_curve_[j] > 0.0f) {
          prev_rate = boiler_curve_[j];
          prev_v = BOILER_CURVE_BANDS[j].anchor_v;
          break;
        }
      }

      if (boiler_curve_[i] == prev_rate) {
        return anchor_v;
      }

      float frac = (target_lbs_hr - prev_rate) / (boiler_curve_[i] - prev_rate);
      return std::min(9.5f, prev_v + frac * (anchor_v - prev_v));
    }
  }

  return 9.5f;  // Target exceeds all learned bins
}

float HapsicController::get_effective_max_capacity() {
  float best = 0.0f;
  for (int i = 0; i < BOILER_CURVE_BINS; i++) {
    if (boiler_curve_counts_[i] >= BOILER_CURVE_MIN_SAMPLES && boiler_curve_[i] > best) {
      best = boiler_curve_[i];
    }
  }
  if (best > 0.0f)
    return best;
  return (max_capacity_ / 0.453592f) * chi_ema_;
}

// =============================================================================
// TELEMETRY — MQTT JSON + HA Text Sensors
// =============================================================================

void HapsicController::update_airflow_shadow() {
  const auto now = esp_timer_get_time() / 1e6;
  const auto flow = sensor_value(supply_flow_sensor_);
  const auto rh = sensor_value(duct_rh_sensor_);
  airflow_shadow_v_ = NAN;
  if (!std::isfinite(flow) || flow <= 0 || !std::isfinite(rh))
    return;
  shadow_samples_[shadow_index_] = {now, flow};
  shadow_index_ = (shadow_index_ + 1) % 13;
  float peak = flow;
  for (const auto &sample : shadow_samples_)
    if (now - sample.time <= 60)
      peak = std::max(peak, sample.flow);
  airflow_shadow_v_ = rh >= 82 && flow <= .9f * peak ? 0 : steam_voltage_;
}

float HapsicController::effective_loop_b_target_dp() const {
  float eff_duct_target = target_duct_dp_;
  if (fsm_state_ == ACTIVE_CRUISE && recovery_.record.mode == RecoveryMode::NORMAL && boil_achieved_ &&
      !stasis_active_ && steam_voltage_ >= SOLENOID_MIN && std::isfinite(ema_duct_temp_)) {
    auto cap_psych = MagnusTetens::calculate(ema_duct_temp_, 78.0f, P_ATM);
    if (cap_psych.is_valid) {
      eff_duct_target = std::min(eff_duct_target, cap_psych.dew_point_c);
    }
  }
  return eff_duct_target;
}

const char *HapsicController::reported_state() {
  if ((fsm_state_ == ACTIVE_CRUISE || fsm_state_ == ACTIVE_TURBO || fsm_state_ == TURBO_PENDING) &&
      (recovery_.record.mode != RecoveryMode::NORMAL || recovery_.cap == 0))
    return steam_voltage_ > 0 ? "DUCT_LIMITED" : "DUCT_HOLD";
  return state_name(fsm_state_);
}

void HapsicController::publish_telemetry() {
  update_airflow_shadow();
  steam_mass_kg_hr_ = steam_voltage_ / 10.0f * max_capacity_;
  if (fsm_state_ == FAULT)
    boil_status_ = "UNKNOWN";
  else if (steam_voltage_ <= 0)
    boil_status_ = "COLD";
  if (fsm_text_)
    fsm_text_->publish_state(reported_state());
  if (fault_text_)
    fault_text_->publish_state(fault_reason_);

  float active_loop_a_target =
      (eco_target_active_ && std::isfinite(effective_target_dp_)) ? effective_target_dp_ : target_room_dp_;
  float loop_a_error = active_loop_a_target - room_dp_;
  float KP_A = (kp_a_number_ && std::isfinite(kp_a_number_->state)) ? kp_a_number_->state : 2.0f;
  float KI_A = (ki_a_number_ && std::isfinite(ki_a_number_->state)) ? ki_a_number_->state : 0.1f;
  float loop_a_p_term = KP_A * loop_a_error;
  float loop_a_i_term = KI_A * integrator_a_;

  const float eff_duct_target = effective_loop_b_target_dp();
  float loop_b_error = eff_duct_target - duct_dp_;
  if (std::abs(loop_b_error) < DEADBAND)
    loop_b_error = 0.0f;
  if (loop_b_error_valid_)
    loop_b_error = loop_b_active_error_;
  float KP_B = (kp_b_number_ && std::isfinite(kp_b_number_->state)) ? kp_b_number_->state : 0.10f;
  float KI_B = (ki_b_number_ && std::isfinite(ki_b_number_->state)) ? ki_b_number_->state : 0.02f;
  float loop_b_p_term = KP_B * (loop_b_error * 1.8f);
  float loop_b_i_term = KI_B * integrator_b_;

  // ESP32 API Opt-In Telemetry
  if (tel_feasibility_max_achievable_dp_)
    tel_feasibility_max_achievable_dp_->publish_state(max_achievable_dp_);
  if (tel_feasibility_total_loss_cfm_)
    tel_feasibility_total_loss_cfm_->publish_state(total_loss_cfm_);
  if (tel_loop_a_pv_room_dp_)
    tel_loop_a_pv_room_dp_->publish_state(room_dp_);
  if (tel_loop_a_error_)
    tel_loop_a_error_->publish_state(loop_a_error);
  if (tel_loop_a_p_term_)
    tel_loop_a_p_term_->publish_state(loop_a_p_term);
  if (tel_loop_a_i_term_)
    tel_loop_a_i_term_->publish_state(loop_a_i_term);
  if (tel_loop_a_integrator_)
    tel_loop_a_integrator_->publish_state(integrator_a_);
  if (tel_loop_a_output_target_)
    tel_loop_a_output_target_->publish_state(target_duct_dp_);
  if (tel_loop_b_pv_duct_dp_)
    tel_loop_b_pv_duct_dp_->publish_state(duct_dp_);
  if (tel_loop_b_error_)
    tel_loop_b_error_->publish_state(loop_b_error);
  if (tel_loop_b_v_ff_)
    tel_loop_b_v_ff_->publish_state(v_ff_);
  if (tel_loop_b_p_term_)
    tel_loop_b_p_term_->publish_state(loop_b_p_term);
  if (tel_loop_b_i_term_)
    tel_loop_b_i_term_->publish_state(loop_b_i_term);
  if (tel_loop_b_integrator_)
    tel_loop_b_integrator_->publish_state(integrator_b_);
  if (tel_loop_b_ideal_voltage_)
    tel_loop_b_ideal_voltage_->publish_state(ideal_voltage_);
  if (tel_batch_stasis_timer_sec_)
    tel_batch_stasis_timer_sec_->publish_state(stasis_timer_sec_);
  if (tel_batch_zero_volt_ticks_)
    tel_batch_zero_volt_ticks_->publish_state(zero_volt_ticks_);
  if (tel_limiters_ceiling_volts_)
    tel_limiters_ceiling_volts_->publish_state(ceiling_volts_);
  if (tel_physics_duct_derivative_)
    tel_physics_duct_derivative_->publish_state(duct_derivative_);
  if (tel_physics_structure_velocity_)
    tel_physics_structure_velocity_->publish_state(structure_velocity_);
  if (tel_psychro_pre_steam_dp_)
    tel_psychro_pre_steam_dp_->publish_state(supply_dp_);
  if (tel_psychro_outdoor_dp_)
    tel_psychro_outdoor_dp_->publish_state(outdoor_dp_);
  if (tel_psychro_duct_rh_ema_)
    tel_psychro_duct_rh_ema_->publish_state(duct_rh_);
  if (tel_io_volts_out_)
    tel_io_volts_out_->publish_state(steam_voltage_);
  if (tel_io_steam_mass_lbs_)
    tel_io_steam_mass_lbs_->publish_state(steam_mass_kg_hr_ * 2.20462f);
  if (tel_health_chi_ema_)
    tel_health_chi_ema_->publish_state(chi_ema_);
  if (tel_health_chi_instant_)
    tel_health_chi_instant_->publish_state(chi_eligible_ ? chi_instant_ : NAN);
  if (tel_health_effective_max_)
    tel_health_effective_max_->publish_state(get_effective_max_capacity());
  if (tel_health_measured_steam_)
    tel_health_measured_steam_->publish_state(chi_eligible_ ? last_measured_steam_ : NAN);
  if (tel_health_production_efficiency_) {
    float eff = 0.0f;
    if (steam_mass_kg_hr_ / 0.453592f > 0.1f && last_measured_steam_ > 0.0f)
      eff = (last_measured_steam_ / (steam_mass_kg_hr_ / 0.453592f)) * 100.0f;
    tel_health_production_efficiency_->publish_state(chi_eligible_ ? eff : NAN);
  }
  if (tel_health_boil_status_)
    tel_health_boil_status_->publish_state(boil_status_);

  if (tel_feasibility_is_infeasible_)
    tel_feasibility_is_infeasible_->publish_state(is_target_infeasible_);
  if (tel_batch_boil_achieved_)
    tel_batch_boil_achieved_->publish_state(boil_achieved_);
  if (tel_batch_stasis_active_)
    tel_batch_stasis_active_->publish_state(stasis_active_);
  if (tel_psychro_duct_temp_fallback_active_)
    tel_psychro_duct_temp_fallback_active_->publish_state(duct_temp_fallback_active_);

  if (tel_limiters_active_limit_)
    tel_limiters_active_limit_->publish_state(active_limit_);

  std::string json = legacy_telemetry_json();

#ifdef USE_MQTT
  if (mqtt::global_mqtt_client != nullptr) {
#ifdef DESK_MODE
    mqtt::global_mqtt_client->publish("hapsic-desk/telemetry/state", json);
#else
    mqtt::global_mqtt_client->publish("hapsic-plc/telemetry/state", json);
#endif
  }
#endif

  if (tick_counter_ % 2 == 0) {
    publish_terminal_heartbeat();
  }
}

std::string HapsicController::legacy_telemetry_json() {
  steam_mass_kg_hr_ = steam_voltage_ / 10.0f * max_capacity_;
  if (fsm_state_ == FAULT)
    boil_status_ = "UNKNOWN";
  else if (steam_voltage_ <= 0)
    boil_status_ = "COLD";
  auto numeric = [](float value) {
    if (!std::isfinite(value))
      return std::string("null");
    char text[48];
    snprintf(text, sizeof(text), "%.6f", value);
    return std::string(text);
  };
  std::string loss = numeric(vent_loss_), flux = numeric(net_flux_);
  std::string ratio = chi_eligible_ ? numeric(chi_instant_) : "null";
  std::string measured = chi_eligible_ ? numeric(last_measured_steam_) : "null";
  float active_loop_a_target =
      (eco_target_active_ && std::isfinite(effective_target_dp_)) ? effective_target_dp_ : target_room_dp_;
  float loop_a_error = active_loop_a_target - room_dp_;
  float KP_A = (kp_a_number_ && std::isfinite(kp_a_number_->state)) ? kp_a_number_->state : 2.0f;
  float KI_A = (ki_a_number_ && std::isfinite(ki_a_number_->state)) ? ki_a_number_->state : 0.1f;
  float loop_a_p_term = KP_A * loop_a_error;
  float loop_a_i_term = KI_A * integrator_a_;

  const float eff_duct_target = effective_loop_b_target_dp();
  float loop_b_error = eff_duct_target - duct_dp_;
  if (std::abs(loop_b_error) < DEADBAND)
    loop_b_error = 0.0f;
  if (loop_b_error_valid_)
    loop_b_error = loop_b_active_error_;
  float KP_B = (kp_b_number_ && std::isfinite(kp_b_number_->state)) ? kp_b_number_->state : 0.10f;
  float KI_B = (ki_b_number_ && std::isfinite(ki_b_number_->state)) ? ki_b_number_->state : 0.02f;
  float loop_b_p_term = KP_B * (loop_b_error * 1.8f);
  float loop_b_i_term = KI_B * integrator_b_;

  float prod_eff = 0.0f;
  if (steam_mass_kg_hr_ / 0.453592f > 0.1f && last_measured_steam_ > 0.0f)
    prod_eff = (last_measured_steam_ / (steam_mass_kg_hr_ / 0.453592f)) * 100.0f;

  if (!chi_eligible_)
    prod_eff = NAN;
  char wind_buf[16];
  if (std::isfinite(wind_speed_mph_)) {
    std::snprintf(wind_buf, sizeof(wind_buf), "%.1f", wind_speed_mph_);
  } else {
    std::snprintf(wind_buf, sizeof(wind_buf), "null");
  }
  const float reported_wind_factor = adaptive_leakage_pinned_ ? 1.0f : leakage_wind_factor_;
  const char *leakage_source = adaptive_leakage_pinned_          ? "configured"
                               : (adaptive_leakage_windows_ > 0) ? "adaptive"
                                                                 : "prior";
  const float steam_mass_lbs = steam_mass_kg_hr_ / 0.453592f;
  char json[4096];
  float eco_delta_c = eco_target_active_ ? (effective_target_dp_ - target_room_dp_) : 0.0f;
  int length = snprintf(
      json, sizeof(json),
      "{"
      "\"fsm\":{\"state\":\"%s\",\"mode\":\"%s\",\"fault_reason\":\"%s\",\"fault\":\"%s\"},"
      "\"airflow_shadow_v\":%.2f,"
      "\"recovery\":{\"state\":\"%s\",\"reason\":\"%s\",\"remaining_s\":%.0f,\"reference_m3h\":%.3f,\"cap_v\":%.1f},"
      "\"process\":{\"user_target\":%.2f,\"effective_target\":%.2f,\"eco_target_active\":%s,"
      "\"eco_target_delta_c\":%.2f,\"eco_target_reason\":\"%s\",\"eco_target_last_transition\":\"%s\","
      "\"is_infeasible\":%s,\"max_achievable\":%.2f,\"max_achievable_dp\":%.2f,"
      "\"room_deficit\":%.2f,\"duct_target\":%.2f,\"structure_velocity\":%.2f,"
      "\"stasis_active\":%s,\"duct_derivative\":%.2f,\"is_boiling\":%s},"
      "\"feasibility\":{\"max_achievable_dp\":%.2f,\"is_infeasible\":%s,"
      "\"effective_target_dp\":%.2f,\"eco_target_active\":%s,\"eco_target_delta_c\":%.2f,"
      "\"eco_target_reason\":\"%s\",\"eco_target_last_transition\":\"%s\","
      "\"total_loss_cfm\":%.2f},"
      "\"loop_a\":{\"sp_user_target\":%.2f,\"pv_room_dp\":%.2f,\"error\":%"
      ".2f,\"p_term\":%.2f,\"i_term\":%.2f,\"integrator\":%.2f,\"is_"
      "frozen\":%s,\"output_target\":%.2f},"
      "\"loop_b\":{\"sp_duct_target\":%.2f,\"sp_effective_duct_target\":%.2f,\"pv_duct_dp\":%.2f,\"error\":%"
      ".2f,\"v_ff\":%.2f,\"p_term\":%.2f,\"i_term\":%.2f,\"integrator\":%."
      "2f,\"is_frozen\":%s,\"ideal_voltage\":%.2f},"
      "\"batch\":{\"boil_achieved\":%s,\"stasis_active\":%s,\"stasis_"
      "timer_sec\":%d,\"zero_volt_ticks\":%u},"
      "\"limiters\":{\"ceiling_volts\":%.2f,\"active_limit\":\"%s\"},"
      "\"physics\":{\"loss_vent\":%s,\"loss_infil\":%.2f,\"effective_steam_lbs_hr\":%.2f,\"flux_net\":%s,"
      "\"leakage_m3_h\":%.1f,\"leakage_base_m3_h\":%.1f,\"leakage_wind_factor\":%.3f,"
      "\"wind_speed_mph\":%s,\"effective_duty_factor\":%.3f,\"leakage_source\":\"%s\","
      "\"leakage_windows\":%u,\"duct_derivative\":%.2f,\"structure_velocity\":%.2f},"
      "\"psychrometrics\":{\"room_dp\":%.2f,\"pre_steam_dp\":%.2f,\"post_steam_dp\":%.2f,\"outdoor_dp\":%.2f,"
      "\"duct_rh_ema\":%.2f,\"bypass_state\":%.1f,\"duct_temp_fallback_active\":%s},"
      "\"io\":{\"volts_out\":%.2f,\"steam_volts\":%.2f,\"steam_mass_lbs\":%.3f,\"steam_mass\":%.3f,"
      "\"expected_steam_lbs_hr\":%.2f},"
      "\"advisory\":{\"economy_active\":%s,\"economy_severe\":%s,"
      "\"steaming_active\":%s,\"useful_demand\":%s,"
      "\"passive_import_candidate\":%s,\"passive_import_lbs_hr\":%.3f,"
      "\"passive_export_lbs_hr\":%.3f,"
      "\"economy_reason\":\"%s\",\"negative_net_minutes\":%.1f,"
      "\"severe_negative_minutes\":%.1f,\"recovery_minutes\":%.1f,"
      "\"suggested_target_delta\":%.1f},"
      "\"fan_optimizer\":{\"enabled\":%s,\"recommended\":\"%s\",\"net_low_lb_h\":%.3f,"
      "\"net_medium_lb_h\":%.3f,\"net_high_lb_h\":%.3f,\"owned_high\":%s,\"reason\":\"%s\"},"
      "\"health\":{\"math_revision\":2,\"chi_eligible\":%s,\"chi_ratio\":%s,\"chi_ema\":%.4f,"
      "\"boil_status\":\"%s\",\"effective_max_capacity\":%.3f,"
      "\"measured_steam_lbs_hr\":%s,\"production_efficiency\":%.1f,"
      "\"boiler_curve\":[%.3f,%.3f,%.3f,%.3f],"
      "\"boiler_curve_samples\":[%u,%u,%u,%u]}"
      "}",
      reported_state(), state_name(fsm_state_), fault_reason_.c_str(), fault_reason_.c_str(), airflow_shadow_v_,
      recovery_.name(), recovery_.reason, recovery_.remaining, recovery_.record.reference, recovery_.cap,
      target_room_dp_, active_loop_a_target, eco_target_active_ ? "true" : "false", eco_delta_c,
      eco_target_reason_.c_str(), eco_target_last_transition_.c_str(), is_target_infeasible_ ? "true" : "false",
      max_achievable_dp_, max_achievable_dp_, target_room_dp_ - room_dp_, target_duct_dp_, structure_velocity_,
      stasis_active_ ? "true" : "false", duct_derivative_, boil_achieved_ ? "true" : "false", max_achievable_dp_,
      is_target_infeasible_ ? "true" : "false", active_loop_a_target, eco_target_active_ ? "true" : "false",
      eco_delta_c, eco_target_reason_.c_str(), eco_target_last_transition_.c_str(), total_loss_cfm_, target_room_dp_,
      room_dp_, loop_a_error, loop_a_p_term, loop_a_i_term, integrator_a_, "false", target_duct_dp_, target_duct_dp_,
      eff_duct_target, duct_dp_, loop_b_error, v_ff_, loop_b_p_term, loop_b_i_term, integrator_b_, "false",
      ideal_voltage_, boil_achieved_ ? "true" : "false", stasis_active_ ? "true" : "false", stasis_timer_sec_,
      zero_volt_ticks_, ceiling_volts_, active_limit_.c_str(), loss.c_str(), loss_infil_, effective_steam_lbs_hr_,
      flux.c_str(), effective_leakage_m3_h(), natural_infiltration_cfm_ / 0.5886f, reported_wind_factor, wind_buf,
      effective_duty_factor_, leakage_source, adaptive_leakage_windows_, duct_derivative_, structure_velocity_,
      room_dp_, supply_dp_, duct_dp_, outdoor_dp_, duct_rh_, bypass_pct_, duct_temp_fallback_active_ ? "true" : "false",
      steam_voltage_, steam_voltage_, steam_mass_lbs, steam_mass_lbs, expected_steam_at_voltage(steam_voltage_),
      economy_advisory_active_ ? "true" : "false", economy_advisory_severe_ ? "true" : "false",
      steam_voltage_ > 0.1f ? "true" : "false", economy_useful_demand_ ? "true" : "false",
      economy_passive_import_candidate_ ? "true" : "false", economy_passive_import_lbs_hr_,
      economy_passive_export_lbs_hr_, economy_advisory_reason_.c_str(), economy_negative_streak_sec_ / 60.0f,
      economy_severe_streak_sec_ / 60.0f, economy_recovery_streak_sec_ / 60.0f, economy_advisory_target_delta_,
      fan_optimizer_enabled_ ? "true" : "false", fan_optimizer_recommended_.c_str(), fan_net_low_lb_h_,
      fan_net_medium_lb_h_, fan_net_high_lb_h_, fan_optimizer_owned_high_ ? "true" : "false",
      fan_optimizer_reason_.c_str(), chi_eligible_ ? "true" : "false", ratio.c_str(), chi_ema_, boil_status_.c_str(),
      get_effective_max_capacity(), measured.c_str(), prod_eff, boiler_curve_[0], boiler_curve_[1], boiler_curve_[2],
      boiler_curve_[3], boiler_curve_counts_[0], boiler_curve_counts_[1], boiler_curve_counts_[2],
      boiler_curve_counts_[3]);

  if (length < 0 || static_cast<size_t>(length) >= sizeof(json))
    return "{}";
  // snprintf spells nonfinite floats as nan/inf, which JSON does not permit.
  std::string result(json);
  for (const std::string token : {"-nan", "nan", "-inf", "inf"}) {
    size_t at = 0;
    while ((at = result.find(token, at)) != std::string::npos) {
      bool left = at > 0 && (result[at - 1] == ':' || result[at - 1] == '[' || result[at - 1] == ',');
      size_t end = at + token.size();
      bool right = end < result.size() && (result[end] == ',' || result[end] == '}' || result[end] == ']');
      if (left && right)
        result.replace(at, token.size(), "null");
      at += 4;
    }
  }
  return result;
}

void HapsicController::publish_terminal_heartbeat() {
  const float kp_b = (kp_b_number_ && std::isfinite(kp_b_number_->state)) ? kp_b_number_->state : 0.10f;
  const float ki_b = (ki_b_number_ && std::isfinite(ki_b_number_->state)) ? ki_b_number_->state : 0.02f;
  const float eff_duct_sp = effective_loop_b_target_dp();
  const float raw_b_err = eff_duct_sp - duct_dp_;
  const float eff_b_err =
      loop_b_error_valid_ ? loop_b_active_error_ : (std::abs(raw_b_err) < DEADBAND ? 0.0f : raw_b_err);
  const float loop_b_p_term = kp_b * (eff_b_err * 1.8f);
  (void)loop_b_p_term;
  (void)ki_b;
  ESP_LOGI("hapsic",
           "[HEARTBEAT] %s [Boil:%s|Stasis:%ds] | R_DP: %.1fC (SP:%.1fC, "
           "IntA:%.1f) | D_DP: %.1fC (SP:%.1fC, IntB:%.1f) | dDP/dt: %.1fC/m | "
           "Lim: %s | Out: %.1fV [FF:%.1f|P:%.1f|I:%.1f] | EcoAdv: %s neg=%.0fm severe=%.0fm delta=%.1fF",
           reported_state(), boil_achieved_ ? "1" : "0", stasis_timer_sec_, room_dp_, target_room_dp_, integrator_a_,
           duct_dp_, eff_duct_sp, integrator_b_, duct_derivative_, active_limit_.c_str(), steam_voltage_, v_ff_,
           loop_b_p_term, ki_b * integrator_b_, economy_advisory_reason_.c_str(), economy_negative_streak_sec_ / 60.0f,
           economy_severe_streak_sec_ / 60.0f, economy_advisory_target_delta_);
}

// =============================================================================
// ROBUST DISPLAY & CONTROLS (Native M5GFX)
// =============================================================================

#ifndef TFT_BLACK
#define TFT_BLACK 0x0000
#define TFT_RED 0xF800
#define TFT_ORANGE 0xFD20
#define TFT_GREEN 0x07E0
#define TFT_WHITE 0xFFFF
#define TFT_DARKGRAY 0x7BEF
#define top_left 0
#endif

void HapsicController::update_display() {
#ifdef USE_ESP32
  if (!M5StamPLC_ptr)
    return;
  M5StamPLC.Display.fillScreen(TFT_BLACK);

  // Top Bar (Status)
  M5StamPLC.Display.setTextDatum(top_left);
  M5StamPLC.Display.setCursor(5, 5);

  if (fsm_state_ == FAULT || fsm_state_ == MAINTENANCE_LOCKOUT) {
    M5StamPLC.Display.setTextColor(TFT_RED, TFT_BLACK);
    M5StamPLC.Display.printf("STATE: %s", reported_state());
    M5StamPLC.Display.setCursor(5, 20);
    M5StamPLC.Display.printf("REASON: %s", fault_reason_.c_str());
  } else if (fsm_state_ == HYGIENIC_PURGE || fsm_state_ == ACTIVE_TURBO) {
    M5StamPLC.Display.setTextColor(TFT_ORANGE, TFT_BLACK);
    M5StamPLC.Display.printf("STATE: %s", reported_state());
  } else {
    M5StamPLC.Display.setTextColor(TFT_GREEN, TFT_BLACK);
    M5StamPLC.Display.printf("STATE: %s", reported_state());
  }

  // Telemetry (Temps, DP, and Outputs — distinct non-overlapping rows)
  const float active_sp =
      (eco_target_active_ && std::isfinite(effective_target_dp_)) ? effective_target_dp_ : target_room_dp_;
  M5StamPLC.Display.setTextColor(TFT_WHITE, TFT_BLACK);
  M5StamPLC.Display.setCursor(5, 36);
  M5StamPLC.Display.printf("Room DP: %.1f C (Tgt: %.1f C)", room_dp_, active_sp);

  M5StamPLC.Display.setCursor(5, 52);
  M5StamPLC.Display.printf("Duct: %.1f C | RH: %.1f%%", duct_temp_, duct_rh_);

  M5StamPLC.Display.setCursor(5, 68);
  M5StamPLC.Display.printf("Stm: %.1f V | Fan: %.1f V", steam_voltage_, fan_voltage_);

  // Diagnostics
  M5StamPLC.Display.setTextColor(TFT_DARKGRAY);
  M5StamPLC.Display.setCursor(5, 105);
  M5StamPLC.Display.printf("UP: %.0fs", static_cast<double>(esp_timer_get_time()) / 1e6);
#endif
}

void HapsicController::update_buttons() {
#ifdef USE_ESP32
  M5StamPLC.update();  // Update physical button states

  // BtnA: STOP ALL (Emergency Hard Stop)
  if (M5StamPLC.BtnA.pressedFor(1000)) {
    if (fsm_state_ != FAULT) {
      ESP_LOGE("hapsic", "USER BUTTON E-STOP TRIGGERED!");
      fsm_state_ = FAULT;
      fault_reason_ = "USER_E_STOP";
      fault_clear_ticks_ = 999999;  // Requires manual reset
      force_safe_outputs();
      write_output();
    }
  }
  // BtnB: Soft STOP (Standby)
  else if (M5StamPLC.BtnB.wasClicked()) {
    if (fsm_state_ != FAULT && fsm_state_ != STANDBY) {
      ESP_LOGW("hapsic", "USER BUTTON SOFT STOP TRIGGERED!");
      fsm_state_ = STANDBY;
      reset_control_state();
      write_output();
    }
  }
#endif
}

}  // namespace hapsic
}  // namespace esphome
