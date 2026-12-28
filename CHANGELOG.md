# Changelog

All notable changes to the HAPSIC Controller are documented here.
Versions follow [Semantic Versioning](https://semver.org/).

## [v2.20.3] — 2026-12-27

### Add 60 s Shelly hardware watchdog keepalive & on-device Shelly Gen3 failsafe script

- **Shelly native `auto_off` watchdog keepalive (`HapsicController._write_output`, `SHELLY_WATCHDOG_REFRESH_SECONDS = 60.0`):** Periodically re-dispatches `light/turn_on` at the active brightness every 60 seconds during steady-state cruise (in addition to brightness changes, `off` recovery, and recovery from transient Shelly offline blips), resetting the Shelly Dimmer 0/1-10V PM Gen3's native hardware `auto_off` timer (`auto_off_delay: 300 s`). If AppDaemon stalls, crashes, blocks on a down plugin, or HA/Wi-Fi drops, the Shelly autonomously cuts the 0–10 V steam output to `0 V` on-device instead of staying stuck open-loop. Preserves `output_commands.uncertain` interlocks, resets refresh state on OFF, and retries on the next tick if a refresh call fails.
- **On-device Shelly Gen3 failsafe script (`scripts/shelly_failsafe.js`):** Autonomous local mJS/Espruino safety script for the Shelly Dimmer 0/1-10V PM Gen3 that polls the locally wired Add-On duct RH probe (`input:100`, validating finite `[0, 100]` readings and empty `errors`) every 5 s and cuts `light:0` to `0 V` if duct RH sustains `>= 86.0%` for 30 s (or `>= 88.0%` for 10 s), strictly above HAPSIC's `85.75%` EMA zero-volt ceiling (and aligned with HAPSIC's `88.0%` raw high-limit) so normal `3.5 V` min-fire operation is untouched while preventing condensation even if HAPSIC and HA are completely offline. Holds latched until duct RH clears below `84.0%` (with deadband decay) so transient RPC failures or stale commands re-cut in 5 s.

## [v2.20.2] — 2026-12-27

### Remove fixed brake-cooldown & startup-pulse decay clocks and calibrate startup plume to learned min-fire (Python + ESPHome parity)

- **Physics-based brake guards replace 60-minute fixed cooldown clocks (`_run_fan_optimizer`, Python + C++):** Removes `fan_low_lockout_until_ticks`, `fan_medium_lockout_until_ticks`, and `fan_low_brake_lockout_ticks` (`720` ticks). `LOW_EARLY_BRAKE` and `MED_EARLY_BRAKE` now latch the failed `78%`-RH duct capacity (`fan_low_brake_cap_lb_h` / `fan_medium_brake_cap_lb_h`, reasons `LOW_BRAKE_GUARD` / `MED_BRAKE_GUARD`) and clear immediately on physics — either when duct capacity improves by `>= +0.30 lb/h` (warmer/drier supply air) or when confirmed settled steaming cruise (`boil_achieved`, `refill_freeze == 0`, `live_steam >= 0.75 * min_fire`, `effective_rh < 74%`, `|dDP/dt| < 0.5°F/min`, learned min-fire) proves `>= +0.50 lb/h` capacity headroom above min-fire (plus clean reset on `STANDBY`/`FAULT`/`DISABLED`).
- **Calibrated startup plume baseline & zero fixed decay clocks (`baseline_startup_pulse`, `_update_anti_cycle_state`, Python + C++):** Replaces the hardcoded `4.0–4.6 lb/h` floor / `5.25 lb/h` cap and both the `180`-tick (`15 min`) and `60`-tick (`5 min`) pulse relaxation timers with a learned-curve baseline (`min(hw_cap, max(2.0, min_fire * 1.15))`, initialized at `0.0` so `max(baseline, startup_pulse_lb_h)` tracks real `3.5 V` output, e.g. `3.31 lb/h` for `2.88 lb/h` bin 0, bounded by physical hardware capacity so partial-bin learning never paralyzes adaptation). Early wet stops adapt upward by `+0.35 lb/h` up to `min(hw_cap, baseline + 1.0)` and reset cleanly to `baseline` on physics — either on confirmed settled steaming cruise or when the canister has cooled (`not boil_achieved` outside active recovery countdowns).

## [v2.20.1] — 2026-12-27

### Eliminate Loop A premature freeze, hold 3.5 V min-fire while dry, and fix cold-duct High ↔ Medium ping-pong & startup-screen deadlocks (Python + ESPHome parity)

- **Loop A physical saturation anti-windup (`execute_loop_a`, Python + C++):** Replaces the blind `is_target_infeasible` integrator freeze (which pinned `target_duct_dp` down at `52.5–52.8°F` whenever the eco anti-dryout floor sat marginally above `max_achievable_dp` while the boiler loafed at `4 V` and `68%` duct RH) with true physical saturation freezing (`ideal_output >= min(max_clamp, cap_dp_78)` using finite/initialized duct temperature, or `steam_voltage >= 9.5 V`).
- **Loop B continuous `3.5 V` minimum-fire hold (`execute_loop_b`, Python + C++):** Holds continuous `3.5 V` (`MIN_FIRE_HOLD`) instead of stepping `3.5 V → 0.0 V` into a 5-minute ASCT lockout whenever already firing (`prev_voltage >= 3.5 V`), `boil_achieved`, `recovery == NORMAL`, active cruise/turbo, `room_dp < active_room_target - 0.1°F`, and `max(duct_rh, raw_rh) < 76.0%`. Also clamps continuous `(3.5, 4.0)` down-slew cleanly to `3.5 V` while preserving ASCT lockout (`0.0 V` never ignites), satisfied-room shutoffs, `>= 76%` RH release, early brake, `82%` safety ceiling, and `NaN`/unboiled/`STANDBY` fail-closed guards.
- **Cold-duct `High ↔ Medium` ping-pong & `144-min` startup-screen deadlock fix (`evaluate_optimal_fan_speed`, `_run_fan_optimizer`, `_update_anti_cycle_state`, Python + C++):**
  - Adds learned-min-fire `MED_MIN_FIRE_CHOKED` and `MED_MIN_FIRE_RESCUE` guards (`>= 76%` RH) on `Medium`/`High` plus a 60-minute `MED_BRAKE_COOLDOWN` (`fan_medium_lockout_until_ticks`) after `MED_EARLY_BRAKE` and `HOLD_HIGH_LIVE_LOAD`, stopping 15-minute `High ↔ Medium` ping-pong into cold `58°F` supply ducts.
  - Adds `MED_STARTUP_BLOCKED` escalation (`Medium → High`) and `HOLD_HIGH_FOR_START` when `Medium` saturates under the startup plume while `High` does not, plus a 15-minute (`180`-tick) `-0.25 lb/h` relaxation of `startup_pulse_lb_h` toward baseline during continuous `startup_screen_blocked` ticks so adapted pulses can never cause an unbounded Catch-22 `0.0 V` deadlock even when `High` is disabled.

## [v2.20.0] — 2026-12-25

### Enable automatic eco target adjustment, fix winter canister/delivery diagnostics deadlocks & round Mission Control cards (Python + ESPHome parity)

- **Enable automatic eco target adjustment in deployment configs (`apps.yaml`, `stamplc.yaml`, `stamplc_desk.yaml`):** Enables `eco_auto_target_enabled: true` across AppDaemon, production ESPHome, and desk ESPHome configurations (retaining the safe `False` default on unconfigured library instances), now protected by `v2.18.2`'s exogenous ERV feasibility solver and `room_dp + 1.1°F` anti-dryout floor.
- **Eliminate fake 15-minute `WARMUP` resets on transient air/pressure source blips during active boil (`DeliveryObserver`, `hapsic_diagnostics::Observer` & `DiagnosticComponent`, Python + C++):** When an air or pressure sensor triggers `INVALID_OR_MISSING_SOURCE` or `LOW_FLOW` while the actuator `command` sample remains verified, non-faulted, non-uncertain, fresh (`0 <= age <= 15 s`), and continuously observed (`mono - last_demand_mono <= 15 s`) above `0 V`, `observe()` interrupts stability (`STABILIZING`, clearing `window`, `delivery_window`, `qualified_seconds`, and `zero_since`) without wiping `demand_since`. Also separates C++ `DiagnosticComponent` sub-tick `fault_latched_` from non-fault `COMMAND_EVENT` modulation steps (`> 0.2 V`) and scopes `/inputs` relay-age uncertainty strictly to `command_source: production`, eliminating spurious firmware `WARMUP` resets on Loop B modulation steps and local-mode air-relay stalls while still enforcing full `900 s` warmup on cold starts, `> 15 s` observation gaps, sub-tick `0 V`/`FAULT` transitions, clock steps, and restarts.
- **Unblock winter `78%`-duct-RH-capped canister health evidence (`min_evidence_voltage = 3.5 V`, `"delivery-si-3"`, Python + ESPHome codegen/C++):** Lowers the canister-evidence command gate from hardcoded `>= 9.0 V` (unreachable in winter boiled cruise under the `78%` duct-RH cap, which holds steady cruise at `3.5–6.5 V`) to configurable `min_evidence_voltage` defaulting to `3.5 V` (`- 1e-6` float tolerance, matching the physical minimum-fire floor and voltage-and-flow-matched `0.5 V` reference bins) across both Python `apps.yaml` and ESPHome `hapsic_diagnostics` YAML schema under storage contract `"delivery-si-3"`.
- **Fix diagnostic checkpoint `restore()` rejection when `max_age > 120 s` (`DeliveryObserver._validate_state`):** Validates persisted evidence block durations against `self.config["max_age"]` rather than a hardcoded `120 s` constant, matching C++ `Observer::valid_state()` (`b.seconds <= config.max_age`) so sites tuned for report-on-change HA sensors (`max_age >= 3600 s`) never lose calibration/evidence on restart.
- **Optional baseline envelope tolerances (`upstream_t_margin`, `upstream_rh_margin`, `flow_margin`, Python + ESPHome codegen/C++):** Adds opt-in non-negative baseline envelope padding (defaulting to `0.0` for strict exact-envelope compatibility) across Python and ESPHome YAML schema so diurnal/seasonal ERV supply shifts and Low/Medium fan-optimizer transitions do not strand calibrated winter operation in `OUTSIDE_BASELINE_ENVELOPE`.
- **Mission Control card rounding & evidence labeling (`dashboards/mission-control.yaml`):** Rounds `Estimated Steam Delivery` (`2` decimals), `Delivery Performance` (`1` decimal), and `Canister Performance` (`1` decimal) on Mushroom summary cards (fixing raw 15-decimal float overflow) and updates `"High-demand evidence"` to `"Qualified canister evidence"`.

