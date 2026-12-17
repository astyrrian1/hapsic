# Time to the requested dew point

The AppDaemon diagnostics app publishes `qualification.forecast` on the existing
schema 1 diagnostics topic. Mission Control reads the same object from
`sensor.hapsic_diagnostic_qualification`. It expires with the diagnostic sensor
after 30 seconds. The observer has no actuator access. Changing the forecast
cannot stop demand, request a fan speed or override duct protection.

## What the card means

- **About …** gives a time at the current delivery rate and inlet conditions.
  A target already met shows **Target reached**. A finite prediction longer
  than 72 hours displays **Beyond 72 hours**.
- **Above the current estimate** means the recent rate would fall short.
  Capacity may increase. **Within the uncertainty range** means the delivery
  bounds straddle the rate needed at target. Neither has a countdown.
- **Unreachable under current conditions** requires a complete 30-minute
  window at maximum command, bounded baseline-corrected observations,
  stable qualification and an accepted healthy reference at 9.5 V within
  10% of current flow. The target must require more than both the measured
  and reference upper rates. This is conditional on the air exchange model.
- **Paused or limited** covers standby, purge, zero command and recovery.
  **Collecting** requires five continuous minutes. Invalid readings, controller
  faults and expired data make the forecast unavailable.

## Evidence and assumptions

The 30-minute average weights each completed interval by elapsed time.
Known zero commands contribute zero. Warmup and refill time count. Negative
duct differences under power remain signed. An interruption over 15 seconds,
cached inputs, a change in measurement basis, a calibration generation change
or a flow change over 10% starts a new window. The window is memory-only.

[Commissioned measurements](delivery-diagnostics.md) use upstream dry-air mass
flow times the offset-corrected humidity ratio increase. Before commissioning,
the estimate uses controller dew points across the steam grid and measured
flow, with 88.6 kPa and 1.041 kg/m³ as site approximations. An unverified clock
or airflow basis cannot qualify a baseline or certify maximum output.
Differences in mixing, transport time and sensor offsets can dominate a small
signal. An apparent negative rate does not indicate steam removal by the boiler.

A 9.5 V command with a configured 4.61 lb/h scale gives 4.38 lb/h on the
legacy command display. Neither that arithmetic nor the ignition latch measures
power or steam. Check actual input power through full refill cycles and verify the
installed electrical configuration independently before attributing low
delivery to the equipment.

Let `w` be the indoor humidity ratio, `G` delivered water in kg/h and `m`
dry-air mass flow in kg/h. The forecast solves

```text
M dw/dt = G - m_supply (w - w_inlet) - m_leak (w - w_outdoor)
M = dry_air_density × volume × uptake
tau = M / (m_supply + m_leak)
w(t) = w_equilibrium + (w_start - w_equilibrium) exp(-t / tau)
```

Pre-steam inlet moisture already includes recovery. Wetter incoming air adds
water. Moisture uptake increases the time constant without imposing a sink at
equilibrium. Optional settings in the AppDaemon entry have these defaults.

```yaml
hapsic_diagnostics:
  # Keep the existing module, class and commissioning settings.
  forecast:
    volume_m3: 1060.5
    uptake: 12.0
    leakage_m3_h: 138.0
```

These are site assumptions. Fit leakage and effective storage against independent
decay and recovery runs before treating them as calibrated. Bounds cover delivery
under fixed inputs. Weather, changes in recovery efficiency, occupancy, storage
and future cycling can move the result outside those bounds. The diagnostic
`duct_headroom_kg_h` represents ideal mixing at 82% RH at the current duct
temperature. It cannot predict a local wet spot or authorize a larger command.

## Validation and limits

Run `python -m pytest -q test_moisture_forecast.py test_diagnostic_consumers.py`
in the test environment. The suite checks elapsed-time weighting, analytic
transients, guard transitions, missing data, card rendering and the C++ solver
against the same SI inputs. The optional native comparison consumes the
AppDaemon relay's normalized window. It does not qualify a physical sensor.

In an initial observational replay of 90 one-hour intervals at unchanged
maximum demand, a forecast using the preceding 30 minutes had a 0.21°F mean
absolute error one hour ahead. A constant room dew point also had 0.21°F
error. The two airflow groups contributed 85 and 5 intervals. Adjacent hours
are correlated. No target crossings occurred, so this sample cannot validate
arrival times, upper bounds or false unreachable rates. Keep predictions advisory.

For commissioning, hold out entire runs by day, airflow and inlet condition.
Score one-hour error and bias against persistence, then compare the first
predicted arrival with actual crossings separately. Check steady limits only
against sustained plateaus. Count false unreachable calls, missing coverage,
guard downtime and hard trips. Do not promote an estimate into a steam limit
without independent capacity, sensor and recovery evidence.
