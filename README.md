# HAPSIC (Home Assistant Psychrometric Source Integrated Controller)

HAPSIC is an advanced, physics-based controller designed to run natively on the ESP32 (via ESPHome). It actively calculates complex thermodynamic states (e.g., Dew Point, Mixing Ratios) in real-time to precisely control a steam humidifier via a 0-10V DAC, ensuring optimal target humidity in an HVAC duct without risking condensation or mold.

## The Problem
Standard humidistats simply turn on when Relative Humidity drops below a setpoint. This is dangerous for steam injection into HVAC ducts; if the duct temperature isn't hot enough, or the mass flow rate isn't high enough, injecting steam blindly will exceed the saturation point, causing the duct to rain condensation inside your walls.

HAPSIC solves this with math.

## Installation

For AppDaemon duct recovery, copy [hapsic_rh_sampling.yaml](packages/hapsic_rh_sampling.yaml) into your enabled HA packages directory. Add `hapsic_shelly_input_status_url` to HA's `secrets.yaml` with the full URL for your Shelly analog input, for example `http://<shelly-host>/rpc/Input.GetStatus?id=100`. The package validates input 100. Reload REST commands and template entities, or restart HA. Verify that `sensor.hapsic_sampled_duct_rh` has a numeric value and its `sampled_at` attribute advances every five seconds before restarting AppDaemon.

### AppDaemon installation and upgrades

