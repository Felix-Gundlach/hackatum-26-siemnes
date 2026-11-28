"""Snapshot -> PlantBelief.

Ported from Felix's ``RackTracker`` (worst-case fusion, projection, bands,
entry latch, wet latch, modes, egress) plus the reset detection, presence
evidence, temperature-rise fire evidence and hazard-free counter of the first
safety-layer prototype. Counters only advance once per *plant* tick, so
polling faster than the simulation never counts a sample twice.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..config import MEASURANDS, POSITIONS, REQUIRED_MEASURANDS, Config
from ..observer import Snapshot
from .belief import (ACTIVE_FIRE_PHASES, ATMOSPHERE_RANK, CLEARING, EMERGENCY, EMPTY_CONFIRMED, EVACUATING,
                     HAZARDOUS, IMMEDIATE, LOCKED, NORMAL, OCCUPIED, OPEN, SAFE, TRAPPED, UNKNOWN, WARNING,
                     PlantBelief, RackBelief, RackView)


def band_of(cfg: Config, measurand: str, value: float | None) -> str | None:
    if value is None:
        return None
    for name, level in (("immediate", IMMEDIATE), ("hazard", HAZARDOUS), ("warning", WARNING)):
        limit = cfg.bands[name].get(measurand)
        if limit is not None and ((value <= limit) if measurand == "oxygen" else (value >= limit)):
            return level
    return SAFE


@dataclass
class _RackMemory:
    history: deque = field(default_factory=lambda: deque(maxlen=16))   # (tick, worst)
    last_good: dict[str, float] = field(default_factory=dict)
    zero_streak: int = 0
    entry_latch: bool = False
    last_water_tick: int | None = None
    hazard_free_ticks: int = 0
    breaker_open_ticks: int = 0
    water_ticks: int = 0
    drain_failed: bool = False


class Tracker:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.reset()

    def reset(self) -> None:
        self.memory: dict[int, _RackMemory] = {}
        self.tick: int | None = None
        self._seen_events: set[tuple] = set()

    # ------------------------------------------------------------------
    def update(self, snap: Snapshot, unverified: set[str] | None = None) -> PlantBelief:
        unverified = set(unverified or ())
        reset = snap.plant_tick is not None and self.tick is not None and snap.plant_tick < self.tick
        if reset:
            self.reset()
        new_tick = snap.plant_tick is None or self.tick is None or snap.plant_tick > self.tick
        if snap.plant_tick is not None:
            self.tick = snap.plant_tick

        entered, left = set(), set()
        for ev in snap.events:
            key = (ev.get("timestamp"), ev.get("event"), ev.get("rack_id"))
            if key in self._seen_events:
                continue
            self._seen_events.add(key)
            if ev.get("event") == "occupants_entered":
                entered.add(ev.get("rack_id"))
            elif ev.get("event") == "occupants_left":
                left.add(ev.get("rack_id"))

        racks: dict[int, RackBelief] = {}
        for rack_id in snap.rack_ids() or range(1, 11):
            mem = self.memory.setdefault(rack_id, _RackMemory())
            racks[rack_id] = self._rack(snap, rack_id, mem, new_tick, rack_id in entered, rack_id in left)

        rack_unverified = {r: {n.split("-", 1)[1] for n in unverified if n.startswith(f"rack{r}-")} for r in racks}
        for rack_id, rb in racks.items():
            view = RackView(rb, {}, self.cfg, rack_unverified[rack_id])
            neigh = [racks[n] for n in (rack_id - 1, rack_id + 1) if n in racks]
            rb.egress = self._egress(rb, view, racks.get(rack_id - 1), racks.get(rack_id + 1))
            rb.mode = self._mode(rb, view, any(n.fire_active for n in neigh))
            danger = []
            if rb.fire_active:
                danger.append(f"fire ({rb.fire_phase if rb.fire_phase != 'none' else 'from sensors'})")
            danger += [f"{m} {lvl}" for m, lvl in rb.hazards.items() if m != "sensor_fault"]
            if view.gas_on and rb.not_empty:
                danger.append("gas with possible occupants")
            if rb.not_empty and any(k in rack_unverified[rack_id] for k in ("alarm", "evac_light", "door_lock")):
                danger.append("egress protection failed")
            rb.danger = danger
            mem = self.memory[rack_id]
            if new_tick:
                mem.hazard_free_ticks = 0 if danger else mem.hazard_free_ticks + 1
            rb.hazard_free_ticks = mem.hazard_free_ticks

        modes = {rb.mode for rb in racks.values()}
        plant_mode = EMERGENCY if modes & {"OCCUPIED_HAZARD", "FIRE_EMPTY", "SUPPRESSING"} or any(
            rb.fire_active for rb in racks.values()) else NORMAL
        return PlantBelief(snap.id, snap.plant_tick, snap.fetched_at, plant_mode, racks, sorted(unverified), reset)

    # ------------------------------------------------------------------
    def _rack(self, snap: Snapshot, rack: int, mem: _RackMemory, new_tick: bool, entered: bool,
              left: bool) -> RackBelief:
        cfg = self.cfg
        rb = RackBelief(rack)
        faults: list[str] = []

        # Pessimistic fusion: worst of top and bottom; blind positions fall back to the last good value.
        worst: dict[str, float | None] = {}
        for m in MEASURANDS:
            good = []
            for pos in POSITIONS:
                value, status, _ = snap.sensor(rack, pos, m)
                if status == "good" and value is not None:
                    good.append(float(value))
                else:
                    faults.append(f"{pos}-{m}:{status}")
            pick = min if m == "oxygen" else max
            prev = mem.last_good.get(m)
            if len(good) == len(POSITIONS):
                worst[m] = pick(good)
                mem.last_good[m] = worst[m]
            elif good:
                worst[m] = pick(good + ([prev] if prev is not None else []))
            else:
                worst[m] = prev
        rb.worst = worst
        rb.humidity = self._max_good(snap, rack, "humidity")
        rb.power_kw = self._max_good(snap, rack, "power")

        # Projection over sensor latency + actuator delay (per plant tick).
        if new_tick:
            mem.history.append((self.tick, dict(worst)))
        projected: dict[str, float | None] = {}
        for m, value in worst.items():
            if value is None:
                projected[m] = None
                continue
            slope = self._slope(mem, m)
            projected[m] = value + (min(0.0, slope) if m == "oxygen" else max(0.0, slope)) * cfg.trend_horizon_ticks
        rb.projected = projected
        rb.temperature_rise = max(0.0, self._slope(mem, "temperature"))

        hazards: dict[str, str] = {}
        level = SAFE
        for m in MEASURANDS:
            lvl = band_of(cfg, m, projected.get(m))
            if lvl and lvl != SAFE:
                hazards[m] = lvl
                if ATMOSPHERE_RANK[lvl] > ATMOSPHERE_RANK[level]:
                    level = lvl
        if any(projected.get(m) is None for m in REQUIRED_MEASURANDS):
            level = UNKNOWN
        elif level == SAFE and any(f.split(":")[0].split("-", 1)[1] in MEASURANDS for f in faults):
            level = WARNING  # blind spot on a hazard sensor
            hazards["sensor_fault"] = WARNING
        rb.atmosphere, rb.hazards = level, hazards

        # Actuator readings.
        for name, d in snap.actuators.items():
            if name.startswith(f"rack{rack}-"):
                rb.actuators[name.split("-", 1)[1]] = {"commanded": float(d.get("commanded") or 0.0),
                                                       "effective": float(d.get("effective") or 0.0),
                                                       "faulted": bool(d.get("faulted", False))}

        if new_tick:
            br, sp = rb.actuators.get("power_breaker", {}), rb.actuators.get("sprinkler", {})
            is_open = br.get("commanded", 0.0) >= 0.5 and br.get("effective", 0.0) >= 0.5
            mem.breaker_open_ticks = mem.breaker_open_ticks + 1 if is_open else 0
            mem.water_ticks = mem.water_ticks + 1 if sp.get("commanded", 0.0) >= 0.5 else 0
            if not is_open:
                mem.drain_failed = False
            elif mem.breaker_open_ticks == cfg.water_drain_wait_ticks:
                mem.drain_failed = rb.power_kw is None or rb.power_kw > cfg.energised_kw
        rb.breaker_open_ticks, rb.water_ticks = mem.breaker_open_ticks, mem.water_ticks
        rb.drain_failed = mem.drain_failed

        # Occupancy.
        prox = [snap.sensor(rack, pos, "proximity") for pos in POSITIONS]
        for (value, status, _), pos in zip(prox, POSITIONS):
            if status != "good" or value is None:
                faults.append(f"{pos}-proximity:{status}")
        if entered:
            mem.entry_latch, mem.zero_streak = True, 0
        if left:
            mem.entry_latch = False
        values = [float(v) for v, _, _ in prox if v is not None]
        rb.presence = max(values) if values else None
        presence = 1.0 if rb.presence is None else rb.presence  # no data at all: assume someone is there

        if any(status != "good" or value is None for value, status, _ in prox):
            rb.occupancy, mem.zero_streak = UNKNOWN, 0
        elif entered or presence >= cfg.presence_floor:
            rb.occupancy, mem.zero_streak = OCCUPIED, 0
        else:
            if new_tick:
                mem.zero_streak += 1
            if mem.entry_latch and mem.zero_streak >= cfg.event_clear_samples:
                mem.entry_latch = False  # egress empties racks without an occupants_left event
            confirmed = not mem.entry_latch and mem.zero_streak >= cfg.empty_confirm_samples
            rb.occupancy = EMPTY_CONFIRMED if confirmed else CLEARING
        rb.zero_streak, rb.entry_latch = mem.zero_streak, mem.entry_latch
        rb.presence_evidence = entered or presence >= cfg.presence_evidence or (
            mem.entry_latch and rb.occupancy != EMPTY_CONFIRMED)
        rb.sensor_faults = faults

        # Fire: the controller's fire state machine, backed by sensor inference.
        fire = snap.fire_states.get(f"rack{rack}") or {}
        rb.fire_phase = str(fire.get("phase", "none"))
        rb.fire_electrical = bool(fire.get("electrical", False))
        smoke, temp, co2 = projected.get("smoke"), projected.get("temperature"), projected.get("co2")
        hot_and_smoky = smoke is not None and temp is not None and smoke >= cfg.fire_smoke and temp >= cfg.fire_temperature
        fast_rise = rb.temperature_rise >= cfg.fire_rise_per_tick and (
            (smoke or 0.0) >= cfg.fire_rise_smoke or (co2 or 0.0) >= cfg.fire_rise_co2)
        rb.fire_inferred = hot_and_smoky or fast_rise
        rb.fire_active = rb.fire_phase in ACTIVE_FIRE_PHASES or rb.fire_inferred
        rb.fire_residual = rb.fire_phase == "suppressed"

        # Wet latch, in plant ticks.
        spr = rb.actuators.get("sprinkler", {})
        if spr.get("commanded", 0.0) >= 0.5 or spr.get("effective", 0.0) > 0.05:
            mem.last_water_tick = self.tick
        rb.wet_recent = mem.last_water_tick is not None and self.tick is not None and \
            self.tick - mem.last_water_tick < cfg.wet_hold_ticks
        return rb

    @staticmethod
    def _max_good(snap: Snapshot, rack: int, kind: str) -> float | None:
        good = [float(v) for v, st, _ in (snap.sensor(rack, p, kind) for p in POSITIONS) if st == "good" and v is not None]
        return max(good) if good else None

    def _slope(self, mem: _RackMemory, m: str) -> float:
        """Change per plant tick over the trend window (0 without enough history)."""
        if not mem.history:
            return 0.0
        tick_now, now_values = mem.history[-1]
        current = now_values.get(m)
        if current is None or tick_now is None:
            return 0.0
        for t, values in mem.history:
            if t is None or values.get(m) is None:
                continue
            dt = tick_now - t
            if 0 < dt <= self.cfg.trend_window_ticks:
                return (current - values[m]) / dt
        return 0.0

    def _egress(self, rb: RackBelief, view: RackView, left: RackBelief | None, right: RackBelief | None) -> str:
        def wall(n: RackBelief | None) -> bool:
            if n is None:
                return False
            smoke = n.worst.get("smoke")
            return n.fire_active or (smoke is not None and smoke >= self.cfg.neighbour_smoke_block)
        if rb.not_empty and (view.door_locked or (wall(left) and wall(right))):
            return TRAPPED
        if view.door_locked:
            return LOCKED
        if view.alarm_on or view.evac_on:
            return EVACUATING
        return OPEN

    @staticmethod
    def _mode(rb: RackBelief, view: RackView, neighbour_fire: bool) -> str:
        if rb.occupancy == UNKNOWN or rb.atmosphere == UNKNOWN or len(rb.actuators) < 8:
            return "UNKNOWN"
        if rb.not_empty:
            if rb.atmosphere_at_least(HAZARDOUS) or rb.fire_active or view.gas_on:
                return "OCCUPIED_HAZARD"
            if (rb.atmosphere == WARNING or rb.fire_residual or view.agent_present or neighbour_fire
                    or rb.egress == TRAPPED):
                return "OCCUPIED_WARNING"
            return "OCCUPIED_NORMAL"
        if view.gas_on or view.agent_present:
            return "SUPPRESSING"
        if rb.fire_active or rb.atmosphere_at_least(HAZARDOUS):
            return "FIRE_EMPTY"
        if rb.atmosphere == WARNING or rb.fire_residual:
            return "WARNING_EMPTY"
        return "NORMAL_EMPTY"