## [v2.19.2] — 2026-12-25

### Post-refill re-boil sawtooth damping, quantized RH slope normalization & fresher telemetry/modulation windows (Python + ESPHome parity)

- **Eliminate post-refill re-boil `3.5 V ↔ 7.0 V` voltage sawtooth (`execute_loop_b`, Python + C++):** Adds a `90 s` (`18`-tick) post-refill grace window (`REFILL_REBOUND_GRACE_TICKS`) after `refill_freeze` ends and skips 15-second linear RH slope projection during boiled post-refill recovery below `77.5%` RH (or below `80.0%` RH when a single Shelly report-on-change quantized jump is `<= 1.5%`), while preserving immediate `3.5 V` protective braking on any genuine `> 1.5%/5s` surge inside grace. Freezes both upward and downward modulation slew ticks during active cold-water `refill_freeze` quenches (`120 s` normal cap, extended up to `360 s` on deep `>= 10%` hourly drain/refill dips), shields steady-state `boiler_curve` learning for `180 s` (`36` ticks) after refill freeze exits, and allows bounded negative integral trim (`[-0.3°F, 0°F]` * `KI_B`) under `cap_78_active` alongside symmetrical `0 V` / `9.5 V` rail anti-windup so Loop B settles near equilibrium instead of rebounding to pre-refill voltage.
- **Report-on-change duct RH slope normalization (`raw_rh_unchanged_sec`, Python + C++):** Accumulates unchanged `5 s` poll dwell strictly during active boiled cruise (`raw_rh_unchanged_sec` / `raw_rh_unchanged_sec_`, capped at `300 s` and cleared across `0 V` idle, Phase 1/2 cold-start stasis, cached-RH dropouts, recovery holds, and fan-speed switches) so quantized `<= 1.5%` Shelly report-on-change steps are divided by true elapsed dwell (`unchanged_sec + dt`) rather than `5.0 s`, eliminating `3×` phantom slope spikes while keeping `5 s` consecutive surges and cold-start shatter protection at full responsiveness. Also tracks `refill_min_rh` across active `refill_freeze` quenches so timeout exits after `>= 2%` rebound above trough retain `90 s` rebound grace even when Shelly holds flat across report-on-change polls.
- **Fresher forecast, delivery qualification, rolling physics & Loop B modulation slew (`Python + C++ + Mission Control`):**
  - Shortens `MoistureForecast` initial data-collection readiness gate from `300 s` (`5 min`) to `60 s` (`1 min`, `MINIMUM_SECONDS = 60`), keeping the `30-min` rolling history window for full-horizon moisture accounting.
  - Shortens `DeliveryObserver` (`hapsic_controller.py`) and native C++ `hapsic_diagnostics::Observer` (`components/hapsic_diagnostics/observer.h`) qualification and delivery scoring windows from `300 s` (`5 min`) to `120 s` (`2 min`, matching the physical `3`-report minimum at Zehnder's `60 s` CAN `request_interval`) under bumped storage contract `"delivery-si-2"`.
  - Shortens the rolling physics smoothing window (`PHYSICS_ROLLING_TICKS`) from `60` ticks (`5 min`) to `24` ticks (`2 min`) and publishes `io.expected_steam_lbs_hr` in telemetry.
  - Speeds up Loop B modulation slew below `74%` duct RH from `60 s` to `45 s` per `+0.5 V` step (`UP_SLEW_TICKS = 9`) and downward trim from `30 s` to `20 s` per `-0.5 V` step (`DOWN_SLEW_TICKS = 4`), while keeping `NEAR_CEILING_UP_SLEW_TICKS = 36` (`180 s` in `[74.0%, 76.5%)` RH) and `CEILING_HOLD_UP_RH = 76.5%` so `2 V`-wide boiler-curve bins still satisfy the `300 s` steady-state learning settle gate.
  - Updates `dashboards/mission-control.yaml` readiness and qualification copy to match the new `1-minute` forecast countdown and `2-minute` stable-delivery window.

## [v2.19.1] — 2026-12-24

### Codebase audit & Python/ESPHome parity fixes: continuous duty-curve interpolation, Loop B unit/anti-windup parity, clock-step resilience & consumer contracts

- **Piecewise-linear `_expected_steam_at_voltage` & post-`0 V` warm-reheat / low-capacity duty protection (Python + C++):** Replaces flat 2 V-wide bin lookup in `_expected_steam_at_voltage` / `expected_steam_at_voltage` with continuous piecewise-linear interpolation across `(3.5 V, 5.0 V, 7.0 V, 9.0 V)` anchors (scaling `> 9.0 V` proportionally up to `9.5 V` capped by `max_cap`), eliminating false `0.73–0.84` duty discounts on legitimate `78%` duct-RH step-downs (`5.5 V → 4.0 V`, `9.5 V → 8.0 V`). Adds a `180 s` post-`0 V` reheat settle window (after `>= 60 s` / `12` ticks at `0 V`) and skips duty samples when `theo_grains <= 100` so neither warm restarts nor low-capacity configurations push false `0.0` ratios.
- **C++ FSM, Batch Sequencer & Loop B mathematical parity (`components/hapsic/`):** Clears `stasis_active_`, `stasis_timer_sec_`, `upward_rate_ticks_`, and `downward_rate_ticks_` outside active steaming states and on `trigger_fault()` / `reset_control_state()`; advances `zero_volt_ticks_` outside active steaming states so `boil_achieved_` expires cleanly after 15 minutes (`>= 180` ticks) or immediately on `FAULT`/`MAINTENANCE_LOCKOUT`; matches Python `ACTIVE_CRUISE → STANDBY` / `HYGIENIC_PURGE` transition priority (`room_deficit <= 0` independent of `turbo_lockout_ticks_`, coasting `< 0.5°F` only at `0 V`). Fixes C++ `9.5 V` positive `integrator_b_` anti-windup freeze via unclamped `raw_ideal_voltage`, `900 s` stasis duration and `1.0 °F/min` (`1.0/1.8 °C/min`) shatter derivative threshold, post-read 13-sample (`60 s`) `duct_dp_history_`, `4.44°C` (`40.0°F`) default `target_duct_dp_`, `kp_b_number_` / `ki_b_number_` wiring with `°F`-scaled Loop B error and `dt_factor`, and `0.2°F` (`0.2/1.8°C`) economy useful-demand threshold.
- **`HYGIENIC_PURGE → STANDBY` owned-`High` fan-handback race (Python + C++):** Retains `fan_optimizer_owned_high` across transient `"Boost"` / blower spin-down flow imbalance (up to 12 retry ticks = `60 s`, releasing immediately on permanent `"Auto"`/`"Away"` modes) and defers `auto_ventilation` re-enable until `High → Medium` handback completes.
- **Clock-step & `49.7`-day uptime resilience (Python + C++):** Clamps backward wall-clock steps (`dt <= 0`) to `5.0 s` without wiping the 2-hour adaptive leakage window or persisted partial checkpoint, uses `time.monotonic()` for Deadman Watchdog so forward NTP jumps never false-trip `FAULT`, and uses 64-bit `esp_timer_get_time()` for C++ `structure_velocity_` across 32-bit `millis()` wraparound.
- **Wind-modulated `denom_gwf` guard, pinned telemetry & warm-canister boot latch (Python + C++):** Requires `(int_gwf / window_h) >= ADAPTIVE_LEAKAGE_MIN_GRAD * WIND_FACTOR_MIN` to reject frontal sign-flip windows, reports `leakage_wind_factor = 1.0` and protects pinned `natural_infiltration_cfm` from NVS overwrite when leakage is pinned, and latches warm-canister state (`boil_achieved = True`, `ever_fired = True`) on the first valid post-boot sensor read when `_duct_is_already_steaming()` holds (skipping the cold-slug startup plume screen on warm restarts so cold-supply reloads resume cleanly at `3.5 V` without a spurious 5-minute `ASCT_LOCKOUT`).
- **ESPHome YAML bindings, single-writer MQTT topic isolation, C++ diagnostics/display/telemetry & HA consumer contracts:** Separates non-`DESK_MODE` C++ MQTT telemetry onto `hapsic-plc/telemetry/state` (`topic_prefix: hapsic-plc` in `stamplc.yaml`) so `°C` firmware packets never collide with Python AppDaemon `°F` telemetry on `hapsic/telemetry/state`; adds missing `°F → °C` filters on `room_avg_temp_ha` / `extract_air_temp_ha`, PDO `294` `supply_air_humidity` + `supply_air_temp_ha` + `weather.kama` `wind_speed` bindings in `stamplc.yaml` & `stamplc_desk.yaml`; nests C++ `forecast` inside `qualification` in `components/hapsic_diagnostics/`; fixes C++ `loop_a_error`, `loop_b_error`, `update_display()` cursor layout, and `legacy_telemetry_json()` parity keys; hardens `packages/hapsic_sensors.yaml` (`default_entity_id`, `expire_after: 60`, null-safe `is number` / `default({})` guards), `dashboards/mission-control.yaml` (`"Unsafe Economizer Bypass"`, valid Mushroom template cards, clean subtitle/eco-target/infiltration balance with `override_state: true`, unclipped velocity axis), and notification blueprints (`hapsic_daily_digest.yaml`, `hapsic_critical_alerts.yaml`).

## [v2.19.0] — 2026-12-24

### Wind-modulated envelope leakage, voltage-normalized canister duty cycle, 60-min OLS velocity & equilibrium approach ETA (Python + ESPHome parity)

- **Sherman-Grimsrud wind & stack modulation (`_calc_wind_leakage_factor` / `calc_wind_leakage_factor`, Python + C++):** Modulates adaptive calm-reference envelope leakage instantaneously using ASHRAE 2-story Shelter Class 3 coefficients (`C_s = 0.0299`, `C_w = 0.0086`, clamped `[0.55, 2.50]`, rejecting corrupt/unavailable/unrecognized-unit wind readings and >150 mph spikes; `M = 1.0` when wind sensor is absent or leakage is pinned). Adaptive 2-hour calibration now integrates `∫ ρ(W_room - W_out)·M(t) dt` directly so windy frontal passages remain completely unbiased and never inflate the calm baseline. Optional `wind_speed_sensor` wired in ESPHome (`components/hapsic/__init__.py`) and matching `leakage_base_m3_h`, `leakage_wind_factor`, `wind_speed_mph`, and `effective_duty_factor` telemetry emitted in both Python and C++.
- **Voltage-normalized observed canister duty cycle (`_update_observed_duty_factor` / `update_observed_duty_factor`, Python + C++):** Tracks the rolling 60-minute ratio of live measured steam against expected steady-state delivery at the current commanded voltage (`_expected_steam_at_voltage` via learned boiler curve / effective max capacity) during active `NORMAL` cruising below the human target (`target_room_dp - 0.5°F`). Discounts `max_achievable_dp` cleanly into `[0.65, 0.90]` when periodic canister refill dips reduce sustained output, without double-discounting legitimate 78% duct-RH voltage step-downs, poisoning during `DUCT_HOLD`, or latching under `eco_target_active`, `FAULT`, or 15-min `STANDBY`.
- **Timestamped 60-minute OLS `structure_velocity` (Python + C++):** Replaces the noisy 15-minute two-point endpoint difference `(room_dp - dp_15m_ago) * 4` (which amplified refill ripples and startup transients) with a timestamped 60-minute ordinary least-squares regression slope (`°F/hr` Python, `°C/hr` C++, returning `0.0` until `>= 15` samples and `>= 14 min` true span, immune to outage gaps).
- **Equilibrium approach ETA (`MoistureForecast.solve` & `components/hapsic_diagnostics/forecast.h`):** When `status` is `above_estimate`, `unreachable`, or `uncertain` with `delivery_kg_h <= required_kg_h`, adds `target_shortfall_kg_h`, `approach_eta_h` (dual-store time to reach 85% of the remaining climb toward `limit_c` when net gaining `> 0.02 kg/h`), and `approach_dp_c` so operators see exact climb time toward the achievable ceiling even when the human goal is above current capacity.

## [v2.18.3] — 2026-12-24

### Restart-resilient warm resume & ignition fan-downshift guard (Python + ESPHome parity)

- **Warm-canister reload detection (`_duct_is_already_steaming` / `duct_is_already_steaming`, Python + C++):** When a fresh reload (`ever_fired == False`, `boil_achieved == False`, `prev_voltage == 0.0`) sees `>= 1.0 lb/h` of live steam already in the duct at `>= 45%` RH (and not on synthetic fallback duct temperature), HAPSIC skips the cold `9.5 V` Phase 1 preheat blast and resumes gently at `3.5 V` min-fire (`boil_achieved = True`, bumpless PID seed), priming the 30-minute boiler-curve step-down settle gate so transient reload flow never poisons `boiler_curve[0]`. If Safety Ceiling or Startup Screen clamps `next_voltage < 3.5 V`, boil state rolls back cleanly so a wet reload never causes a spurious 5-minute `ASCT_LOCKOUT`.
- **Ignition & rising-plume fan-downshift guard (`HOLD_MED_FOR_IGNITION` / `HOLD_MED_RISING_PLUME`, Python + C++):** Blocks `Medium → Low` (and caps `High → Medium`) fan downshifts while `stasis_active`, during a `120s` (`24`-tick) post-shatter / warm-restart settle window (rebased across `STANDBY → ACTIVE_CRUISE`), or whenever firing (`>= 3.5 V`) with a rising duct plume (`dDP/dt >= 1.0 °F/min` = `0.556 °C/min`), preventing HA/AppDaemon reloads from shrinking airflow into a hot canister and triggering `9.5 V → 3.5 V → 0.0 V` bounces.

## [v2.18.2] — 2026-12-24

### Fix eco-target positive-feedback dryout spiral, exogenous coupled-ERV feasibility & opt-in eco shedding (Python + ESPHome parity)

- **Eliminate circular `supply_w` positive feedback in `max_achievable_dp` (Python + C++):** Solve steady-state equilibrium directly from exogenous `outdoor_w` using live ERV latent recovery effectiveness `eta_l = clamp((supply_w - outdoor_w) / (room_w - outdoor_w), 0.35, 0.70)` when `(room_w - outdoor_w) > 1.5 g/kg` (else `0.55`), with exact closed-form solutions for both boiler-limited (`eff_loss_factor = vent_mass_factor * (1 - eta_l) + infil_mass_factor`) and 78%-RH duct-limited (`duct_denom = vent_mass_factor * (1 - (1 - D) * eta_l) + infil_mass_factor`) ceilings. `max_achievable_dp` is now mathematically invariant to `room_w` drifting during `STANDBY`, eliminating the runaway positive-feedback loop where drying air pulled `supply_w`, `max_achievable_dp`, and `effective_target_dp` downward together.
- **Remove double-discounting (`SUSTAINED_DUTY_FACTOR = 0.90`, `ECO_TARGET_MARGIN_F = 0.0`):** Replace the overly pessimistic stacked haircut (`0.85` duty factor plus `-1.0°F` eco margin) with a realistic ~10% canister refill/drain duty factor (`0.90`) and zero redundant eco margin.
- **Hard anti-dryout guardrail & safe opt-in default (`eco_auto_target_enabled = False`, Python + C++):** Default automatic eco target shedding to `False` (advisory-only unless explicitly opted in) so infeasible conditions never silently override the human's setpoint. When explicitly enabled (`eco_auto_target_enabled: true`), enforce an anti-dryout floor (`effective_target_dp >= min(target_room_dp, room_dp + 1.1°F)`, bypassing downward step hysteresis on upward room humidity bumps) so eco shedding never forces `ACTIVE_CRUISE → STANDBY` lockout (`0.0 V`) while the human's goal is unmet, and freeze `integrator_a` whenever the anti-dryout floor holds `effective_target_dp` above `max_achievable_dp`.

## [v2.18.1] — 2026-12-24

### Sustained canister duty-cycle feasibility ceiling & eco-target-aware moisture forecast (Python + ESPHome parity)

- **Realistic sustained duty-cycle factor (`SUSTAINED_DUTY_FACTOR = 0.85`, Python + C++):** Discounts peak `min(boiler_max, duct_cap_78)` delivery by `15%` inside `max_achievable_dp` to account for periodic Aprilaire 801 electrode canister drain/refill dead-time and `78%` duct-RH protection pauses, preventing `effective_target_dp` from landing above what the humidifier can sustain over a rolling window.
- **Eco-target-aware `MoistureForecast` (`DeliveryObserver._observe`):** When `eco_target_active` is `True`, computes `eta_h`, `required_kg_h`, and `status` against `effective_target` while still publishing `target_mode` (`"eco"` / `"goal"`), `target_dp_f`, `goal_dp_f`, and `goal_required_kg_h`. Preserves the full rolling moisture balance (`delivery_kg_h`, `loss_kg_h`, `required_kg_h`, `net_kg_h`, `limit_c`) even when `status == "reached"` so the Mission Control moisture table never blanks out while holding an eco target.
- **Mission Control `"Time to target"` card (`dashboards/mission-control.yaml`):** Displays explicit eco-target headings (`Eco target reached (X°F) · Holding below Y°F goal`, `About ... · to X°F eco target`) and shows both `Needed at eco target (X°F)` and `Needed at goal (Y°F)` alongside `Margin vs eco target`.

## [v2.18.0] — 2026-12-24

### Transient economic target shedding with automatic revert & 200 m³/h adaptive leakage ceiling (Python + ESPHome parity)

- **Transient economic target adjustment (`_update_eco_target` / `update_eco_target`, Python + C++):** When the human's desired dew point (`input_number.target_dew_point`) remains infeasible for 5 minutes (`60` ticks), HAPSIC smoothly sheds its active `effective_target_dp` to `max(35.0°F, max_achievable_dp - 1.0°F)` with `0.5°F` step hysteresis — without ever mutating the human's goal — so the controller coasts cleanly instead of hammering the 78% duct RH ceiling or wasting resistive steam during cold supply / windy infiltration events.
- **Automatic revert & safety guardrails:** Once conditions recover and the human goal remains feasible for 5 minutes (`60` ticks), HAPSIC automatically restores `effective_target_dp = target_room_dp` and publishes `eco_target_last_transition = "REVERTED"` (plus `eco_target_prev_dp`). `HYGIENIC_PURGE` always evaluates against the human's desired goal (never a shed eco target), so dropping the eco target below current room DP coasts gently to `STANDBY` and never purges moisture the user wants.
- **Cause attribution & MQTT telemetry:** Publishes `effective_target`, `eco_target_active`, `eco_target_delta_f`, `eco_target_reason` (`COLD_SUPPLY_AND_INFILTRATION`, `COLD_SUPPLY_DUCT_CAP`, `HIGH_INFILTRATION`, `BOILER_CAPACITY`, or `NONE`), `eco_target_last_transition` (`REDUCED`, `REVERTED`, `DISABLED`, `NONE`), and `eco_target_prev_dp`.
- **Raise adaptive envelope leakage ceiling to `200.0 m³/h`:** Raised `ADAPTIVE_LEAKAGE_MAX_M3H` (`140 → 200.0 m³/h`) and `ADAPTIVE_LEAKAGE_WIN_CLIP_HI` (`200 → 260.0 m³/h`) across Python and C++ to match the house's HERS blower-door envelope (`2.21 ACH50`, `75.7 in² ELA`) during windy winter nights.

## [v2.17.1] — 2026-12-24

### Fix refill-rebound voltage sawtooth, duct-capped feasibility horizon & adaptive leakage persistence (Python + ESPHome parity)

- **Eliminate post-refill `3.5 V` voltage sawtooth (`execute_loop_b`, Python + C++):** In boiled cruise below the `76%` RH predictive taper knee, skip the 15-second linear slope extrapolation (`projected_rh`) so rapid post-refill rebounds from `55–68%` RH back toward steady cruise no longer falsely project `84–85%` RH and slam voltage down to `3.5 V` every ~15 minutes. Full 15-second predictive projection remains active during cold-start stasis (at any RH) and whenever `raw_duct_rh >= 76%` in boiled cruise.
- **Duct-capped `max_achievable_dp` ("Model limit", Python + C++):** Bound the delivery term in `max_achievable_dp` by `min(boiler_max, duct_cap_78)` (using `max(duct_ema_t, supply_t + 1.5°F)` at `78%` RH) so `sensor.hapsic_max_achievable_dp` reflects physically absorbable delivery at current airflow and duct temperature rather than uncapped `boiler_curve[3]`.
- **Faster cold-start adaptive leakage convergence & restart survival:** Use adaptive cold-start gain `max(window_h / 72h, 1 / (windows + 4))` (Python + C++) so envelope leakage converges within ~8 hours instead of 50+ hours while handing off smoothly to the `72h` steady-state EMA; in Python AppDaemon, checkpoint partial 2-hour leakage accumulators every 10 minutes (`envelope-leakage-v1.json`) and resume across short restarts (`≤ 15 min`), while clearing partial state on `FAULT` or invalid sensor resets.

## [v2.17.0] — 2026-12-24

### Refill-dip freeze, near-ceiling upward slew & cruise anti-windup (Python + ESPHome parity)

- **Canister refill-dip detector & freeze (`REFILL_DIP_STEP_RH = 4%`, `REFILL_DIP_DROP_RH = 6%`, hard-bounded `120s` max):** Detects cold tap-water fill quenches during boiled cruise and freezes upward voltage slew and `integrator_b` so Loop B no longer chases a 45-second refill dip up to `7.0–7.5 V` while the fill solenoid is open (eliminating 10-minute post-refill `82%+` RH overshoots). Releases early as soon as RH rebounds within `2%` of pre-refill peak, re-anchors cleanly after `120s` max on sustained dry shifts (never re-latching), and resets cleanly on deliberate downshifts or fan speed switches.
- **Near-ceiling upward slew (`≥ 74%` RH while boiled):** Slows upward voltage slew from `60s` (`12` ticks) to `180s` (`36` ticks) per `+0.5 V` step when already cruising near the `78%` RH cap, while preserving `60s` climb below `74%` and `30s` downward slew.
- **Cruise `78%`-RH anti-windup cap:** Bounds `integrator_b` near `max(prev_voltage, v_ff) + 0.5 V` when cruising at `≥ 74%` RH under the `78%` cap so carried-over integrator windup never drives excess upward steps before a refill, while preserving full authority for aged canisters needing higher voltage.
- Implemented identically in Python (`HapsicController`) and ESPHome C++ (`components/hapsic/hapsic.cpp`) with unit, integration/live-replay, native C++ parity, and mutation tests.

## [v2.16.1] — 2026-12-23

### Doubt-review hardening for owned-High ramp handback & downshift RH guard (Python + ESPHome parity)

- Ensure `_release_owned_high()` / `release_owned_high()` still commands `"Medium"` handback if `STANDBY`, `BYPASS_OPEN`, or `FAULT` occurs during the 60-second blower-ramp / HA-poll grace window right after escalating to `High` (before the sensor or CAN flow crosses `420 m³/h`), preventing the ERV from ever being stranded on `High` after an abrupt exit.
- Use `effective_rh = max(duct_rh, raw_duct_rh)` on the `68%` downshift steam pre-cap for consistency with all other duct RH guards.

## [v2.16.0] — 2026-12-23

### Year-round 3-speed net-moisture fan optimizer, steady-state boiler curve gate & soft-start ignition (Python + ESPHome parity)

- Extend the mass-balance fan optimizer across **`Low (290)` ↔ `Medium (355)` ↔ `High (547 m³/h)`** (`fan_high_m3h` & `fan_high_enabled` configurable) while keeping Zehnder's full `547 m³/h` `High` preset intact for summer night-flush cooling and bathroom/cooking Boost. Escalates to `High` only in deeply duct-RH-limited cold regimes where `High` strictly beats lower speeds by `> 0.15 lb/h`, and automatically skips `High` whenever it overshoots the boiler-limited knee.
- Add **year-round clean ownership & handback** (`fan_optimizer_owned_high`): HAPSIC never overrides an external manual `High` or active Boost/Purge/Turbo, preserves ownership through a 60-second blower ramp/HA poll grace window, and cleanly restores `Medium` BEFORE re-enabling auto ventilation whenever leaving `ACTIVE_CRUISE` (`STANDBY`, `BYPASS_OPEN`, `FAULT`, `DRYING` recovery, or disabled). Also adds `HOLD_HIGH_RH` (≥ 78% RH downshift hold) and `MED_EARLY_BRAKE` immediate rescue.
- Add a **steady-state `boiler_curve` settling gate** (`5 min` ramp-up settle after OFF/stasis or upward bin step; `30 min` electrode boil-down settle after any downward bin step, with remaining-settle carry-over across mid-boil-down bounces) so post-`9.5 V` canister boil-downs never poison `3.5–4 V` and cold ramp-ups never drag down `8–10 V`.
- Add **soft-start Phase 1/2 ignition voltage** (`[4.5, 9.5] V`, capped to warmed-duct 78%-RH capacity) so cold starts on cool/tight ducts avoid overfilling the electrode canister to 100% water level while preserving full `9.5 V` overdrive whenever duct headroom allows.
- Expose `net_high_lb_h` and `owned_high` in telemetry and `MoistureForecast` payload; verified identically across Python and ESPHome C++ with 581 pytest tests, 20 native C++ parity cases, 4/4 mutation checks, and a 998-hour real-winter replay (`+3.6 lb/day` avg net gain, `0` unsafe Low selections, `2.5` switches/day).

## [v2.15.2] — 2026-12-23

### Comprehensive Low-speed minimum-fire & anti-brake protection (Python + ESPHome parity)

- Prevent `Medium → Low (290 m³/h)` → 80% early brake sawtooth cycling when cool/moist incoming air cannot continuously absorb the boiler's real `3.5 V` minimum firing output (`boiler_curve[0]`, or `0.35 × MAX_CAPACITY` fallback) at `≤ 78%` duct RH (`LOW_MIN_FIRE_CHOKED` with `0.15 lb/h` hysteresis).
- Proactively rescue `Low → Medium` immediately (`LOW_MIN_FIRE_RESCUE`) if incoming air cools while already steaming on `Low` and duct RH reaches `≥ 76%`, avoiding an avoidable 5-minute brake shutdown.
- Block `Medium → Low` downshifts whenever even `Medium` is already at `≥ 78%` duct RH (`HOLD_MED_HIGH_RH`), or when live measured steam at `3.5 V` already exceeds `Low`'s 78%-RH capacity (`HOLD_MED_LIVE_LOAD`, catching post-refill surges even before `boiler_curve[0]` updates).
- Add a 60-minute `Low` cooldown lockout (`LOW_BRAKE_COOLDOWN`, 720 ticks) after any real `LOW_EARLY_BRAKE` escalation so the optimizer never retries `Low` 15 minutes later under identical conditions.
- Implemented identically in both Python (`HapsicController`) and ESPHome C++ (`components/hapsic/hapsic.cpp`) with full unit, native C++ parity, and 353-hour real-winter simulated verification.

## [v2.15.1] — 2026-12-23

### Live delivery visibility & updated Calibration and Model Details view

- Expose `current_delivery_kg_h`, `paused_seconds`, `leakage_windows`, and `fan_optimizer` summary inside `MoistureForecast.observe()` (leaving `MoistureForecast.solve()` and C++ `forecast.h` 100% unchanged).
- Add a **Live delivery now** row and paused-time callout (e.g., `incl. 4.5m paused`) to Mission Control **Time to target** and **Mass Balance Tracker** cards so post-pause ramp-ups are immediately distinguishable from low steam output.
- Refresh the **Calibration and model details** subview with the live adaptive envelope leakage model, Low/Medium fan optimizer state, updated `3.5–4V` boiler curve band label, and unified rolling/live mass balance.

## [v2.15.0] — 2026-12-23

### Dynamic self-calibrating envelope leakage, unified moisture balance & faster CI

- Add a self-calibrating 2-hour mass-balance envelope leakage estimator (`[20, 140] m³/h`, 72-hour weighted numerator/denominator EMA initialized from the `51 m³/h` / `30 CFM` winter prior, gated to active steaming `≥ 0.30 kg/h` and indoor–outdoor moisture gradients `≥ 8.4 gr/lb`, with per-window outlier clipping `[0, 200] m³/h` and zero phantom preheat steam during cold-start stasis) across **both** Python (`HapsicController`, persisted via `DiagnosticStore`) and ESPHome C++ firmware (`components/hapsic/hapsic.cpp`, persisted via dedicated `HapsicLeakageV1` NVS record). Verified over 352.8 real winter hours (`-0.01°F` 4h forecast bias, `< 0.01 m³/h` max Python vs C++ parity error across 254,006 ticks). Manual `natural_infiltration_cfm` overrides remain respected.
- Wire `MoistureForecast.observe()` to dynamically adopt live `physics.leakage_m3_h` and `physics.leakage_source` from control telemetry (unless pinned in config), and expose exact additive `erv_loss_kg_h` + `leak_loss_kg_h` breakdowns (including live air-exchange demand during the 5-minute post-shift collection window).
- Publish 5-minute rolling smoothed physics telemetry (`flux_net_avg`, `loss_vent_avg`, `loss_infil_avg`, `effective_steam_avg`, `leakage_m3_h`, `leakage_source`, `leakage_windows`) alongside instantaneous parity fields (and matching `loss_infil`, `effective_steam_lbs_hr`, `leakage_m3_h`, `leakage_windows` in C++).
- Upgrade Mission Control **Time to target** and **Mass Balance Tracker** cards so both display the exact same rolling measured delivery, ERV exhaust loss, dynamic envelope leakage (`XX m³/h · adaptive/prior`), net moisture rate, and target margin — with a live countdown during 5-minute collection windows and zero refill-dip flicker.
- Optimize GitHub CI speed & reliability: enable `ccache` (including `/usr/lib/ccache` PATH wrapper) for `--native` (`tests_scenarios.yaml` and native pytest compiles), keep single-image serial builds inside each 3 GB / 384-PID Halo container to prevent `cmake` deadlocks, and tighten firmware job timeout from 90 min to 15 min.

## [v2.14.0] — 2026-12-23

### Calibrated ETA forecast, net moisture flux, and dashboard clarity

- Calibrate default natural building infiltration (`MoistureForecast.DEFAULTS["leakage_m3_h"]` and controller `natural_infiltration_cfm`) from uncalibrated `138 m³/h` (`81.2 CFM`) to empirically fitted `51 m³/h` (`30.0 CFM`) from 353 hours of winter mass-balance data (configurable via `apps.yaml`), fixing pessimistic Model Limit (`48°F`) and permanent "Above the current estimate" ETA stalls.
- Compute `physics.flux_net` (`calc_flux` / `net_flux_` in Python and C++ parity) from live measured duct steam delivery (or trained boiler curve bin) minus ERV ventilation and calibrated envelope leakage, instead of linear `V/10 × nameplate` which under-reported 3.5 V steam and falsely marked active charging as `DRAINING`.
- Publish additive `physics.loss_infil` and `physics.effective_steam_lbs_hr` in `hapsic/telemetry/state`.
- Enhance the Mission Control **Time to target** card to display **Net moisture (`+X.XX lb/h`, gaining/losing)** and **Margin vs target (`+X.XX lb/h`, will reach target / short of target)** directly beneath the ETA countdown.

## [v2.13.2] — 2026-12-23

### Fan optimizer & startup-plume coordination (Python + ESPHome parity)

- Prevent Low (`290 m³/h`) startup deadlock when the adaptive startup plume screen or 80% early brake stops a restart: `_run_fan_optimizer()` now immediately escalates `Low → Medium (355 m³/h)` (bypassing the 15-minute dwell) and holds `Medium` while OFF whenever `Low` would saturate on strike.
- Lower the `Medium → Low` downshift voltage pre-cap threshold from `76%` to `68%` duct RH (`3.5 V`) so an already-boiled, warmed duct transitions cleanly onto `Low (290 m³/h)` without triggering an early brake.
- Keep the `3.5 V` minimum firing floor after live 151-second hardware qualification at `2.51 V` (`brightness=64/255`) confirmed zero steam delivery (`+0.00%` RH) on the installed Aprilaire 801.

## [v2.13.1] — 2026-12-23

### Bug fix

- Fix `HapsicController._run_fan_optimizer()` checking `self.bypass_pct` instead of `self.bypass_state`, which caused the Python fan optimizer to report `BYPASS_OPEN` and stand down on every live tick. (C++ firmware already used `this->bypass_pct_`.)

## [v2.13.0] — 2026-12-23

### Built-in Low / Medium mass-balance fan optimizer (Python + ESPHome parity)

- Add a built-in Low (`290 m³/h`) ↔ Medium (`355 m³/h`) mass-balance fan optimizer directly inside `HapsicController` (replacing the removed log-only shadow apps).
- Evaluates net house moisture (`absorbable 78%-RH steam − ERV exhaust moisture loss`) using live pre-steam air, room/outdoor moisture, and learned boiler capacity; drops to `Low` when incoming air is warm/dry enough to avoid unnecessary exhaust loss, and steps to `Medium` when `Low` is duct-choked (with `0.15 lb/h` hysteresis and a 15-minute minimum dwell).
- Never escalates to `High` (`555 m³/h`) for humidification; stands down immediately during Boost, Bathroom Switch, Away, High, Auto, unbalanced flow, open bypass, occupancy boosts, non-cruise states, or active duct recovery. Caps steam to `3.5 V` on a Medium → Low downshift when duct RH is already `≥ 76%`.
- Native C++ firmware implements identical mass-balance math directly from local CAN-bus Zehnder PDOs (zero Home Assistant dependency) with a `set_fan_speed_callback(...)` hook for standalone CAN actuation.
- Publishes additive `fan_optimizer` fields (`enabled`, `recommended`, `net_low_lb_h`, `net_medium_lb_h`, `reason`) in `hapsic/telemetry/state`.

### Developer tooling & CI

- Accelerate local presubmit (`run_presubmit.sh` / pre-push hook) from ~7–9 min to ~45 s by running independent validation groups (`pytest`, `scenarios`, `desk`, `production`) in parallel, reusing incremental ESPHome build trees locally while still discarding stale `firmware.*` binaries before every compile, and caching the native ASAN/UBSAN adapter binary once per `pytest` session (`CI=true` and `--clean` preserve full `esphome clean` rebuilds).

### AppDaemon upgrade

- Ensure your Zehnder ComfoAir Q `Medium` fan preset is tuned to ~`355 m³/h` (with `Low` at ~`290 m³/h`).
- Copy `apps/hapsic-controller/hapsic_controller.py` to `/homeassistant/appdaemon/apps/hapsic/hapsic_controller.py` and restart AppDaemon.
- Set `fan_optimizer: false` in `apps.yaml` at any time to revert to manual fan speed without changing steam control.
- Release scope is AppDaemon. Keep physical PLC steam output disabled pending hardware qualification.

## [v2.12.0] — 2026-12-23

### Adaptive anti-cycling & duct recovery (Python + ESPHome parity)

- Fix a live 10-second short-cycling bug in Loop B where Phase 1 cold-start strikes bypassed the 5-minute anti-short-cycle lockout whenever `boil_achieved` remained false after humidity-ceiling curtailment; enforce the 5-minute lockout on all restarts after prior firing and mark `boil_achieved` when an active strike is curtailed at or above 3.5 V.
- Add a 78% warmed-duct RH target cap during normal boiled cruise, 15-second predictive RH voltage taper with `integrator_b` rebasing, and an 80% early brake at minimum fire when risk reaches 88%.
- Add an adaptive startup plume saturation screen anchored to learned bin-0 boiler capacity (starting at `max(4.0, 1.4 × bin0)` lb/h instead of a hardcoded `5.25 lb/h` constant), stepping up `+0.5 lb/h` (to 5.25) on early wet aborts and relaxing `-0.25 lb/h` after 5-minute clean runs.
- Anchor the first learned boiler curve band at 3.5 V across Python, C++ firmware, and Mission Control (`3.5-4V` label for v2 records, with mapping guards).
- Fix a rapid-restart bug in `MINIMUM_FIRE` across both Python and C++ firmware: when a firing minimum-fire trial stops due to demand loss, interlock, stale input, or an invalid ceiling, recovery now re-enters `DRYING` (300 s cooldown plus fresh 60 s < 80% RH qualification) instead of leaving `MINIMUM_FIRE` open for an immediate next-tick restart.
- Move the ESPHome fallback AP password from tracked YAML literals to `!secret fallback_ap_password` and ignore private local `.codex-attachments/` and `tasks/` directories in `.gitignore`.

### AppDaemon upgrade

- Back up the installed app (`/homeassistant/appdaemon/apps/hapsic/hapsic_controller.py`), settings, and checkpoints before updating.
- If the standalone `hapsic_reported_cycles` observer is installed in `/homeassistant/appdaemon/apps/`, detach its YAML before upgrading (or expect its v2.11.0 `dispatch_timing` hook to report `unsupported`).
- Copy `apps/hapsic-controller/hapsic_controller.py` into the active AppDaemon app path, update `dashboards/mission-control.yaml` if desired, and restart AppDaemon.
- Release scope is AppDaemon. Keep physical PLC steam output disabled pending hardware qualification.

## [v2.11.0] — 2026-12-17

### Mission Control

- Restore time to the requested dew point. The new card shows recent steam delivery, current air exchange loss, delivery needed at target and the modeled equilibrium. It shows how gradual moisture uptake affects the provisional ETA and withholds the countdown during recovery or data loss.
- Include elapsed downtime in the delivery average. Reserve “unreachable under current conditions” for a target beyond the supported upper bound at sustained maximum command. See [assumptions and validation](docs/forecast-validation.md).
- Accept the two recovery states in delivery diagnostics. Report `UNCONFIRMED` when a guarded restart leaves steam commanded without an ignition indication. This status cannot qualify boiler learning.

### AppDaemon upgrade

- This release includes the same-airflow guarded retry and safety fixes described under v2.10.0 below. The forecast is advisory. Existing ventilation commands, startup behavior and duct humidity limits are unchanged by the forecast.
- Back up the installed app, settings and checkpoints. Verify the [live RH sampler](README.md#installation), update the module and restart AppDaemon. Preserve local calibration settings. Install the [diagnostic sensors](packages/hapsic_diagnostics.yaml) and [dashboard](dashboards/mission-control.yaml) separately where needed.
- Release scope is AppDaemon. The native calculation is for comparison. No physical firmware qualification is claimed. Keep PLC steam output disabled pending the required hardware tests.

## [v2.10.0] — 2026-12-16

### Autonomous duct recovery

- A failed minimum-fire trial can now recover with the fan at Medium. After ten minutes and fresh dry readings, retry at 3.5 V. Stop this retry at 80% duct RH. A further hard trip extends the wait to 30 minutes.
- Keep the 88% high limit and five-minute drying minimum. Allow a return to normal modulation after five continuous minutes of dry minimum fire at unchanged airflow. See [recovery rules](docs/duct-recovery.md).
- Expose `DUCT_HOLD` and `DUCT_LIMITED` in the main status. MQTT preserves the underlying control mode in `fsm.mode` and reports the reason and remaining seconds in `recovery`. Steaming time counts positive commands only.

### Controller and diagnostics

- Request shutdown before startup dependencies and fault handling. Retain startup retries and inhibit operation on unsafe flow, invalid humidity, capacity or configured firmware gains.
- Keep Home Assistant sensor reads separate from the diagnostic MQTT namespace. Existing calibration and clock verification settings still apply.
- Align nominal capacity examples and simulations with 4.61 lb/h. A valid configured capacity is required for operation.
- Combine the safety regression suite, pinned builds and native replay with the [voltage envelope study](docs/voltage-envelope-study.md). The experimental receipt tracker requires a qualified transport and remains outside the installed HA light-service path.

### Upgrade

Back up the active AppDaemon folder, update the controller module and restart AppDaemon. Keep the existing recovery checkpoint. Copy the optional dashboard and package updates separately. Physical PLC steam control still requires BAPI scaling and high-limit qualification.

## [v2.9.0] — 2026-12-07

### Duct high-humidity recovery

- An 88% post-steam RH trip now holds the actuator at zero for at least five minutes. Resumption requires a full minute below 80% and starts at a maximum of 3.5 V.
- A failed minimum-fire trial holds steam off at that airflow across restarts. A sustained 15% increase in measured supply flow permits another guarded trial.
- MQTT telemetry includes the recovery state, reason, reference flow, remaining hold time, applied recovery cap, and an observation-only airflow reduction candidate. See [replay and commissioning](docs/duct-recovery.md).

### Installation and verification

- Install [the HA sampling package](packages/hapsic_rh_sampling.yaml) and configure its endpoint before restarting AppDaemon. [Installation instructions](README.md#installation)
- HA desk verification on Core 2026.12.0 covered stable inputs, disconnect, and reconnection. The on-site virtual actuator reached 3.5 V after 300 seconds, held 0 V for a 40-second sampling outage, and resumed at 3.5 V after a fresh reading.
- This release is qualified for the AppDaemon controller. Keep physical PLC steam control disabled until its BAPI voltage conversion and high-limit trip pass a known-voltage test. The separate Zehnder gateway update requires its own deployment.

## [v2.8.2] — 2026-12-03

### Fixed
- Retry AppDaemon startup safety commands when Home Assistant services are
  temporarily unavailable. Request humidifier shutdown first and wait for all
  three service calls to return before starting the control loop.
- Keep populated boiler curves within narrow Mission Control cards: use one
  commanded-voltage band per row and remove the oversized decorative text bars.
  Capacity, actual training counts and legacy-record compatibility are preserved.

### Deployment Notes
Restart AppDaemon after updating HAPSIC to load the startup fix. Update the
manually installed Mission Control dashboard YAML to apply the layout fix.
HACS updates the controller package. The dashboard YAML is installed separately.

## [v2.8.1] — 2026-10-17

### Fixed
- Preserve Markdown row breaks so Mission Control renders the learned boiler curve
  as a table, and explain when empty bins have not yet trained.
- Replace unexplained unknown diagnostic values with commissioning, disconnected,
  provisional and stale states. Preserve real zero and above-100% results.

### Deployment Notes
Update the manually installed Mission Control dashboard YAML to apply this UI fix.
HACS does not replace a dashboard that was copied into Home Assistant. Controller
calculations, diagnostic qualification/calibration and firmware behavior are unchanged.
No firmware flash is needed for this dashboard update.

## [v2.8.0] — 2026-10-17

### Legacy control and telemetry repairs

- Correct C++ g/kg/grains and kg/lb boundaries throughout legacy delivery, losses,
  CHI, learned capacity and feed-forward; publish actual instantaneous CHI.
- Initialize new bins with a 50-tick mean, persist real counts in versioned records,
  and protect/verify the original Python helper backup before migration.
- Publish current eligibility and unavailable measurements consistently across MQTT,
  native sensors and HA; reuse the site's existing UI learning helper.
- Enforce the existing actuator envelope after slew: actual recorded-input replay
  exposed pre-existing over/undershoot that the repaired model encountered more often.
- Replace weak offline parity with deterministic actual-controller replay, including
  private real-history verification, counted restart and real adapter fault isolation.
- Keep Mission Control's learned-curve card compatible with both old arrays and
  the counted versioned record, show actual training counts, and correct the voltage
  bands and lb/hr label.


### Added
- Independent diagnostic observer and AppDaemon scheduling/persistence, with equivalent native C++ math and state traces.
- Explicit raw source contracts, warmup/stability qualification, four-period baseline validation, frozen reference generations, conservative uncertainty and integrated performance windows.
- Non-retained schema-1 MQTT diagnostics, guarded durable calibration commands, alert episode persistence and new HA sensors/dashboard/notification consumers.
- Opt-in desk/production diagnostic firmware variants with isolated NVS storage; flashing remains separate.

### Changed
- Label legacy CHI, net flux, feasibility and nameplate delivery as control-model estimates; preserve signed output and percentages above 100.
- Resolve the unavailable M5GFX 0.2.19 registry pin to the exact upstream 0.2.19 Git commit, without upgrading its version.

### Commissioning
- Sensor reporting/scaling/flow contracts, held-out baseline, owner-confirmed reference, timing/rollback and >=24 h/three natural cycles remain required. Defaults do not manufacture a calibrated result. See docs/delivery-diagnostics.md.

### Deployment Notes
After installing this release through HACS:
1. Restart AppDaemon to load the updated controller and learning migration.
2. Update the Home Assistant HAPSIC package and Mission Control dashboard from this release so the new counted curve record renders correctly.
3. Firmware compilation and flashing remain separate; HACS does not update installed ESP32 firmware.

## [v2.7.4] — 2026-05-22

### Added
- **Sensor data loss debounce/cache**: Python AppDaemon and C++ ESPHome controllers now keep using each raw sensor's last good numeric value for brief sensor dropouts up to 60 seconds, reducing nuisance faults during transient HA/CAN data loss.

### Changed
- **Duct RH fault timing**: Duct RH remains safety-critical, but short startup/transient losses now wait through the 60-second debounce window before raising `Duct RH Sensor Failure`.

### Deployment Notes
After installing this release via HACS:
1. Restart AppDaemon to load the updated Python controller.
2. Flash firmware to StamPLC unit(s) if using native ESPHome telemetry.

## [v2.7.3] — 2026-05-20

### Added
- **Duct temperature degraded mode**: Python AppDaemon and C++ firmware now continue operating when duct temperature is invalid but duct RH is valid, using a conservative warm fallback and publishing `psychrometrics.duct_temp_fallback_active` telemetry.

### Changed
- **Duct sensor fault policy**: Duct RH remains safety-critical and now reports `Duct RH Sensor Failure`; duct temperature no longer triggers Shelly/offline faults by itself.

### Deployment Notes
After installing this release via HACS:
1. Restart AppDaemon to load the updated Python controller.
2. Flash firmware to StamPLC unit(s) if using native ESPHome telemetry.
3. Copy or update `packages/hapsic_sensors.yaml` in Home Assistant and restart Home Assistant Core so `binary_sensor.hapsic_duct_temp_fallback_active` is created.
4. Re-import or update the HAPSIC Critical Fault Alerts blueprint if you use it.

## [v2.7.2] — 2026-05-17

### Added
- **Python Shelly outage watchdog**: The AppDaemon controller now monitors the Shelly actuator, raw Shelly duct temperature/RH entities, and HAPSIC duct proxy entities before normal sensor-cache handling. Sustained outage for 60 seconds raises a `Shelly Offline` fault instead of allowing stale duct cache values to hide the integration failure.
- **Shelly offline HA package sensor**: Added `binary_sensor.hapsic_shelly_offline` to the companion Home Assistant package so HA automations can detect Shelly dependency loss directly.
- **Shelly critical alert path**: The critical alert blueprint now sends a dedicated Shelly offline notification when `binary_sensor.hapsic_shelly_offline` remains active for 2 minutes.

### Fixed
- **Silent Shelly failures in Python mode**: Raw Shelly entities can no longer become unavailable while Python continues operating on stale cleansed duct proxy values without a named fault.

### Changed
- **Sensor fallback coverage**: Added regression tests for sustained Shelly light outage, raw Shelly sensor outage with still-numeric proxy values, and transient Shelly hiccups inside the grace window.

### Deployment Notes
After installing this release via HACS:
1. Restart AppDaemon to load the updated Python controller.
2. Copy or update `packages/hapsic_sensors.yaml` in Home Assistant and restart Home Assistant Core so `binary_sensor.hapsic_shelly_offline` is created.
3. Re-import or update the HAPSIC Critical Fault Alerts blueprint if you use it.

## [v2.7.1] — 2026-05-08

### Added
- **Passive moisture import telemetry**: Added observe-only advisory fields for outdoor-air moisture import/export (`passive_import_lbs_hr`, `passive_export_lbs_hr`) and a `passive_import_candidate` flag. This lets Home Assistant evaluate whether Zehnder ventilation could import useful humidity before any control-loop promotion.

## [v2.7.0] — 2026-05-03

### Added
- **Economy advisory telemetry**: Added an observe-only supervisory layer that detects active humidification periods where `net_flux` stays negative despite useful room demand. The advisory never changes the target; it only publishes evaluation signals for later promotion.
- **Heartbeat advisory logging**: Python Digital Twin and C++ firmware heartbeat logs now include the advisory reason, negative-net streak, severe-negative streak, and suggested target delta.
- **MQTT advisory payload**: Added an `advisory` block to the Python and C++ telemetry JSON with `economy_active`, `economy_severe`, `steaming_active`, `useful_demand`, streak durations, recovery duration, reason, and suggested target delta.
- **Manual HA package artifact**: Added `packages/hapsic_sensors.yaml` so the manually installed Home Assistant MQTT/history sensors have an upstream source in this repo.
- **Mission Control promotion readout**: Added economy advisory tiles, a 7-day advisory trend, and a promotion gate based on advisory time as a share of steaming time.

### Changed
- **Telemetry integrity coverage**: Extended `test_telemetry_integrity.py` to verify the new `advisory` payload schema.
- **Dashboard documentation**: Documented the companion `packages/hapsic_sensors.yaml` install artifact and expanded the dashboard entity contract.

### Deployment Notes
After installing this release via HACS:
1. Restart AppDaemon to load the updated Python controller.
2. Flash firmware to StamPLC unit(s) if using native ESPHome telemetry.
3. Copy `packages/hapsic_sensors.yaml` into the Home Assistant `packages/` directory and restart Home Assistant Core so the MQTT/history sensors are created.
4. Paste or update `dashboards/mission-control.yaml` in the Mission Control dashboard raw editor.
5. Let the advisory run for 7 days before promoting it into target control. The dashboard marks promotion as a candidate only when there are at least 24 hours of steaming history and either advisory time is at least 25% of steaming time or severe advisory time reaches 4 hours.

### Fixed
- **Mission Control dashboard load failure**: Wrapped `dashboards/mission-control.yaml` as a full Lovelace dashboard config with `views:` so it can be pasted directly into Home Assistant's raw configuration editor as documented.
- **Panel view card count**: Moved the History graph into the main vertical stack so the panel view has exactly one card, matching current Home Assistant panel view requirements.
- **Boiler curve rendering**: Added a safe JSON fallback for `input_text.hapsic_boiler_curve` so an empty or invalid helper value cannot break the markdown card.
- **Structure Velocity chart**: Kept the dashboard on the intended stable `sensor.hapsic_structure_velocity` MQTT contract; the missing entity must be provided by the Home Assistant `hapsic_sensors.yaml` package.
- **Open-source dashboard privacy**: Removed site-specific text and external deployment entities from `dashboards/mission-control.yaml`; the public dashboard now uses only the generic HAPSIC entity contract.

## [v2.6.1] — 2026-05-02

### Fixed
- **Dashboard syntax error**: Fixed invalid YAML syntax in the `conditional` card for the Economizer Bypass Active tile in `dashboards/mission-control.yaml`. Modern Home Assistant requires explicit `condition: state` keys, which caused the entire dashboard to fail to render and appear 'missing'.

## [v2.6.0] — 2026-05-02

### Added
- **Production Efficiency sensor** (`tel_health_production_efficiency`): Reports the ratio of psychrometrically-measured steam output to commanded steam output as a percentage. Gated to report 0% when the boiler is cold or commanded steam is below 0.1 lbs/hr to avoid noise and divide-by-zero.
- **Steam Comparison dashboard**: Replaced the misleading "Measured Steam" tile in Mission Control with a 4-tile header (Commanded Steam, Actual Steam, Efficiency %, Boiler State) and two new ApexCharts — a 12-hour Commanded vs Actual overlay and a color-thresholded Production Efficiency trend.
- **Telemetry Integrity test** (`test_telemetry_integrity.py`): New CI step (#14) that validates the full MQTT JSON payload schema against the controller's internal state, catching silent fallbacks and typo-induced zero-fills. Covers psychrometrics, process, health (including new `production_efficiency` and `measured_steam_lbs_hr` fields), physics, and IO blocks.

### Changed
- **MQTT JSON payload**: `health` block now includes `measured_steam_lbs_hr` (float) and `production_efficiency` (float, 0–100) fields in both C++ firmware and Python Digital Twin.
- **C++ firmware**: Pre-computes efficiency into a local variable before the `snprintf` call to satisfy `clang-format` line-length requirements.

### Architecture
- **Full parity maintained**: All changes applied across C++ firmware (`hapsic.h`, `hapsic.cpp`), Python Digital Twin (`hapsic_controller.py`), ESPHome codegen (`__init__.py`), and both production/desk YAML configs. The telemetry integrity test validates cross-layer consistency.

### Deployment Notes
After installing this release via HACS:
1. Restart AppDaemon to load the updated Python controller
2. Flash firmware to the StamPLC unit(s) to enable the new MQTT fields
3. Register the HA MQTT sensors (`sensor.hapsic_health_measured_steam`, `sensor.hapsic_health_production_efficiency`) in `hapsic_sensors.yaml` if not already done
4. The Mission Control dashboard will auto-populate once both the controller and firmware are running

## [v2.5.2] — 2026-04-15

### Fixed
- **Outdoor DP 0.0°F reporting**: Fixed attribute typos in the Python Digital Twin's telemetry logic (`hasattr` was checking for `pre_steam_dp` instead of `supply_dp`).
- **Outdated sensor references**: Updated `hapsic_controller.py` to use `sensor.hapsic_cleansed_supply_temp/rh` ensuring more reliable supply data and resolving `unknown` states from raw CAN sensors.

## [v2.5.1] — 2026-04-12

### Changed
- **MQTT broker migration**: Migrated to standalone MQTT broker. Affects ESPHome firmware secrets and dev audit scripts only.
- **secrets.yaml.example**: Updated with clearer placeholder and added documentation clarifying that the Python Digital Twin uses the AppDaemon plugin layer (HA's `mqtt.publish` service) — the broker address for the Digital Twin is configured in `appdaemon.yaml` on the HA server, not in HAPSIC secrets.

### Architecture
- **Confirmed: Python Digital Twin already uses AppDaemon plugin approach** — `hapsic_controller.py` calls `self.call_service("mqtt/publish", ...)` which routes through AppDaemon's HASS plugin to HA's MQTT integration. No direct `paho-mqtt` connection. The broker address for the Digital Twin is configured in AppDaemon's `appdaemon.yaml` MQTT plugin section, not in the HAPSIC codebase.

### Deployment Notes
After merging this release:
1. Update `secrets.yaml` on your ESPHome build machine with `mqtt_broker` set to your new broker IP
2. Reflash the StamPLC firmware (`stamplc.yaml`) to pick up the new broker
3. Update AppDaemon's `appdaemon.yaml` on the HA server: set `client_host` to the new broker IP in the MQTT plugin section
4. Restart the AppDaemon add-on (Settings → Add-ons → AppDaemon → Restart)
5. If the new broker requires authentication, update `client_user` and `client_password` in `appdaemon.yaml`


## [v2.5.0] — 2026-04-08

### Added
- **4 new Health Telemetry HA entities**: The C++ ESPHome firmware now publishes the following Home Assistant sensor entities directly, previously only visible via MQTT JSON or the Python Digital Twin:
  - `sensor.hapsic_health_chi_instant` — real-time χ ratio (actual vs theoretical steam output)
  - `sensor.hapsic_health_effective_max` — current effective max capacity after limiter degradation
  - `sensor.hapsic_health_measured_steam` — measured steam output in lbs/hr
  - `text_sensor.hapsic_health_boil_status` — COLD/BOILING boiler state
- **Expanded MQTT health telemetry payload**: The `health` block in the JSON telemetry now includes `boil_status`, `effective_max_capacity`, `measured_steam_lbs_hr`, `boiler_curve`, and `boiler_curve_samples`, bringing C++ firmware MQTT parity with the Python Digital Twin.
- **Mission Control dashboard — Boiler Health & Characterization section**: New section between Canister Health and Physics Engine:
  - Measured Steam / Effective Max / Boiler State tile row with dynamic color coding
  - Boiler Curve (Learned) markdown table with ASCII bar histogram across 4 voltage bins
  - Canister Health (χ Ratio) ApexChart plotting χ instant and 48h EMA on a 12-hour window

### Architecture
- C++ firmware telemetry now matches Python Digital Twin MQTT health schema exactly — all health fields are published by both runtimes.

## [v2.4.0] — 2026-04-07

### Added
- **Online Boiler Characterization Curve**: Runtime learning of the actual voltage→steam-delivery relationship. Four 2V bins (2–4V, 4–6V, 6–8V, 8–10V) accumulate EMA-smoothed measurements of lbs/hr at each voltage level. After 50 samples per bin the learned curve replaces the linear nameplate model for V_FF feedforward computation and max-achievable-DP feasibility calculations.
- **Persistent boiler curve storage**: Curve data persists across restarts via `input_text.hapsic_boiler_curve` (JSON array). Restored bins are pre-marked as trained on startup.
- **`get_effective_max_capacity()`**: Returns the highest learned delivery rate when trained, falling back to CHI-corrected nameplate capacity.
- **`voltage_for_steam_rate()`**: Inverts the learned curve with linear interpolation between trained bins. Replaces the hard-coded `(lbs_hr / MAX_CAPACITY) * 10.0` formula.
- **Boiler curve telemetry**: New MQTT fields — `boiler_curve`, `boiler_curve_samples`, `effective_max_capacity`, `measured_steam_lbs_hr` — exposed in the `health` telemetry block.
- **Infeasibility hysteresis tests**: 10 new tests validating the SET/CLEAR deadband, boundary conditions, oscillation resistance, and multi-cycle drift-free operation.

### Changed
- **Infeasibility hysteresis deadband widened**: SET threshold raised from +0.5°F to +1.0°F above max-achievable DP; CLEAR threshold moved from 0.0°F to −0.5°F below. The 1.5°F deadband eliminates chatter during boundary oscillation without meaningfully delaying SET/CLEAR transitions.
- **Feasibility mass-balance uses learned capacity**: `get_effective_max_capacity()` replaces raw `MAX_CAPACITY` in the mass-balance equation, giving more accurate feasibility horizons as the boiler ages or canister health degrades.

### Architecture
- Python Digital Twin and C++ ESPHome firmware remain mathematically identical — both implement the same 4-bin EMA boiler curve with shared constants and identical interpolation logic.

## [v2.3.3] — 2026-04-07

### Fixed
- **AppDaemon MissingAppClass crash**: Renamed `apps/hapsic_controller/` → `apps/hapsic-controller/` (hyphen). The underscore-named directory collided with the module name `hapsic_controller` — when `__init__.py` was present, Python resolved the *directory* as the module instead of the `.py` file, giving AppDaemon an empty module and crashing with `MissingAppClass`. The hyphenated directory name is un-importable as a Python package, permanently preventing this class of bug.

### Changed
- **Test imports**: All test files and standalone scripts (`scenario_tester.py`, `run_compare.py`) now use `importlib` file-based loading instead of `from apps.hapsic_controller import ...`. A shared `conftest.py` centralizes the import for pytest runs.
- **Removed `__init__.py` files**: No longer needed or shipped — the hyphenated directory makes them structurally impossible to abuse.
- **Cleaned `.gitignore`**: Removed `__init__.py` exclusion rules that are no longer relevant.

## [v2.3.2] — 2026-04-07

### Fixed
- **ACTIVE_CRUISE deadlock**: FSM could get stuck in `ACTIVE_CRUISE` indefinitely when room dew point slightly exceeded the target while Loop A's integrator held voltage positive. The only exit path required `steam_voltage == 0.0`, which the integrator couldn't reach. Added a **Target Met** check (`room_deficit <= 0.0`) that fires unconditionally, matching the C++ firmware's existing behavior.

### Added
- **Deadlock regression tests**: Three new FSM tests covering the exact production deadlock scenario, target-met-with-nonzero-voltage, and satisfaction coasting validation.
- **Dev environment tooling**: `requirements-dev.txt` for reproducible venv setup; auto-activation guards in `run_presubmit.sh` and `run_all_tests.sh`; venv instructions in agent workflows.

### Changed
- Disabled MQTT telemetry in desk unit ESPHome config (`stamplc_desk.yaml`).

## [v2.3.1] — 2026-04-06

### Fixed
- **Notification target DP mismatch**: Maintenance alerts and daily digest now display the user's actual target dew point (`input_number.target_dew_point`) instead of the PID Loop A duct target (`sensor.hapsic_target_duct_dp`). Previously, a user target of 48.0°F would show as ~50.1°F in notifications.

## [v2.3.0] — 2026-04-06

### Added
- **Notification Blueprints**: Three HA Blueprint automations for HAPSIC monitoring, installable with one click:
  - **Critical Fault Alerts** — Immediate notification when HAPSIC enters a fault state (zero flow, sensor failure, clogged filter, defrost, bypass, or watchdog timeout). Includes configurable cooldown to prevent notification spam.
  - **Maintenance & Awareness** — Non-urgent alerts for target dew point infeasibility, fault recovery, and canister health degradation (CHI EMA). Each alert type independently toggleable.
  - **Daily Status Digest** — Once-daily summary of system health at a user-chosen time, including house conditions, steam output, estimated energy consumption (Aprilaire 801 specs), canister health, and weather forecast.
- All blueprints support `persistent_notification`, `notify.notify`, or any custom notification service (e.g., `notify.mobile_app_pixel`).

## [v2.2.5] — 2026-04-06

### Fixed
- **HACS AppDaemon discovery**: Added `apps.yaml` to `apps/hapsic_controller/` so AppDaemon auto-discovers the app when installed via HACS. Previously, HACS installs to `apps/hapsic/` (repo name) which nested the module at `apps/hapsic/apps/hapsic_controller/` — without an `apps.yaml`, AppDaemon couldn't find it, causing users with a prior manual install (`apps/hapsic_controller/`) to silently run stale code.

### Changed
- Updated `AGENTS.md` with HACS deployment section documenting the folder structure, `apps.yaml` requirement, and known manual-install conflict gotcha.

## [v2.2.4] — 2026-04-06

**GOLD MASTER — Initial HACS Release**

### Added
- HACS AppDaemon distribution support (`apps/hapsic_controller/` + `hacs.json`)
- Paradox Resolved: Loop A now evaluates raw User Target directly
- Thermodynamic Memory with 15-minute cooldown tracking
- 9.5V Ignition Strike for cold-start boil detection
- Bumpless Handoff Prime: seeds PID integrator on stasis shatter
- Universal Directional Freezing across all loop phases

### Architecture
- Absolute Dew Point Setpoint Paradigm (replaces RH-based control)
- Real-time Building Physics Mass Balance (1380 CFM50 / 17.0 N-Factor)
- 15-minute rolling buffer for structure velocity tracking
- Loop A Feasibility Clamp & Loop B Sliding Safety Ceiling
- Smart V_FF Cold-Start Jump & Derivative Boil-Detect Release
- State-Based Asymmetric Batch Manager (Fast Down / Slow Up)

### Testing
- 285 automated tests across 12 CI stages
- Python/C++ cross-platform parity validation
- Full ESPHome compilation verification in pre-push hook
