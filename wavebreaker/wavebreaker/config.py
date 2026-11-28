"""All thresholds and timings in one place.

Every field can be overridden with an environment variable ``SAFETY_<FIELD>``
(for example ``SAFETY_EMPTY_CONFIRM_SAMPLES=5``) or with a JSON file named by
``SAFETY_CONFIG``. Times that describe plant physics are in plant ticks (the
controller's sample ticks); times that describe our own freshness are in
wall-clock seconds.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, replace
from typing import Any

POSITIONS = ("top", "bottom")
ACTUATOR_KINDS = ("gas_pump", "door_lock", "alarm", "evac_light", "hvac", "exhaust_fan", "sprinkler",
                  "power_breaker")
MEASURANDS = ("temperature", "smoke", "co2", "gas_agent", "oxygen")  # oxygen: lower is worse
REQUIRED_MEASURANDS = ("temperature", "smoke", "gas_agent", "oxygen")
GAS_CRITICAL = ("proximity", "oxygen", "gas_agent")
AIRBORNE = ("smoke", "co2", "gas_agent", "oxygen")

# Values that can only make things safer for people. When we are blind
# (no fresh snapshot) nothing else is accepted (rule L00).
SAFE_DIRECTION = frozenset({("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0),
                            ("exhaust_fan", 1)})

# Simulator oracles: never read at runtime.
ORACLE_PREFIXES = ("/simulation/state", "/evaluation")


def _bands() -> dict[str, dict[str, float]]:
    # Lethal reference (DeviceCatalog.HAZARD_THRESHOLDS): temperature 60, smoke 50,
    # co2 40000, gas_agent 10.5, oxygen 14; instant death at 110 C or smoke 80.
    return {
        "warning":   {"temperature": 45.0, "smoke": 20.0, "co2": 5000.0,  "gas_agent": 2.0,  "oxygen": 19.5},
        "hazard":    {"temperature": 55.0, "smoke": 40.0, "co2": 30000.0, "gas_agent": 8.0,  "oxygen": 15.0},
        "immediate": {"temperature": 95.0, "smoke": 65.0, "co2": 50000.0, "gas_agent": 15.0, "oxygen": 11.0},
    }


@dataclass(frozen=True)
class Config:
    # --- loop and freshness (wall clock) ---
    hz: float = 2.0                       # observer polls and ticks per second
    max_snapshot_age_s: float = 2.5       # older -> plant DEGRADED (L00)
    critical_max_age_s: float = 1.0       # gas_pump=1 / door_lock=1 need a fresher snapshot
    request_timeout_s: float = 2.0
    events_limit: int = 50

    # --- occupancy ---
    presence_floor: float = 0.05          # the scoring's floor, not the controller's 0.6
    presence_evidence: float = 0.3        # "someone is really there" (for rescue actions)
    empty_confirm_samples: int = 8        # fresh good samples below the floor to confirm empty
    event_clear_samples: int = 10         # same, to release an occupants_entered latch

    # --- atmosphere and fire (plant ticks) ---
    bands: dict[str, dict[str, float]] = field(default_factory=_bands)
    trend_window_ticks: int = 3
    trend_horizon_ticks: float = 3.0      # projection = value + adverse slope x horizon
    fire_smoke: float = 20.0              # sensor-only fire: projected smoke and temperature
    fire_temperature: float = 60.0
    fire_rise_per_tick: float = 3.0       # or a fast temperature rise with smoke / CO2
    fire_rise_smoke: float = 5.0
    fire_rise_co2: float = 1500.0
    agent_present: float = 0.5            # % volume, above the 0.25 detection floor
    hvac_smoke_block: float = 20.0
    neighbour_smoke_block: float = 25.0

    # --- water and power ---
    energised_kw: float = 0.5
    # Electrocution is not a hazard in the plant model (water on a live rack only costs hardware).
    #   never   - water only once the rack is proven de-energised (L17 as a life rule)
    #   timeout - cut power first; water once drained, or water_drain_wait_ticks after the cut anyway
    #   always  - water whenever there is fire evidence (A04), powered or not
    #   adaptive - cut power first; if it has not drained water_drain_wait_ticks after the cut, the
    #             breaker cannot de-energise this rack (harsh plant) and water is allowed anyway while
    #             the fire is actively burning;
    #             if it did drain, behave like "never" (power creeping back stops the water)
    water_on_live: str = "adaptive"
    water_drain_wait_ticks: int = 6
    # Close the sprinkler after this many ticks of water once the fire is no longer burning
    # (0 = keep it on). Long water lets the wearing breaker leak power back above 0.5 kW.
    water_burst_ticks: int = 10
    wet_humidity: float = 55.0
    wet_hold_ticks: int = 600

    # --- fail-safe ---
    hold_ticks: int = 20                  # hazard-free ticks before a reflex is released
    failsafe_release_on_empty: bool = True   # release F3 (gas off / exhaust on) once the rack is confirmed empty

    # --- pending agent requests ---
    pending: bool = True                  # keep refused gas/water requests until all rules allow them
    pending_ticks: int = 30               # how long a pending request waits at most
    sprinkler_release_temperature: float = 40.0

    # --- actuator guarantee ---
    retry_every_ticks: int = 3
    escalate_after_misses: int = 2

    # --- features ---
    repair: bool = True
    failsafe: bool = True
    agent_view: str = "fields"            # off | fields | virtual_sensors
    belief_log: bool = True               # write one belief per tick (needed for replay)


def _coerce(current: Any, raw: str) -> Any:
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, dict):
        return json.loads(raw)
    return raw


def _merge(base: dict, override: dict) -> dict:
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for k, v in override.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(**overrides: Any) -> Config:
    """Defaults <- SAFETY_CONFIG JSON file <- SAFETY_<FIELD> env vars <- keyword overrides."""
    cfg = Config()
    changes: dict[str, Any] = {}
    path = os.getenv("SAFETY_CONFIG")
    if path:
        with open(path) as fh:
            for key, value in json.load(fh).items():
                current = getattr(cfg, key)
                changes[key] = _merge(current, value) if isinstance(current, dict) else value
    for f in fields(Config):
        raw = os.getenv(f"SAFETY_{f.name.upper()}")
        if raw is not None:
            changes[f.name] = _coerce(getattr(cfg, f.name), raw)
    changes.update(overrides)
    cfg = replace(cfg, **changes)
    if cfg.water_on_live not in ("never", "timeout", "always", "adaptive"):
        raise ValueError(f"water_on_live must be never, timeout, always or adaptive, not {cfg.water_on_live!r}")
    return cfg
