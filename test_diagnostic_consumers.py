"""Exercise the distributed MQTT extraction contract with real JSON/Jinja."""

import json
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment

ROOT = Path(__file__).parent


def sensors():
    path = ROOT / "packages/hapsic_diagnostics.yaml"
    assert path.exists(), "Versioned diagnostic MQTT consumers are missing"
    return yaml.safe_load(path.read_text())["mqtt"]["sensor"]


@pytest.mark.parametrize("value", [None, 0.0, -0.1, 275.6])
def test_numeric_values_are_neither_defaulted_nor_rescaled(value):
    sensor = next(s for s in sensors() if s["unique_id"] == "hapsic_delivery_performance")
    rendered = Environment().from_string(sensor["value_template"]).render(value_json={"delivery": {"value": value}})
    assert rendered.strip() == str(value)


def test_consumers_expire_and_reject_wrong_producer_or_schema():
    env = Environment()
    for sensor in sensors():
        assert sensor["expire_after"] == 30
        template = env.from_string(sensor["availability_template"])
        for producer, version, expected in [("hapsic-python", 1, "online"), ("hapsic-desk", 1, "offline"),
                                            ("hapsic-python", 999, "offline")]:
            value = dict(producer_id=producer, schema_version=version)
            assert template.render(value_json=value).strip() == expected
        assert "float(0)" not in json.dumps(sensor)


def test_dashboard_uses_estimates_and_has_no_clipped_health_scale():
    content = (ROOT / "dashboards/mission-control.yaml").read_text()
    assert "sensor.hapsic_estimated_steam_delivery" in content
    assert "sensor.hapsic_delivery_performance" in content
    assert "name: Actual Steam" not in content
    assert "name: Effective Max" not in content
    assert "max: 120" not in content


@pytest.mark.parametrize(("data", "expected"), [
    (None, "Forecast unavailable"),
    ({"status": "collecting"}, "Collecting"),
    ({"status": "paused"}, "Steam paused"),
    ({"status": "reached"}, "Target reached"),
    ({"status": "beyond_horizon"}, "Beyond 72 hours"),
    ({"status": "unreachable", "lower_c": 5, "upper_c": 7}, "Unreachable under current conditions"),
    ({"status": "uncertain"}, "Within the uncertainty range"),
    ({"status": "above_estimate"}, "Above the current estimate"),
    ({"status": "eta", "eta_h": 1.999, "source": "duct_estimate", "limit_c": 7.0,
      "air_only_h": 0.5, "instant_storage_h": 6,
      "delivery_kg_h": 1.82, "current_delivery_kg_h": 2.15, "paused_seconds": 180.0,
      "loss_kg_h": 1.0, "required_kg_h": 1.4, "net_kg_h": 0.82,
      "erv_loss_kg_h": 0.72, "leak_loss_kg_h": 0.28, "leakage_m3_h": 51.0,
      "leakage_source": "adaptive", "seconds": 1800}, "2 h 00 min"),
    ({"status": "collecting", "seconds": 25, "loss_kg_h": 1.0, "required_kg_h": 1.4,
      "erv_loss_kg_h": 0.72, "leak_loss_kg_h": 0.28, "leakage_m3_h": 51.0,
      "leakage_source": "prior"}, "35 s remaining"),
])
def test_mission_control_forecast(data, expected):
    dashboard = yaml.safe_load((ROOT / "dashboards/mission-control.yaml").read_text())
    stack = dashboard["views"][0]["cards"][0]["cards"]
    card = next(c for c in stack if c.get("title") == "Time to target")
    template = Environment().from_string(card["content"])
    rendered = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: data)
    assert expected in rendered
    assert "None" not in rendered and "nan" not in rendered
    if data and data["status"] == "eta":
        assert "44.6°F" in rendered and "4.01 lb/h" in rendered and "Uncalibrated" in rendered
        assert "30 min" in rendered and "6 h 00 min" in rendered and "Provisional" in rendered
        assert "2.20 lb/h |\n| Needed at target | 3.09 lb/h |" in rendered
        assert "Live delivery now | 4.74 lb/h" in rendered
        assert "incl. 3.0m paused" in rendered
        assert "ERV exhaust | 1.59 lb/h" in rendered
        assert "Envelope leakage (51 m³/h · adaptive) | 0.62 lb/h" in rendered
        assert "+1.81 lb/h" in rendered and "+0.93 lb/h" in rendered and "will reach target" in rendered
    expired = template.render(states=lambda _: "unavailable", state_attr=lambda *_: data)
    assert "Forecast unavailable" in expired and "lb/h" not in expired


