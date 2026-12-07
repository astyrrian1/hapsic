# Duct high-humidity recovery

The Python and ESPHome controllers apply a steam-output guard alongside the room-control FSM. A room can still call for humidity during a duct trip. Hygienic purge retains its fan behavior.

| State | Output and release |
| --- | --- |
| NORMAL | Existing controller output. Raw duct RH at or above 88% immediately selects DRYING. |
| DRYING | Zero volts. Wait 300 seconds from the latest high reading and require 60 seconds of raw RH strictly below 80%. With active demand, valid airflow, clear interlocks, and a humidity ceiling of at least 3.5 V, begin MINIMUM_FIRE. |
| MINIMUM_FIRE | Cap output at 3.5 V. A repeat trip or a humidity ceiling below 3.5 V while steaming under demand selects AIRFLOW_HOLD and records the failed airflow. Stable low-flow operation can remain at minimum fire. Normal modulation resumes from 3.5 V after 60 seconds of powered, dry operation at least 15% above reference airflow. |
| AIRFLOW_HOLD | Zero volts. Require the drying time, dry-RH qualification, and 60 continuous seconds of measured airflow at least 15% above the failed flow before another minimum-fire trial. |

AppDaemon qualifies recovery from `sensor.hapsic_sampled_duct_rh` and its HA-provided `sampled_at` acquisition timestamp. Install the HA sampling package before enabling the guard. The independent raw Shelly input still provides the high-limit trip. The desk PLC imports the sampled HA humidity. The production PLC reads its local BAPI signal via ADS1115 every two seconds. Its current YAML multiplies the ADC-pin voltage by ten. With the configured 6.144 V full-scale range, that calculation cannot reach the 88% trip. Before enabling physical PLC steam control, verify the Voltmeter Unit transfer ratio and the full path from a known transmitter voltage to reported RH, including the trip point.

Recovery uses elapsed monotonic seconds. Both RH and supply airflow need source reports no more than 30 seconds old. A report or scheduler gap over 30 seconds interrupts evidence. One unchanged report cannot qualify 60 seconds of dry operation. Interlocks and demand removal suppress output. The controller checkpoints mode and reference flow on transitions. Reboot restarts timer qualification. An interrupted minimum-fire trial restores into AIRFLOW_HOLD.

## Offline verification

Run `python -m pytest -q test_duct_recovery.py` from the repository virtual environment with a C++17 compiler available. The fixture in `tests/duct_slowdown.csv` uses seconds relative to the first cutoff. It contains pre-tick sensor values and their report times, plus the observed command and Shelly state immediately after the tick. The historical replay uses the incident's learned boiler curve. The closed-loop test holds airflow at 305 m³/h and varies the unknown 3.5 V steady-state RH across 76%, 84%, and 92%. It also varies the fitted on/off delays by two seconds.

The fitted delivery delays are 10 seconds on and 12 seconds off. The RH time constants are 14.5 seconds on and 9.25 seconds off. These values describe this event. No sustained 3.5 V operation was observed near this flow in the preceding 24-hour check. Run `bash run_presubmit.sh` for the compiled ESPHome scheduler and captured DAC checks.

## Commissioning

During desk shadow validation, inspect production and desk MQTT `recovery` objects (`state`, `reason`, `remaining_s`, `reference_m3h`, `cap_v`). The countdown covers the 300-second hold. A zero countdown can coexist with a continuing sensor or airflow hold. Check the state and reason against raw RH, measured flow and actual output. Verify that a 9.5 V request under the guard produces at most 3.5 V. After the desk check, use the HACS release workflow, restart AppDaemon and verify its loaded module version. On the next natural Medium-to-Low event compare the command to Shelly on/off and brightness. Pause humidification if the Shelly energizes during a hold or exceeds the cap.

The telemetry-only `airflow_shadow_v` proposes zero when measured flow has fallen at least 10% from its trailing 60-second peak and raw RH is at least 82%. Otherwise it mirrors the applied command. Missing inputs produce null. In the recorded event this candidate proposed a cut one five-second tick earlier. Compare prospective cutoff timing, peak RH, trip count and humidification delivered on multiple representative transitions before considering a separate control change. A shadow command cannot establish its counterfactual effect on measured RH.
