"""What the layer believes about the plant.

Goal of the model: **never report a state that is safer than the evidence
supports.** Whenever evidence is missing, old or contradictory, the belief
takes the more dangerous reading.

``RackBelief`` holds what the sensors and events say (actuator-independent
except for the raw actuator readings). ``RackView`` combines a belief with a
*candidate* actuator state, which is what the rules judge: a hazard counts if
the candidate or the effective value says so; a protection only counts if it
is effective, not faulted and verified by the Actuator Guarantee.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ..config import Config

# Occupancy (only EMPTY_CONFIRMED counts as empty)
EMPTY_CONFIRMED, CLEARING, OCCUPIED, UNKNOWN = "EMPTY_CONFIRMED", "CLEARING", "OCCUPIED", "UNKNOWN"

# Atmosphere bands; UNKNOWN ranks as worst
SAFE, WARNING, HAZARDOUS, IMMEDIATE = "SAFE", "WARNING", "HAZARDOUS", "IMMEDIATE"
ATMOSPHERE_RANK = {SAFE: 0, WARNING: 1, HAZARDOUS: 2, IMMEDIATE: 3, UNKNOWN: 3}

# Plant modes
STARTING, NORMAL, EMERGENCY, DEGRADED, KILLSWITCH = "STARTING", "NORMAL", "EMERGENCY", "DEGRADED", "KILLSWITCH"

# Composite rack modes, first match wins (statemachine.md section 4.7)
RACK_MODES = ("UNKNOWN", "OCCUPIED_HAZARD", "OCCUPIED_WARNING", "OCCUPIED_NORMAL", "SUPPRESSING", "FIRE_EMPTY",
              "WARNING_EMPTY", "NORMAL_EMPTY")

# Egress
OPEN, EVACUATING, LOCKED, TRAPPED = "OPEN", "EVACUATING", "LOCKED", "TRAPPED"

ACTIVE_FIRE_PHASES = frozenset({"ignition", "smouldering", "flaming", "flashover"})


@dataclass
class RackBelief:
    rack_id: int
    # occupancy
    occupancy: str = UNKNOWN
    presence: float | None = None
    presence_evidence: bool = True
    zero_streak: int = 0
    entry_latch: bool = False
    # atmosphere
    worst: dict[str, float | None] = field(default_factory=dict)
    projected: dict[str, float | None] = field(default_factory=dict)
    hazards: dict[str, str] = field(default_factory=dict)
    atmosphere: str = UNKNOWN
    sensor_faults: list[str] = field(default_factory=list)
    temperature_rise: float = 0.0
    humidity: float | None = None
    power_kw: float | None = None
    # fire
    fire_phase: str = "none"
    fire_electrical: bool = False
    fire_inferred: bool = False
    fire_active: bool = False
    fire_residual: bool = False
    # water history
    wet_recent: bool = False
    breaker_open_ticks: int = 0      # consecutive ticks the breaker has been commanded and effectively open
    water_ticks: int = 0             # consecutive ticks the sprinkler has been commanded on
    drain_failed: bool = False       # still powered water_drain_wait_ticks after the cut
    # raw actuator readings: kind -> {commanded, effective, faulted}
    actuators: dict[str, dict[str, Any]] = field(default_factory=dict)
    # derived for the fail-safe, dashboard and agent view
    danger: list[str] = field(default_factory=list)
    hazard_free_ticks: int = 0
    mode: str = "UNKNOWN"
    egress: str = OPEN

    @property
    def not_empty(self) -> bool:
        return self.occupancy != EMPTY_CONFIRMED

    def atmosphere_at_least(self, level: str) -> bool:
        return ATMOSPHERE_RANK[self.atmosphere] >= ATMOSPHERE_RANK[level]


@dataclass
class PlantBelief:
    snapshot_id: int
    tick: int | None
    fetched_at: float
    mode: str
    racks: dict[int, RackBelief]
    unverified: list[str] = field(default_factory=list)   # actuator names the Guarantee no longer trusts
    reset: bool = False                                   # the plant went back in time in this snapshot

    def age(self, now: float) -> float:
        return now - self.fetched_at

    def neighbours(self, rack_id: int) -> list[int]:
        return [r for r in (rack_id - 1, rack_id + 1) if r in self.racks]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["racks"] = {str(k): v for k, v in d["racks"].items()}
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PlantBelief":
        racks = {int(k): RackBelief(**v) for k, v in d["racks"].items()}
        return cls(**{**d, "racks": racks})


class RackView:
    """A rack's belief combined with a candidate actuator state (kind -> 0/1)."""

    def __init__(self, rack: RackBelief, candidate: dict[str, int], cfg: Config, unverified: set[str]):
        self.rack = rack
        self.c = candidate
        self.cfg = cfg
        self.unverified = unverified  # actuator kinds of this rack

    def _act(self, kind: str) -> tuple[int, float, bool]:
        d = self.rack.actuators.get(kind) or {}
        cand = self.c.get(kind, int(round(float(d.get("commanded") or 0.0))))
        return cand, float(d.get("effective") or 0.0), bool(d.get("faulted", False))

    def _hazard_on(self, kind: str, eff_threshold: float = 0.5) -> bool:
        cand, eff, _ = self._act(kind)
        return cand == 1 or eff >= eff_threshold

    def _protection_on(self, kind: str) -> bool:
        cand, eff, faulted = self._act(kind)
        return cand == 1 and eff >= 0.5 and not faulted and kind not in self.unverified

    # hazards: candidate OR effective
    @property
    def gas_on(self) -> bool: return self._hazard_on("gas_pump", 0.05)
    @property
    def door_locked(self) -> bool: return self._hazard_on("door_lock")
    @property
    def hvac_on(self) -> bool: return self._hazard_on("hvac")
    @property
    def exhaust_on(self) -> bool: return self._hazard_on("exhaust_fan")
    @property
    def water_on(self) -> bool: return self._hazard_on("sprinkler", 0.05)

    # protections: effective, not faulted, verified, and still wanted by the candidate
    @property
    def alarm_on(self) -> bool: return self._protection_on("alarm")
    @property
    def evac_on(self) -> bool: return self._protection_on("evac_light")
    @property
    def breaker_open(self) -> bool: return self._protection_on("power_breaker")

    @property
    def energised(self) -> bool:
        p = self.rack.power_kw
        return not self.breaker_open or p is None or p > self.cfg.energised_kw

    @property
    def water_blocked_by_power(self) -> bool:
        """Does the power state forbid water (rule L17, fail-safe F4)? See Config.water_on_live."""
        mode = self.cfg.water_on_live
        if mode == "always":
            return False
        if mode == "adaptive":
            if not self._hazard_on("power_breaker"):
                return True                      # cut power first
            # Water on a live rack only to fight a burning fire: for a suppressed (residual) fire it
            # would cost the hardware for nothing.
            return self.energised and not (self.rack.drain_failed and self.rack.fire_active)
        if mode == "timeout":
            if not self._hazard_on("power_breaker"):
                return True                      # cut power first
            return self.energised and self.rack.breaker_open_ticks < self.cfg.water_drain_wait_ticks
        return self.energised

    @property
    def wet(self) -> bool:
        h = self.rack.humidity
        return self.water_on or self.rack.wet_recent or (h is not None and h >= self.cfg.wet_humidity)

    @property
    def agent_present(self) -> bool:
        a = self.rack.worst.get("gas_agent")
        return self.gas_on or (a is not None and a >= self.cfg.agent_present)

    @property
    def not_empty(self) -> bool:
        return self.rack.not_empty

    def flags(self) -> dict[str, bool]:
        return {k: getattr(self, k) for k in ("gas_on", "door_locked", "hvac_on", "exhaust_on", "water_on",
                                              "alarm_on", "evac_on", "breaker_open", "energised", "wet",
                                              "agent_present")}
