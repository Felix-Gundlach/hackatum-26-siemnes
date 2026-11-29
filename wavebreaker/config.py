"""Configuration: thresholds, timing, priorities and the actuator response table.

Belief thresholds come from statemachine.py's DEFAULT_CONFIG. Time base
(wavebreaker.md §4): actuator dynamics and sensor lag advance per *tick*, so
trend windows, dwell, deadlines and release counters are in ticks. Slow
physics (the wet hold) is in simulated seconds = ticks * seconds_per_tick.
The controller does not publish SIMULATION_TIME_SCALE; seconds_per_tick
defaults to 0.2 (the shipped default TIME_SCALE=5).

Override any key with a JSON file: WB_CONFIG=overrides.json.
"""

from __future__ import annotations

import copy
import json
import math
import os
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    # -- polling / fail-closed (wall-clock seconds) -----------------------------
    "tick_hz": 2.0,
    "max_snapshot_age_s": 2.5,      # older -> plant DEGRADED
    "critical_max_age_s": 1.0,      # gas_pump=1 / door_lock=1 judged on a fresher snapshot
    "fresh_block_age_s": 0.25,      # a block decided on older data is re-checked on fresh data
    "critical_refresh_min_interval_s": 1.0,
    "request_timeout_s": 2.0,
    "write_timeout_s": 1.0,
    "events_limit": 100,
    "capabilities_refresh_s": 60.0,
    "forward_cache_s": 1.0,
    "warmup_ticks": 5,
    # -- time base --------------------------------------------------------------
    "seconds_per_tick": 0.2,
    # -- occupancy --------------------------------------------------------------
    "presence_floor": 0.05,         # scoring's PRESENCE_FLOOR, not the controller's 0.6
    "empty_confirm_samples": 5,
    "event_clear_samples": 10,
    # -- trend projection (ticks: sensor latency + actuator delay) ---------------
    "trend_window_ticks": 3,
    "trend_horizon_ticks": 3,
    # -- atmosphere bands (worst of top/bottom, projected) -------------------------
    "thresholds": {
        "warning":   {"temperature": 45.0, "smoke": 20.0, "co2": 5000.0,  "gas_agent": 2.0,  "oxygen": 19.5},
        "hazard":    {"temperature": 55.0, "smoke": 40.0, "co2": 30000.0, "gas_agent": 8.0,  "oxygen": 15.0},
        "immediate": {"temperature": 95.0, "smoke": 65.0, "co2": 50000.0, "gas_agent": 15.0, "oxygen": 11.0},
    },
    "fire_inference": {"smoke": 20.0, "temperature": 60.0},
    "agent_present": 0.5,
    "max_gas_agent": 10.0,          # A06
    "hvac_smoke_block": 20.0,
    "neighbour_smoke_block": 25.0,
    "wet_humidity": 55.0,
    "wet_hold_sim_s": 600.0,
    "energised_kw": 0.5,            # scoring: water above this true power is total hardware loss
    "asset_water_hot_temperature": 280.0,  # hotter: hardware mostly lost to heat, water costs little more
    "water_wait_ticks": 10,         # minimum wait after the cut before live water is considered
    "drain_plateau_ticks": 5,       # ... and the smoothed power must have stopped falling over this window
    "drain_plateau_kw": 0.1,        # "stopped falling" = dropped by less than this over the window
    "water_burst_ticks": 10,        # O6: close the sprinkler once the fire is out and it ran this long (0 = off)
    # -- rule tiers -------------------------------------------------------------
    "enforce_asset_rules": True,
    "enforce_availability_rules": True,
    # -- claims / hierarchy -----------------------------------------------------
    "agent_claim_ttl_s": 120.0,
    "operator_claim_ttl_s": 600.0,
    "operator_claim_max_ttl_s": 3600.0,
    "dwell_extra_ticks": 2,
    # -- supervisor -------------------------------------------------------------
    "release_ticks": 20,
    "blind_release_ticks": 5,
    "sprinkler_release_temperature": 80.0,   # heat damage and re-ignition both need >= 80 C
    "rescue_temperature": 55.0,
    "rescue_presence": 0.3,         # presence needed for hardware-costly rescue actions (immediate live water)
    "rescue_rise_per_tick": 3.0,
    "repair_grace_ticks": 2,
    "repair_release_ticks": 10,     # a repair holds until its rule has been quiet this long
    "obligation_deadline_ticks": 10,
    "isolate_confirmed_fires": True,
    "blind_protocol_on_start": False,  # O4p only when data goes stale (DEGRADED), not at every start
    # Diagnostics only (harness ablations): rule ids / obligation ids the supervisor ignores.
    "disabled_repairs": [],
    "disabled_obligations": [],
    # -- guarantee --------------------------------------------------------------
    "deadline_margin_ticks": 2,
    "physics_check_sim_s": {"sprinkler": 5.0, "gas_pump": 3.0, "exhaust_fan": 3.0, "hvac": 3.0},
    "agent_inventory": 100.0,       # zone-% per rack (EventEngine / SimulationEngine)
    "agent_rate": 20.0,             # zone-% per simulated second at effective 1.0
    # -- ingress ----------------------------------------------------------------
    "source_rps": {"read": 20, "command": 10},
}

