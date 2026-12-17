# December 7 voltage envelope study

The v2.9.0 controller encountered its 88% post-steam limit at approximately 290 m³/h on December 7, 2026. HA recorded a 3.5 V command starting at 16:47:48 Central. Upstream RH was 43%. Downstream RH started at 40.9% and reached 88.2% after 96.5 seconds. The command returned to zero at approximately 100 seconds. The included CSV records downstream sensor state changes from the start of that command.

Run the offline experiments with the following commands.

```sh
python3 voltage_envelope_simulation.py
python -m pytest -q test_voltage_envelope_simulation.py test_duct_recovery.py
```

The simulation fits a delayed exponential to the observed step. It estimates 43 seconds of delay and a 12-second rise time constant, with 0.54 percentage points RMS error on the fitted trace. The 30-minute counterfactuals keep air conditions fixed and assume either a proportional reduction in steam, a deadband below 2 V, or a 3.5 V-equivalent burst with duty proportional to command in a five-minute cycle. A 2.5 V command peaks at 74.8% under proportional modulation and 88.4% with long bursts. The burst period and deadband are sensitivity assumptions. The incident contains no observations to identify either. Open-loop peaks indicate whether a candidate input could reach the cutoff.

The upper-range simulation varies relative productive time with flat or proportional firing rate. At an assumed 10/9.5 firing-rate ratio, productive time at 95% of baseline yields equal net delivery. A boiler that continues making some steam while filling would lose less productive time than its total time with the valve open.

## HA history comparison

The window was November 28 00:37 through December 8 00:37 UTC. Exact commanded voltages greater than zero ranged from 3.5 through 9.5 V. The audit selects five-second intervals following five minutes at the same command, at 375–400 m³/h and 40–55% upstream RH. It time-weights the signed duct-derived steam estimate, retains nonpositive measurements and reports numeric coverage. Its holds are observational and differ in duration, thermal history and canister condition. The measurement cannot label refill events. The separate corrected delivery sensor had no numeric values in the export.

| Command | Distinct holds | Eligible minutes | Numeric coverage | Mean lb/h |
| --- | ---: | ---: | ---: | ---: |
| 8.5 V | 5 | 35.2 | 100% | 4.49 |
| 9 V | 5 | 21.2 | 100% | 4.42 |
| 9.5 V | 33 | 1879.3 | 98% | 4.11 |

Run `python3 voltage_history_audit.py HISTORY.json` with the HA export. The input maps `steam_voltage`, `health_measured_steam`, `supply_flow`, and `pre_steam_rh` to ascending pairs of Unix timestamps and numeric states, with null for unavailable readings. Each key corresponds to the sensor with prefix `sensor.hapsic_`.

To qualify a lower setting, confirm the installed 801 input mode, then compare a repeatable warm-cylinder step at 2.5 V with 3.5 V across similar inlet conditions using the existing high-limit and recovery interlocks. Include a cold start separately before considering any ignition change. Measure steam delivered per elapsed hour and per metered kWh, and peak downstream RH. For the upper end compare 8.5, 9 and 9.5 V over complete refill and reheat cycles using a timestamped refill indicator and metered boiler power. Preserve missing measurements as gaps and report results per cycle. A useful lower command must deliver steam distinguishable from the off baseline, give margin below the cutoff, and produce repeatable results. Electrical efficiency requires independent energy measurements.
