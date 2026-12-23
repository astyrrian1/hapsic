# Duct high-humidity recovery

The Python and ESPHome controllers apply a steam-output guard alongside the room-control FSM. A room can still call for humidity during a duct trip. Hygienic purge retains its fan behavior.

| State | Output and release |
| --- | --- |
| NORMAL | Existing controller output. Raw duct RH at or above 88% immediately selects DRYING. |
| DRYING | Zero volts. Wait 300 seconds from the latest high reading and require 60 seconds of raw RH strictly below 80%. With active demand, valid airflow, clear interlocks, and a humidity ceiling of at least 3.5 V, begin MINIMUM_FIRE. |
| MINIMUM_FIRE | Command at most 3.5 V. A repeat trip or a ceiling below 3.5 V while firing records the failed airflow and starts AIRFLOW_HOLD. Stopping while firing for lost demand, an interlock, stale input or an invalid ceiling re-enters DRYING for 300 seconds with fresh dry qualification. |
| AIRFLOW_HOLD | Zero volts. After ten minutes at unchanged flow, try LIMITED_FIRE. A sustained 15% increase above the reference for 60 seconds permits MINIMUM_FIRE after five minutes. |
| LIMITED_FIRE | Command at most 3.5 V. At 80% RH, loss of demand, an interlock, stale input or insufficient voltage headroom, return to AIRFLOW_HOLD. |
| RETRY_BACKOFF | A hard trip during limited fire or a new high excursion during cooldown requires 30 minutes from the latest high reading before another limited trial. |

Each restart requires 60 continuous seconds below 80% RH, valid live flow, demand, clear interlocks and at least 3.5 V of ceiling headroom. Both firing modes return to normal modulation at 3.5 V after 300 continuous seconds of dry operation under power, or 60 seconds under power with the 15% airflow increase. A dry idle duct cannot qualify the handoff.

The retry uses time at minimum fire to adapt delivery to duct capacity. It never requests a fan boost or commands an unqualified subminimum voltage. The ten-minute interval limits unchanged-flow retries to at most six per hour, falling to two per hour on repeated hard trips. These intervals are conservative control settings. They do not predict the steam delivery of a specific cylinder.

During active demand `fsm.state` reports `DUCT_HOLD` at zero output and `DUCT_LIMITED` during guarded firing. `fsm.mode` preserves the underlying room-control state. Faults retain priority. The economy steaming flag indicates a positive command and cannot verify physical steam delivery.

AppDaemon qualifies recovery from `sensor.hapsic_sampled_duct_rh` and its HA-provided `sampled_at` acquisition timestamp. Install the HA sampling package before enabling the guard. The independent raw Shelly input still provides the high-limit trip. The desk PLC imports the sampled HA humidity. The production PLC reads its local BAPI signal via ADS1115 every two seconds. Its current YAML multiplies the ADC-pin voltage by ten. With the configured 6.144 V full-scale range, that calculation cannot reach the 88% trip. Before enabling physical PLC steam control, verify the Voltmeter Unit transfer ratio and the full path from a known transmitter voltage to reported RH, including the trip point.

Recovery uses elapsed monotonic seconds. Both RH and supply airflow need source reports no more than 30 seconds old. A report or scheduler gap over 30 seconds interrupts evidence. One unchanged report cannot qualify 60 seconds of dry operation. Interlocks and demand removal suppress output. The controller checkpoints mode and reference flow on transitions. Reboot restarts timer qualification. An interrupted firing trial restores into AIRFLOW_HOLD. Existing v2.9.0 checkpoints are accepted. RETRY_BACKOFF restarts its full 30-minute timer.

## Offline verification

Run `python -m pytest -q test_duct_recovery.py` from the repository virtual environment with a C++17 compiler available. The fixture in `tests/duct_slowdown.csv` uses seconds relative to the first cutoff. It contains pre-tick sensor values and their report times, plus the observed command and Shelly state immediately after the tick. The historical replay uses the incident's learned boiler curve. The closed-loop test holds airflow at 305 m³/h and varies the unknown 3.5 V steady-state RH across 76%, 84%, and 92%. It also varies the fitted on/off delays by two seconds.

The fitted delivery delays are 10 seconds on and 12 seconds off. The RH time constants are 14.5 seconds on and 9.25 seconds off. These values describe this event. No sustained 3.5 V operation was observed near this flow in the preceding 24-hour check. Run `bash run_presubmit.sh` for the compiled ESPHome scheduler and captured DAC checks.

## Commissioning

During desk shadow validation, inspect production and desk MQTT `recovery` objects (`state`, `reason`, `remaining_s`, `reference_m3h`, `cap_v`). The countdown covers the active cooldown. At zero, check the reason for any unmet input, demand or dry-duct condition. Check the state and reason against raw RH, measured flow and actual output. Verify that a 9.5 V request under the guard produces at most 3.5 V. After the desk check, update the active AppDaemon module, restart AppDaemon and verify its loaded version. On the next natural Medium-to-Low event compare the command to Shelly on/off and brightness. Pause humidification if the Shelly energizes during a hold or exceeds the cap.

The telemetry-only `airflow_shadow_v` proposes zero when measured flow has fallen at least 10% from its trailing 60-second peak and raw RH is at least 82%. Otherwise it mirrors the applied command. Missing inputs produce null. In the recorded event this candidate proposed a cut one five-second tick earlier. Compare prospective cutoff timing, peak RH, trip count and humidification delivered on multiple representative transitions before considering a separate control change. A shadow command cannot establish its counterfactual effect on measured RH.