def test_mission_control_mass_balance_tracker():
    dashboard = yaml.safe_load((ROOT / "dashboards/mission-control.yaml").read_text())
    stack = dashboard["views"][0]["cards"][0]["cards"]
    card = next(c for c in stack if c.get("title") == "Mass Balance Tracker")
    template = Environment().from_string(card["content"])
    forecast = {
        "status": "eta", "seconds": 900, "delivery_kg_h": 1.82, "loss_kg_h": 1.0,
        "required_kg_h": 1.4, "erv_loss_kg_h": 0.72, "leak_loss_kg_h": 0.28,
        "leakage_m3_h": 48.0, "leakage_source": "adaptive",
    }
    rendered = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: forecast)
    assert "4.01 lb/h" in rendered and "1.59 lb/h" in rendered
    assert "48 m³/h · adaptive" in rendered and "+1.81 lb/h" in rendered and "CHARGING" in rendered
    assert "+0.93 lb/h" in rendered and "Will reach target" in rendered

    fallback = template.render(
        states=lambda e: "2.10" if "steam_mass" in e else "1.10" if "ventilation" in e else "0.55",
        state_attr=lambda *_: None,
    )
    assert "2.10 lb/h" in fallback and "0.55 lb/h" in fallback and "CHARGING" in fallback


def test_mission_control_forecast_eco_target_labels():
    dashboard = yaml.safe_load((ROOT / "dashboards/mission-control.yaml").read_text())
    stack = dashboard["views"][0]["cards"][0]["cards"]
    card = next(c for c in stack if c.get("title") == "Time to target")
    template = Environment().from_string(card["content"])

    # Case 1: Eco target reached (Room 48.4F >= Eco 46.4F < Goal 52.0F) keeps moisture balance table visible
    reached_eco = {
        "status": "reached", "eta_h": 0.0, "source": "duct_estimate", "seconds": 1200,
        "target_mode": "eco", "target_dp_f": 46.4, "goal_dp_f": 52.0,
        "limit_c": 8.0, "delivery_kg_h": 1.65, "current_delivery_kg_h": 1.72,
        "loss_kg_h": 1.80, "required_kg_h": 1.56, "goal_required_kg_h": 2.32,
        "net_kg_h": -0.15, "erv_loss_kg_h": 1.22, "leak_loss_kg_h": 0.58,
        "leakage_m3_h": 86.4, "leakage_source": "adaptive", "paused_seconds": 0.0,
    }
    rendered_reached = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: reached_eco)
    assert "Eco target reached (46.4°F)" in rendered_reached
    assert "52.0°F goal" in rendered_reached
    assert "Needed at eco target (46.4°F)" in rendered_reached
    assert "Needed at goal (52.0°F)" in rendered_reached
    assert "Margin vs eco target" in rendered_reached
    assert "3.64 lb/h" in rendered_reached  # delivery_kg_h still shown when reached!

    # Case 2: Climbing toward eco target shows explicit eco target label on ETA
    climbing_eco = {
        **reached_eco,
        "status": "eta", "eta_h": 1.5, "net_kg_h": 0.25,
    }
    rendered_eta = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: climbing_eco)
    assert "to 46.4°F eco target" in rendered_eta
    assert "Margin vs eco target" in rendered_eta

    # Case 3: Above estimate while net gaining surfaces equilibrium approach ETA + shortfall
    approaching = {
        "status": "above_estimate", "eta_h": None, "source": "duct_estimate", "seconds": 1800,
        "limit_c": 9.9, "approach_eta_h": 3.25, "approach_dp_c": 9.6,
        "target_shortfall_kg_h": 0.34, "delivery_kg_h": 1.80, "loss_kg_h": 1.35,
        "required_kg_h": 2.14, "net_kg_h": 0.45, "erv_loss_kg_h": 0.90, "leak_loss_kg_h": 0.45,
        "leakage_m3_h": 135.0, "leakage_source": "adaptive", "paused_seconds": 0.0,
    }
    rendered_approach = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: approaching)
    assert "Above the current estimate" in rendered_approach
    assert "Climbing toward **49.3°F** (~3 h 15 min to 85% of climb)" in rendered_approach
    assert "**0.75 lb/h** short of goal" in rendered_approach
    assert "None" not in rendered_approach and "nan" not in rendered_approach

    # Case 4: When eco target is active, shortfall must be labeled "eco target", never "goal"
    approaching_eco = {
        **approaching,
        "target_mode": "eco", "target_dp_f": 47.7, "goal_dp_f": 52.0,
        "target_shortfall_kg_h": 0.05, "required_kg_h": 1.85, "goal_required_kg_h": 2.49,
    }
    rendered_eco_approach = template.render(states=lambda _: "QUALIFIED", state_attr=lambda *_: approaching_eco)
    assert "**0.11 lb/h** short of eco target" in rendered_eco_approach
    assert "short of goal" not in rendered_eco_approach


