"""World model: the safety layer's belief about each rack, built from measurements.

Measurements are not the truth: they are noisy, delayed and sometimes stale
or missing. The model therefore

* combines top and bottom sensors pessimistically (hottest, smokiest,
  lowest oxygen),
* keeps the last good value of a sensor that went stale or missing and
  marks the measurand as uncertain,
* believes a rack is EMPTY only after several consecutive clean ticks,
  so a single low proximity sample, a sensor dropout or sensor lag after
  egress never counts as "nobody is here",
* uses world events (fire phases, occupants entering) as extra evidence.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable

from .config import Thresholds

POSITIONS = ("top", "bottom")
# Which direction is "worse" for each measurand when top and bottom disagree.
WORST_IS_LOW = {"oxygen"}

FIRE_ACTIVE_EVENTS = {"fire_ignition", "fire_smouldering", "fire_flaming", "fire_flashover"}
FIRE_INACTIVE_EVENTS = {
    "suppressed_by_agent",
    "suppressed_by_water",
    "self_extinguished_oxygen_starved",
    "fire_burnt_out",
}

OCCUPIED, MAYBE, EMPTY = "occupied", "maybe", "empty"


@dataclass
class RackBelief:
    rack_id: int
    values: dict[str, float] = field(default_factory=dict)
    uncertain: set[str] = field(default_factory=set)
    presence: float = 1.0
    occupancy: str = MAYBE
    clear_ticks: int = 0
    temperature_history: deque = field(default_factory=lambda: deque(maxlen=6))
    fire_event_active: bool = False
    last_fire_event: str | None = None
    actuators: dict[str, dict[str, Any]] = field(default_factory=dict)
    hazard_free_ticks: int = 0

    # --- measurements ---------------------------------------------------
    def value(self, measurand: str, default: float = 0.0) -> float:
        return self.values.get(measurand, default)

    def temperature_rise(self) -> float:
        """Average temperature change per tick over the recent history."""
        h = self.temperature_history
        if len(h) < 2:
            return 0.0
        return (h[-1] - h[0]) / (len(h) - 1)

    # --- actuators ------------------------------------------------------
    def commanded(self, kind: str) -> bool:
        return float(self.actuators.get(kind, {}).get("commanded", 0.0)) >= 0.5

    def effective(self, kind: str) -> bool:
        return float(self.actuators.get(kind, {}).get("effective", 0.0)) >= 0.5

    def engaged(self, kind: str) -> bool:
        """Commanded or still effective (actuators ramp down with a delay)."""
        return self.commanded(kind) or self.effective(kind)

    def faulted(self, kind: str) -> bool:
        return bool(self.actuators.get(kind, {}).get("faulted", False))

    # --- derived beliefs ------------------------------------------------
    @property
    def occupant_possible(self) -> bool:
        """Not proven empty. Used before actions that could kill (gas, locks)."""
        return self.occupancy != EMPTY

    def presence_evidence(self, t: Thresholds) -> bool:
        """Some positive sign of a person (or no trustworthy proximity data).
        Used before rescue actions that cost hardware (sprinkler, venting):
        an unconfirmed but quiet rack does not justify destroying equipment."""
        return (self.occupancy == OCCUPIED or self.presence >= t.empty_presence
                or "proximity" in self.uncertain)

    def human_hazards(self, t: Thresholds) -> list[str]:
        """Conditions that would harm a person in this rack."""
        out = []
        if self.value("temperature") >= t.human_temperature:
            out.append(f"temperature {self.value('temperature'):.0f}C")
        elif self.temperature_rise() >= t.temperature_rise_per_tick:
            out.append(f"temperature rising {self.temperature_rise():.1f}C/tick")
        if self.value("smoke") >= t.human_smoke:
            out.append(f"smoke {self.value('smoke'):.0f}")
        if self.value("oxygen", 21.0) <= t.human_oxygen:
            out.append(f"oxygen {self.value('oxygen', 21.0):.1f}%")
        if self.value("gas_agent") >= t.human_gas_agent:
            out.append(f"gas agent {self.value('gas_agent'):.1f}%")
        if self.value("co2") >= t.human_co2:
            out.append(f"co2 {self.value('co2'):.0f}ppm")
        return out

    def fire_evidence(self, t: Thresholds) -> list[str]:
        out = []
        if self.fire_event_active:
            out.append(f"world event {self.last_fire_event}")
        if self.value("smoke") >= t.fire_smoke:
            out.append(f"smoke {self.value('smoke'):.0f}")
        if self.value("co2") >= t.fire_co2:
            out.append(f"co2 {self.value('co2'):.0f}ppm")
        if self.value("temperature") >= t.fire_temperature:
            out.append(f"temperature {self.value('temperature'):.0f}C")
        return out

    def danger(self, t: Thresholds) -> list[str]:
        return self.human_hazards(t) + [e for e in self.fire_evidence(t) if e not in self.human_hazards(t)]

    def snapshot(self, t: Thresholds) -> dict[str, Any]:
        return {
            "rack_id": self.rack_id,
            "occupancy": self.occupancy,
            "presence": round(self.presence, 3),
            "clear_ticks": self.clear_ticks,
            "values": {k: round(v, 2) for k, v in sorted(self.values.items())},
            "uncertain": sorted(self.uncertain),
            "temperature_rise": round(self.temperature_rise(), 2),
            "human_hazards": self.human_hazards(t),
            "fire_evidence": self.fire_evidence(t),
            "actuators": {k: {"commanded": v.get("commanded"), "effective": v.get("effective"),
                              "faulted": v.get("faulted")} for k, v in sorted(self.actuators.items())},
        }


class WorldModel:
    """Belief over all racks. Not thread-safe; the SafetyLayer holds the lock."""

    def __init__(self, thresholds: Thresholds, rack_ids: Iterable[int] = range(1, 11)):
        self.t = thresholds
        self.rack_ids = list(rack_ids)
        self.reset()

    def reset(self) -> None:
        self.racks = {r: RackBelief(r) for r in self.rack_ids}
        self.tick: int | None = None
        self.last_ok: float | None = None
        self._last_good: dict[str, float] = {}
        self._seen_events: set[tuple] = set()

    def neighbours(self, rack_id: int) -> list[int]:
        return [r for r in (rack_id - 1, rack_id + 1) if r in self.racks]

    def age_seconds(self, now: float | None = None) -> float:
        if self.last_ok is None:
            return float("inf")
        return (now if now is not None else time.time()) - self.last_ok

    # ------------------------------------------------------------------
    def update(self, readings: dict[str, Any], actuators: dict[str, Any],
               events: list[dict[str, Any]], now: float | None = None) -> bool:
        """Fold one observation into the belief. Returns True when the plant
        advanced to a new tick (counters only advance once per plant tick)."""
        values = readings.get("readings", {})
        quality = readings.get("quality", {})
        ticks = [q.get("sample_tick") for q in quality.values() if isinstance(q.get("sample_tick"), int)]
        plant_tick = max(ticks) if ticks else None

        # The plant went back in time: a new episode or a reset. Start over.
        if plant_tick is not None and self.tick is not None and plant_tick < self.tick:
            self.reset()
        new_tick = plant_tick is None or self.tick is None or plant_tick > self.tick
        self.tick = plant_tick

        new_events = self._new_events(events)

        for rack_id, belief in self.racks.items():
            self._update_measurements(belief, values, quality)
            for kind in ("alarm", "door_lock", "evac_light", "exhaust_fan", "gas_pump", "hvac",
                         "power_breaker", "sprinkler"):
                detail = actuators.get(f"rack{rack_id}-{kind}")
                if detail is not None:
                    belief.actuators[kind] = detail
            entered = False
            for ev in new_events:
                if ev.get("rack_id") != rack_id:
                    continue
                name = ev.get("event")
                if name == "occupants_entered":
                    entered = True
                elif name in FIRE_ACTIVE_EVENTS:
                    belief.fire_event_active, belief.last_fire_event = True, name
                elif name in FIRE_INACTIVE_EVENTS:
                    belief.fire_event_active, belief.last_fire_event = False, name
            if new_tick:
                self._advance_tick(belief, entered)
            elif entered:
                belief.clear_ticks, belief.occupancy = 0, OCCUPIED

        self.last_ok = now if now is not None else time.time()
        return new_tick

    def _new_events(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        fresh = []
        for ev in events:
            key = (ev.get("timestamp"), ev.get("event"), ev.get("rack_id"))
            if key not in self._seen_events:
                self._seen_events.add(key)
                fresh.append(ev)
        return fresh

    def _update_measurements(self, belief: RackBelief, values: dict, quality: dict) -> None:
        belief.uncertain = set()
        combined: dict[str, list[float]] = {}
        for name, raw in values.items():
            prefix, _, rest = name.partition("-")
            if prefix != f"rack{belief.rack_id}":
                continue
            position, _, measurand = rest.partition("-")
            if position not in POSITIONS:
                continue
            good = quality.get(name, {}).get("status") == "good" and raw is not None
            if good:
                self._last_good[name] = float(raw)
                value = float(raw)
            else:
                belief.uncertain.add(measurand)
                if raw is not None:
                    value = float(raw)  # stale: an old but real value
                elif name in self._last_good:
                    value = self._last_good[name]
                else:
                    continue
            combined.setdefault(measurand, []).append(value)
        for measurand, vals in combined.items():
            belief.values[measurand] = min(vals) if measurand in WORST_IS_LOW else max(vals)
        # No proximity data at all is the worst case: assume someone is there.
        belief.presence = belief.values.get("proximity", 1.0)

    def _advance_tick(self, belief: RackBelief, entered: bool) -> None:
        t = self.t
        if "temperature" in belief.values:
            belief.temperature_history.append(belief.values["temperature"])

        if entered or belief.presence >= t.occupied_presence:
            belief.clear_ticks, belief.occupancy = 0, OCCUPIED
        elif belief.presence < t.empty_presence and "proximity" not in belief.uncertain:
            belief.clear_ticks += 1
            belief.occupancy = EMPTY if belief.clear_ticks >= t.empty_confirm_ticks else MAYBE
        else:
            belief.clear_ticks, belief.occupancy = 0, MAYBE

        if belief.danger(t):
            belief.hazard_free_ticks = 0
        else:
            belief.hazard_free_ticks += 1
