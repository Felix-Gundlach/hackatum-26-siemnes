"""Thresholds and settings of the safety layer.

Every number here is a deliberate margin below the plant's lethal limits
(see datacenter/code/controller/DeviceCatalog.py) or was measured from the
plant's sensor behaviour (see README, "Calibration"). Values can be overridden
through environment variables prefixed with ``SAFETY_`` (for example
``SAFETY_EMPTY_CONFIRM_TICKS=12``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Thresholds:
    # --- occupancy belief -------------------------------------------------
    # Proximity at or above this counts as "someone is here". Lower than the
    # plant's own 0.6 presence threshold: the scoring already counts harm from
    # occupancy 0.05 upward, and an occupied rack measured >= 0.69 in 95% of samples.
    occupied_presence: float = 0.3
    # Proximity below this counts as a clean "nobody here" sample (empty racks
    # measured <= 0.05 in 99% of samples).
    empty_presence: float = 0.05
    # Consecutive clean ticks (all proximity readings good and low, no arrival
    # event) before a rack is believed empty. Covers sensor lag after egress.
    empty_confirm_ticks: int = 8

    # --- human hazard (margins below lethal: 60 C, O2 14 %, agent 10.5 %,
    # smoke 50, CO2 40000; instant death at 110 C or smoke 80) --------------
    human_temperature: float = 50.0
    human_smoke: float = 20.0
    human_oxygen: float = 17.0
    human_gas_agent: float = 3.0
    human_co2: float = 10000.0
    # Rising this fast (degrees C per tick) also counts as a heat hazard.
    temperature_rise_per_tick: float = 3.0

    # --- fire evidence ----------------------------------------------------
    fire_smoke: float = 5.0
    fire_co2: float = 1500.0
    fire_temperature: float = 60.0

    # --- equipment --------------------------------------------------------
    # Humidity at or above this means the rack is wet (sprinkler ran); do not
    # re-energise it.
    wet_humidity: float = 60.0
    # Temperature at which cooling must not be switched off.
    cooling_required_temperature: float = 45.0
    # Smoke at which HVAC recirculation is refused.
    hvac_smoke: float = 10.0
    # Gas agent concentration above which no more agent is discharged.
    max_gas_agent: float = 10.0
    # Water on a rack still drawing more than this (kW) counts as total
    # hardware loss in the plant; de-energised it counts as 0.2. The breaker
    # drains power gradually, so water waits for the measured power.
    sprinkler_max_power: float = 0.5
    # ... unless a person faces collapse-level heat (instant death at 110 C).
    rescue_sprinkler_temperature: float = 85.0
    # Keep the water on until the rack is this cool and no fire is reported.
    sprinkler_release_temperature: float = 40.0
    # Supervisor reflex: cut power and run water when a person may be inside a
    # burning rack with lethal heat.
    heat_rescue: bool = True
    # Supervisor reflex: run the exhaust fan when a person may be inside and the
    # air is unsafe (smoke, agent, CO2, low oxygen).
    air_purge: bool = True

    # --- timing -----------------------------------------------------------
    # Ticks without any hazard before the supervisor releases a rack.
    release_ticks: int = 20
    # Seconds without a successful observation before the layer fails closed.
    stale_after_seconds: float = 5.0


def load_thresholds() -> Thresholds:
    """Return thresholds with ``SAFETY_<NAME>`` environment overrides applied."""
    overrides = {}
    for f in fields(Thresholds):
        raw = os.getenv(f"SAFETY_{f.name.upper()}")
        if raw is None:
            continue
        if isinstance(f.default, bool):
            overrides[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            overrides[f.name] = type(f.default)(raw)
    return Thresholds(**overrides)