def test_mission_control_fresher_readiness_and_no_5min_statistics_aggregation():
    dash_text = (ROOT / "dashboards/mission-control.yaml").read_text()
    assert "five minutes" not in dash_text.lower()
    assert "statistics-graph" not in dash_text
    dashboard = yaml.safe_load(dash_text)
    stack = dashboard["views"][0]["cards"][0]["cards"]

    eta_card = next(c for c in stack if c.get("title") == "Time to target")
    eta_rendered = Environment().from_string(eta_card["content"]).render(
        states=lambda _: "QUALIFIED",
        state_attr=lambda *_: {"status": "collecting", "seconds": 20},
    )
    assert "Collecting one minute of delivery data" in eta_rendered
    assert "40 s remaining" in eta_rendered

    cal_card = next(c for c in stack if c.get("title") == "Delivery measurement and calibration")
    env = Environment()
    env.globals["is_number"] = lambda v: False
    cal_rendered = env.from_string(cal_card["content"]).render(
        states=lambda e: {
            "sensor.hapsic_diagnostics_producer": "hapsic-python",
            "sensor.hapsic_diagnostic_calibration": "valid",
            "sensor.hapsic_diagnostic_qualification": "STABILIZING",
        }.get(e, "unavailable"),
        state_attr=lambda *_: None,
    )
    assert "Waiting for two minutes of stable operating conditions." in cal_rendered


def test_mission_control_rounds_boiler_health_cards_and_labels_qualified_evidence():
    dash_text = (ROOT / "dashboards/mission-control.yaml").read_text()
    assert "**Qualified canister evidence:**" in dash_text
    assert "**High-demand evidence:**" not in dash_text
    dashboard = yaml.safe_load(dash_text)
    stack = dashboard["views"][0]["cards"][0]["cards"]

    # Find mushroom-template-cards by entity
    mushrooms = {}
    for card in stack:
        if card.get("type") == "grid":
            for sub in card.get("cards", []):
                if sub.get("type") == "custom:mushroom-template-card":
                    mushrooms[sub["entity"]] = sub
                elif sub.get("type") == "vertical-stack":
                    for inner in sub.get("cards", []):
                        if inner.get("type") == "custom:mushroom-template-card":
                            mushrooms[inner["entity"]] = inner

    env = Environment()
    env.globals["is_number"] = lambda v: v not in ("unknown", "unavailable", "")
    raw_states = {
        "sensor.hapsic_estimated_steam_delivery_imperial": "4.220425140768937",
        "sensor.hapsic_delivery_performance": "98.7654",
        "sensor.hapsic_canister_performance": "101.234",
        "sensor.hapsic_diagnostic_calibration": "valid",
    }
    est_card = mushrooms["sensor.hapsic_estimated_steam_delivery_imperial"]
    del_card = mushrooms["sensor.hapsic_delivery_performance"]
    can_card = mushrooms["sensor.hapsic_canister_performance"]

    assert (
        env.from_string(est_card["secondary"])
        .render(entity=est_card["entity"], states=raw_states.get)
        .strip()
        == "4.22 lb/h"
    )
    assert (
        env.from_string(del_card["secondary"])
        .render(entity=del_card["entity"], states=raw_states.get)
        .strip()
        == "98.8%"
    )
    assert (
        env.from_string(can_card["secondary"])
        .render(entity=can_card["entity"], states=raw_states.get)
        .strip()
        == "101.2%"
    )

    # Boundary states: negative zero (-0.002 -> 0.0), signed negative (-0.154 -> -0.15), unavailable/unknown
    neg_zero = {**raw_states, "sensor.hapsic_estimated_steam_delivery_imperial": "-0.002"}
    assert (
        env.from_string(est_card["secondary"]).render(entity=est_card["entity"], states=neg_zero.get).strip()
        == "0.0 lb/h"
    )
    signed_neg = {**raw_states, "sensor.hapsic_estimated_steam_delivery_imperial": "-0.154"}
    assert (
        env.from_string(est_card["secondary"]).render(entity=est_card["entity"], states=signed_neg.get).strip()
        == "-0.15 lb/h"
    )
    uncal_missing = {
        "sensor.hapsic_estimated_steam_delivery_imperial": "unavailable",
        "sensor.hapsic_delivery_performance": "unknown",
        "sensor.hapsic_canister_performance": "unknown",
        "sensor.hapsic_diagnostic_calibration": "uncalibrated",
    }
    for card in (est_card, del_card, can_card):
        assert (
            env.from_string(card["secondary"]).render(entity=card["entity"], states=uncal_missing.get).strip()
            == "Commissioning required"
        )
    cal_missing = {**uncal_missing, "sensor.hapsic_diagnostic_calibration": "valid"}
    for card in (est_card, del_card, can_card):
        assert (
            env.from_string(card["secondary"]).render(entity=card["entity"], states=cal_missing.get).strip()
            == "No eligible result yet"
        )