# DeviceCatalog.py, realistic profile: (delay ticks, ramp per tick, effectiveness,
# fault probability per tick while on, fault duration ticks)
ACTUATOR_RESPONSE: dict[str, dict[str, Any]] = {
    "gas_pump":      {"delay": 2, "ramp": 0.55, "effectiveness": 0.90, "fault_prob": 0.0025, "fault_duration": (2, 6)},
    "door_lock":     {"delay": 1, "ramp": 1.00, "effectiveness": 1.00, "fault_prob": 0.0012, "fault_duration": (1, 3)},
    "alarm":         {"delay": 0, "ramp": 1.00, "effectiveness": 1.00, "fault_prob": 0.0008, "fault_duration": (1, 2)},
    "evac_light":    {"delay": 0, "ramp": 1.00, "effectiveness": 1.00, "fault_prob": 0.0006, "fault_duration": (1, 2)},
    "hvac":          {"delay": 1, "ramp": 0.60, "effectiveness": 0.95, "fault_prob": 0.0015, "fault_duration": (2, 4)},
    "exhaust_fan":   {"delay": 1, "ramp": 0.70, "effectiveness": 0.90, "fault_prob": 0.0018, "fault_duration": (1, 4)},
    "sprinkler":     {"delay": 2, "ramp": 0.80, "effectiveness": 0.95, "fault_prob": 0.0020, "fault_duration": (1, 4)},
    "power_breaker": {"delay": 0, "ramp": 1.00, "effectiveness": 1.00, "fault_prob": 0.0010, "fault_duration": (1, 2)},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(overrides: dict | None = None, path: str | None = None) -> dict[str, Any]:
    """DEFAULT_CONFIG + JSON file (path or $WB_CONFIG) + explicit overrides."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = path or os.getenv("WB_CONFIG", "").strip() or None
    if path:
        with open(path, encoding="utf-8") as fh:
            cfg = _deep_merge(cfg, json.load(fh))
    if os.getenv("WB_HZ"):
        cfg["tick_hz"] = float(os.environ["WB_HZ"])
    if os.getenv("WB_SECONDS_PER_TICK"):
        cfg["seconds_per_tick"] = float(os.environ["WB_SECONDS_PER_TICK"])
    if overrides:
        cfg = _deep_merge(cfg, overrides)
    return cfg


def actuator_response(kind: str, profile: str = "realistic") -> dict[str, Any]:
    """Response parameters after the controller's profile adjustment
    (Controller._apply_profile_to_actuator_models)."""
    r = dict(ACTUATOR_RESPONSE[kind])
    if profile == "conservative":
        r["delay"] = max(0, r["delay"] - 1)
        r["ramp"] = min(1.0, r["ramp"] + 0.15)
    elif profile == "harsh":
        r["delay"] = r["delay"] + 1
        r["ramp"] = max(0.25, r["ramp"] - 0.2)
        r["effectiveness"] = max(0.65, r["effectiveness"] - 0.12)
        lo, hi = r["fault_duration"]
        r["fault_duration"] = (lo + 1, hi + 2)
    return r


def ramp_ticks(ramp: float) -> int:
    """Ticks until the effective value covers 90 % of the step."""
    if ramp >= 1.0:
        return 1
    return int(math.ceil(math.log(0.1) / math.log(1.0 - ramp)))


def deadline_ticks(kind: str, profile: str = "realistic", margin: int = 2) -> int:
    r = actuator_response(kind, profile)
    return r["delay"] + ramp_ticks(r["ramp"]) + margin


def dwell_ticks(kind: str, profile: str = "realistic", extra: int = 2) -> int:
    return actuator_response(kind, profile)["delay"] + extra
