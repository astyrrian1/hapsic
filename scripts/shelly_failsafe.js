// HAPSIC On-Device Shelly Gen3 Hardware Failsafe (Dimmer 0/1-10V PM Gen3)
//
// Layer 1 (Native Shelly firmware — configured via Light.SetConfig id=0):
//   - initial_state: "off"         -> power-loss / reboot always boots at 0 V
//   - auto_off: true               -> hardware dead-man's switch
//   - auto_off_delay: 300.0        -> cuts light:0 to 0 V if HAPSIC stops
//                                     sending its 60 s light/turn_on keepalive
//
// Layer 2 (This autonomous on-device script — enable: true on boot):
//   - Polls Shelly's locally wired Add-On duct RH probe (input:100) every 5 s.
//   - If light:0 is ON and local post-steam duct RH reaches >= 86.0% for 30 s
//     (or >= 88.0% for 10 s), immediately cuts light:0 OFF (0 V) locally,
//     even if HA / AppDaemon / Wi-Fi are offline or before auto_off expires.
//   - Thresholds sit strictly above HAPSIC's 85.75% EMA zero-volt ceiling
//     (and align with HAPSIC's 88.0% raw high-limit) so normal 3.5 V min-fire
//     operation is never disturbed.

let POLL_MS = 5000;
let HIGH_RH_PCT = 86.0;
let CRIT_RH_PCT = 88.0;
let CLEAR_RH_PCT = 84.0;
let TRIP_TICKS = 6; // 6 * 5s = 30s at >=86%, or 2 * 5s = 10s at >=88%

let highTicks = 0;

function onCutoffResult(res, errCode, errMsg) {
  if (errCode !== 0) {
    print("HAPSIC FAILSAFE: Light.Set off failed (" + errCode + "): " + errMsg);
  }
}

function checkDuctRh() {
  let inp = Shelly.getComponentStatus("input", 100);
  if (
    !inp ||
    (inp.errors && inp.errors.length > 0) ||
    typeof inp.percent !== "number" ||
    !(inp.percent >= 0 && inp.percent <= 100)
  ) {
    return;
  }

  let rh = inp.percent;
  let light = Shelly.getComponentStatus("light", 0);
  let isOn = !!(light && light.output === true);

  if (rh < CLEAR_RH_PCT) {
    highTicks = 0;
    return;
  }

  if (isOn) {
    if (rh >= CRIT_RH_PCT) {
      highTicks += 3;
    } else if (rh >= HIGH_RH_PCT) {
      highTicks += 1;
    } else if (highTicks > 0) {
      // Decay in [CLEAR_RH_PCT, HIGH_RH_PCT) deadband so isolated spikes cannot latch.
      highTicks -= 1;
    }

    if (highTicks >= TRIP_TICKS) {
      // Hold latched at TRIP_TICKS until RH actually clears below CLEAR_RH_PCT
      // so transient RPC failures or stale re-enable commands re-cut in 5 s.
      highTicks = TRIP_TICKS;
      print("HAPSIC FAILSAFE: local duct RH " + rh + "% exceeded cutoff; cutting light:0 to 0V");
      Shelly.call("Light.Set", { id: 0, on: false }, onCutoffResult);
    }
  } else if (rh < HIGH_RH_PCT && highTicks > 0) {
    highTicks -= 1;
  }
}

Timer.set(POLL_MS, true, checkDuctRh);
