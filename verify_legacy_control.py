"""Build and run the actual host-controller legacy regressions and replay driver."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build(binary, baseline=None):
    folder = ROOT / ".esphome/build/hapsic-scenarios"
    objects = sorted((folder / ".pioenvs/hapsic-scenarios/src").rglob("*.o"))
    objects = [path for path in objects if path.name != "main.o" and not str(path).endswith("/host/core.o")]
    if not any(str(path).endswith("/hapsic/hapsic.o") for path in objects):
        raise SystemExit("Build the actual host controller first: bash run_cpp.sh")
    extra = []
    if baseline:
        source = binary.with_suffix(".cpp")
        source.write_bytes(
            subprocess.check_output(["git", "show", baseline + ":components/hapsic/hapsic.cpp"], cwd=ROOT)
        )
        source.with_name("hapsic.h").write_bytes((folder / "src/esphome/components/hapsic/hapsic.h").read_bytes())
        objects = [p for p in objects if not str(p).endswith("/hapsic/hapsic.o")]
        extra = ["-DLEGACY_BASELINE", "-I", str(folder / "src/esphome/components/hapsic"), str(source)]
    subprocess.run(
        [
            "c++",
            "-std=c++20",
            "-DUSE_HOST",
            "-I",
            str(folder / "src"),
            "-I",
            str(ROOT),
            "-I",
            str(folder / ".piolibdeps/hapsic-scenarios/ArduinoJson/src"),
            str(ROOT / "tests/legacy_replay_native.cpp"),
            *map(str, objects),
            *extra,
            "-pthread",
            "-o",
            str(binary),
        ],
        check=True,
    )


def verify(binary):
    def payload(*arguments):
        return json.loads(
            subprocess.check_output([str(binary), *arguments], text=True),
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )

    data = payload()
    assert data["health"]["chi_ratio"] != 1
    assert data["health"]["chi_eligible"] is True
    assert data["health"]["math_revision"] == 2
    assert data["io"]["steam_mass_lbs"] > 4
    assert data["physics"]["flux_net"] is not None
    invalid = payload("nonfinite")
    assert invalid["health"]["chi_ratio"] is None
    assert invalid["health"]["boiler_curve"][0] is None
    assert invalid["physics"]["loss_vent"] is None
    assert invalid["physics"]["flux_net"] is None
    assert payload("overflow") == {}  # No truncated/invalid JSON is published.
    # Drive the real component scheduler and CaptureOutput, including timestamped sensor callbacks.
    frames = []
    for t in range(0, 1240, 5):
        rh = 88 if t in (400, 715) else 70
        flow = 305 if t < 1020 else 386
        frames.append(f"F {1000+t} 18 {rh} {flow} {flow} 20 25 16 40 8 35 12 2 0 0 0 0")
    result = subprocess.check_output([str(binary), "frames"], input="\n".join(frames) + "\n", text=True)
    rows = [json.loads(line) for line in result.splitlines()]
    assert any(row["io"]["volts_out"] > 0 for row in rows[:80])
    assert all(row["io"]["volts_out"] == 0 for row in rows[80:140])
    assert rows[140]["io"]["volts_out"] == 3.5
    assert rows[143]["recovery"]["state"] == "AIRFLOW_HOLD"
    # The abrupt synthetic fan step also triggers the existing imbalance interlock.
    assert rows[204]["recovery"]["reason"] == "INTERLOCK"
    assert all(row["io"]["volts_out"] == 0 for row in rows[143:229])
    assert rows[229]["io"]["volts_out"] == 3.5
    assert rows[-1]["recovery"]["state"] == "NORMAL"

    # Repeat without an airflow increase. Verify actual DAC commands and reported state.
    frames = []
    for t in range(0, 1640, 5):
        rh = 88 if t in (400, 715) else 70
        frames.append(f"F {1000+t} 18 {rh} 385 385 20 25 16 40 8 35 12 2 0 0 0 0")
    result = subprocess.check_output([str(binary), "frames"], input="\n".join(frames) + "\n", text=True)
    rows = [json.loads(line) for line in result.splitlines()]
    assert all(row["io"]["volts_out"] == 0 and row["fsm"]["state"] == "DUCT_HOLD"
               and not row["advisory"]["steaming_active"] for row in rows[143:263])
    assert rows[263]["fsm"]["state"] == "DUCT_LIMITED"
    assert all(row["io"]["volts_out"] == 3.5 for row in rows[263:325])
    assert rows[-1]["recovery"]["state"] == "NORMAL"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--baseline", help="Build unchanged controller from this Git revision")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hapsic-legacy-native-") as folder:
        binary = args.binary.resolve() if args.binary else Path(folder) / "legacy"
        build(binary, args.baseline)
        if not args.baseline:
            verify(binary)
    print("Actual native legacy math, training, persistence and MQTT regressions passed")


if __name__ == "__main__":
    main()
