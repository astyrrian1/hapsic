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
  **Collecting** requires one continuous minute (`60 s`). Invalid readings, controller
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

Let `w` be the indoor humidity ratio, `b` the humidity ratio in equilibrium
with a material store, `G` delivered water in kg/h and `m` dry-air mass flow
in kg/h. Air and materials exchange moisture gradually.

```text
M = dry_air_density × volume
db/dt = (w - b) / exchange_h
M dw/dt = G - m_supply (w - w_inlet) - m_leak (w - w_outdoor)
           - M (uptake - 1) db/dt
```

The solver starts both stores at current room humidity. It finds the target
crossing on the two-exponential response. Storage can delay arrival without
changing equilibrium. Mission Control compares the air-only and instant-uptake
scenarios to show sensitivity. They give no statistical guarantee. The model
uses one effective material store, a simplification of the air and material
exchange described in the [EnergyPlus moisture buffering reference](https://bigladdersoftware.com/epx/docs/26-2/engineering-reference/effective-moisture-penetration-depth-empd.html).

Pre-steam inlet moisture already includes recovery. Wetter incoming air adds
water. Optional settings in the AppDaemon entry have these defaults.

```yaml
hapsic_diagnostics:
  # Keep the existing module, class and commissioning settings.
  forecast:
    volume_m3: 1060.5
    uptake: 12.0
    exchange_h: 3.0
    leakage_m3_h: 138.0
```

These are site assumptions. Set `exchange_h` to zero for instantaneous uptake
or `uptake` to one for air alone. Fit leakage and storage against independent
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

### What the historical replay showed

At 90 one-hour intervals of steady maximum demand, the target stayed above
the estimate. One-hour mean absolute dew point error was 0.26°F with gradual
uptake and 0.21°F with instantaneous uptake or an unchanged room dew point.
The two airflow groups contributed 85 and 5 intervals. No target crossings
occurred in this subset. These errors cannot establish equilibrium accuracy.

A longer replay found nine crossings following active steam demand. The
first six informed the three-hour exchange scenario. The remaining three
occurred on later days. Reconstructed five-second inputs used recorded state
changes, without verified offsets or source reporting times.

On those later days, 13 quarter-hourly forecasts predicted arrival within the
hour. Only four were followed by a crossing within that hour. Of ten snapshots
followed by a crossing within an hour, five had a numeric ETA in both models.
Across those five the mean absolute timing error fell from 115 to 18 minutes.
These predictions overlap, the sample is small and unmodeled moisture can
dominate a short run. **Treat the ETA as a provisional scenario.** There was
no qualified maximum-output reference to validate an unreachable decision.

For commissioning, hold out entire runs by day, airflow and inlet condition.
Score one-hour error and bias against persistence, then compare the first
predicted arrival with actual crossings separately. Check steady limits only
against sustained plateaus. Count false unreachable calls, missing coverage,
guard downtime and hard trips. Do not promote an estimate into a steam limit
without independent capacity, sensor and recovery evidence.