1. Download the [latest GitHub release](https://github.com/astyrrian1/hapsic/releases/latest). Find the active apps directory using AppDaemon's `app_dir`.
2. Back up the current app and settings outside that directory. Keep only one discoverable copy of `hapsic_controller.py`.
3. For a new installation, copy both files from [apps/hapsic-controller](apps/hapsic-controller/) into a single subdirectory of the active apps directory. For upgrades, replace the Python file and reconcile any changes to `apps.yaml` with local settings. Keep the recovery and learning records.
4. Restart AppDaemon. Verify the loaded version in its log and check the actuator command, sampled duct RH and [recovery status](docs/duct-recovery.md). On installations without AppDaemon updates in HACS, repeat this process for each release.

## Dashboard

HAPSIC ships with a generic **Mission Control** dashboard for monitoring the physics engine, duct safety, and moisture balance in real time. It uses only HAPSIC contract entities and intentionally excludes site-specific sensors, locations, rooms, vendors, and personal Home Assistant helpers.

Mission Control estimates time to the requested dew point from steam delivery, air exchange and moisture uptake. The card explains when it cannot give an ETA. An uncalibrated estimate can show a shortfall without establishing a hard limit. See [forecast assumptions and validation](docs/forecast-validation.md).

**Prerequisites** (install via HACS → Frontend):
- [Mushroom Cards](https://github.com/piitaya/lovelace-mushroom)
- [ApexCharts Card](https://github.com/RomRider/apexcharts-card)
- [Power Flow Card Plus](https://github.com/flixlix/power-flow-card-plus)
- [card-mod](https://github.com/thomasloven/lovelace-card-mod)

**To install:**
1. Install [controller sensors](packages/hapsic_sensors.yaml) and [diagnostic sensors](packages/hapsic_diagnostics.yaml) in your Home Assistant `packages/` directory and restart Home Assistant Core. The forecast requires the AppDaemon diagnostics app and the `forecast` attribute on `sensor.hapsic_diagnostic_qualification`.
2. In Home Assistant, go to **Settings → Dashboards → Add Dashboard**
3. Open the new dashboard, click **⋮** → **Edit Dashboard** → **⋮** → **Raw configuration editor**
4. Paste the contents of [`dashboards/mission-control.yaml`](dashboards/mission-control.yaml)
5. Save

Personal production dashboards should live in your own Home Assistant config repository. Keep local-only entities, room names, vendor hardware, and location-specific context out of this open-source dashboard.

**Dashboard entity contract:**
- State and faults: `sensor.hapsic_fsm_state`, `sensor.hapsic_duct_recovery`, `sensor.hapsic_fault_reason`, `sensor.hapsic_boil_status`
- User inputs/storage: `input_number.target_dew_point`, `input_number.humidifier_max_capacity`, `input_number.hapsic_chi_ema`, `input_text.hapsic_boiler_curve`
- Physics and control: `sensor.hapsic_steam_voltage`, `sensor.hapsic_steam_mass`, `sensor.hapsic_effective_steam`, `sensor.hapsic_ventilation_loss`, `sensor.hapsic_infiltration_loss`, `sensor.hapsic_net_flux`, `sensor.hapsic_structure_velocity`, `sensor.hapsic_room_deficit`, `sensor.hapsic_target_duct_dp`, `sensor.hapsic_effective_target_dp`, `sensor.hapsic_max_achievable_dp`, `sensor.hapsic_is_target_infeasible`, `binary_sensor.hapsic_eco_target_active`
- Psychrometrics and duct safety: `sensor.hapsic_room_dew_point`, `sensor.hapsic_room_average_temp`, `sensor.hapsic_room_average_rh`, `sensor.hapsic_pre_steam_dp`, `sensor.hapsic_duct_dp`, `sensor.hapsic_outdoor_dp`, `sensor.hapsic_cleansed_supply_temp`, `sensor.hapsic_cleansed_supply_rh`, `sensor.hapsic_cleansed_post_steam_temp`, `sensor.hapsic_cleansed_post_steam_rh`, `sensor.hapsic_supply_flow`, `sensor.hapsic_cleansed_airflow`, `binary_sensor.hapsic_shelly_offline`, `binary_sensor.hapsic_duct_temp_fallback_active`
- Health: `sensor.hapsic_chi_instant`, `sensor.hapsic_health_measured_steam`, `sensor.hapsic_health_production_efficiency`
- Economy advisory: `binary_sensor.hapsic_economy_advisory_active`, `binary_sensor.hapsic_economy_advisory_severe`, `binary_sensor.hapsic_economy_steaming_active`, `binary_sensor.hapsic_passive_import_candidate`, `sensor.hapsic_economy_advisory_reason`, `sensor.hapsic_economy_negative_net_streak`, `sensor.hapsic_economy_severe_net_streak`, `sensor.hapsic_economy_suggested_target_delta`, `sensor.hapsic_passive_import_lbs_hr`, `sensor.hapsic_passive_export_lbs_hr`, `sensor.hapsic_economy_advisory_time_7d`, `sensor.hapsic_economy_advisory_count_7d`, `sensor.hapsic_economy_severe_time_7d`, `sensor.hapsic_economy_steaming_time_7d`

## Notification Blueprints

HAPSIC includes three Blueprint automations for proactive system monitoring. Each can be imported with one click:

| Blueprint | Purpose |
|-----------|---------|
| **[Critical Fault Alerts](blueprints/automation/hapsic/hapsic_critical_alerts.yaml)** | Immediate notification on fault entry (zero flow, sensor failure, clogged filter, defrost, bypass, watchdog) |
| **[Maintenance & Awareness](blueprints/automation/hapsic/hapsic_maintenance_alerts.yaml)** | Non-urgent alerts: target infeasibility, fault recovery, canister health (CHI EMA) |
| **[Daily Status Digest](blueprints/automation/hapsic/hapsic_daily_digest.yaml)** | Once-daily summary of system health, energy consumption, and weather conditions |

**To install a blueprint:**
1. In Home Assistant, go to **Settings → Automations & Scenes → Blueprints**
2. Click **Import Blueprint** and paste the raw GitHub URL of the blueprint file
3. Create an automation from the blueprint and configure your notification target

## Architecture & Components

HAPSIC is uniquely designed with a strict **Local-First, Edge-Computed** philosophy. The core intelligence lives directly on the microcontroller, ensuring physics boundaries are maintained safely, regardless of WiFi connectivity or Home Assistant crashes. 

However, we maintain a mathematically identical "Digital Twin" in Python for state-of-the-art testing.

### 1. The C++ Psychrometric Engine (`components/hapsic/`)
The native firmware compiled by ESPHome:
- Handles floating-point Magnus-Tetens formula calculations for vapor pressure and dew point.
- Evaluates the mass balance (translating Target Dewpoint into sensible Grams of Steam per Kg of Air).
- Utilizes a complex Finite State Machine (FSM) governing anti-short-cycling, proportional bounding, safety relay triggers, and graceful 30-minute sensor-failure fallback mechanics.

### 2. The Python Digital Twin (`apps/hapsic-controller/hapsic_controller.py`)
A mathematically identical, 1:1 replica of the C++ thermodynamic engine and FSM, executed entirely natively in Python.
- Instead of taking 20 minutes to flash a microcontroller to test a new proportional threshold, DevOps/engineers can run weeks of simulated time through the Python twin in **milliseconds**.

### 3. Home Assistant & Zehnder Integration (`stamplc.yaml`)
HAPSIC binds gracefully into Home Assistant payloads. 
- It reads data off a Zehnder ComfoAir Q ERV (Supply Temp, Extract Humidity, air flows) alongside physical Duct Sensors to compute real-time safety thresholds over Modbus/CAN bus.
- Prioritizes a **3-Tier fallback logic**: House HA Variables -> Zehnder CAN variables -> 30-minute Cached Lock -> Safe Hardware Shutdown.

## Hardware Support
Designed specifically for the M5Stack StamPLC (ESP32), driving:
- `MCP4725` I2C DACs for 0-10V Steam and Fan modulation.
- `AW9523` I2C Expander for physical safety relay switching.

## Development & Testing
HAPSIC enforces a strict Enterprise-Grade CI/CD pipeline. No Pull Request can be merged unless both the C++ firmware and the Python simulator traces match their calculations **flawlessly**.

- See **[SETUP.md](SETUP.md)** to configure your local toolchain spanning Python, ESPHome, Clang-format, and preparing your M5Stack StamPLC device via USB.
- See **[CONTRIBUTING.md](CONTRIBUTING.md)** for a comprehensive guide on running the test suites, generating simulations, and contributing to the engine.
- See **[CHANGELOG.md](CHANGELOG.md)** for release history.

## Trustworthy delivery diagnostics

The independent Python/C++ diagnostic observer adds signed Estimated Steam Delivery,
generation-compatible Delivery Performance and historical Canister Performance.
It leaves legacy control and CHI meanings intact. Configuration starts unverified;
calibration and natural-cycle commissioning are explicit acceptance gates. See the
[diagnostic contract and rollout guide](docs/delivery-diagnostics.md).

Legacy control revision 2 fixes units, learning initialization, counted restart and
current telemetry. See [migration and replay instructions](docs/legacy-repairs.md)
and the [recorded-input verification report](docs/legacy-replay-report.md).
