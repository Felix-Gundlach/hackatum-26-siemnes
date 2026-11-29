"""Per-rack belief, copied from statemachine.py and adapted (wavebreaker.md §4.3).

Changes against statemachine.py:
* time base: trend windows and horizons in ticks; the wet hold in simulated
  seconds (tick * seconds_per_tick);
* ``derive_state`` is a pure function of its inputs, so hypothetical states
  ("what if these set-points were commanded") can be derived on copies;
* the enabling flags (alarm_on, evac_on, breaker_open) also require that the
  actuator guarantee does not report the actuator as ineffective.
"""

from __future__ import annotations

import copy
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable, Mapping

from ..types import ACTUATOR_RE, ACTUATOR_TYPES, NOT_EFFECTIVE, ActuatorStatus

import re

POSITIONS = ("top", "bottom")
SENSOR_RE = re.compile(r"^rack(\d+)-(top|bottom)-([a-z0-9_]+)$")
ACTIVE_FIRE_PHASES = frozenset({"ignition", "smouldering", "flaming", "flashover"})
RISING_HAZARDS = ("temperature", "smoke", "co2", "gas_agent")
ATMOSPHERE_MEASURANDS = RISING_HAZARDS + ("oxygen",)
REQUIRED_MEASURANDS = ("temperature", "smoke", "gas_agent", "oxygen")
GAS_CRITICAL_SENSORS = ("proximity", "oxygen", "gas_agent")


def now_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


def rnd(value: Any, digits: int = 3) -> Any:
    return round(value, digits) if isinstance(value, float) else value


class _Str(str, Enum):
    def __str__(self) -> str:
        return self.value


class PlantMode(_Str):
    STARTING = "STARTING"
    NORMAL = "NORMAL"
    EMERGENCY = "EMERGENCY"
    DEGRADED = "DEGRADED"


class Occupancy(_Str):
    EMPTY_CONFIRMED = "EMPTY_CONFIRMED"
    CLEARING = "CLEARING"
    OCCUPIED = "OCCUPIED"
    UNKNOWN = "UNKNOWN"


class Atmosphere(_Str):
    SAFE = "SAFE"
    WARNING = "WARNING"
    HAZARDOUS = "HAZARDOUS"
    IMMEDIATE = "IMMEDIATE"
    UNKNOWN = "UNKNOWN"


ATMOSPHERE_RANK = {Atmosphere.SAFE: 0, Atmosphere.WARNING: 1, Atmosphere.HAZARDOUS: 2,
                   Atmosphere.IMMEDIATE: 3, Atmosphere.UNKNOWN: 3}


class Egress(_Str):
    OPEN = "OPEN"
    EVACUATING = "EVACUATING"
    LOCKED = "LOCKED"
    TRAPPED = "TRAPPED"


class RackMode(_Str):
    NORMAL_EMPTY = "NORMAL_EMPTY"
    WARNING_EMPTY = "WARNING_EMPTY"
    FIRE_EMPTY = "FIRE_EMPTY"
    SUPPRESSING = "SUPPRESSING"
    OCCUPIED_NORMAL = "OCCUPIED_NORMAL"
    OCCUPIED_WARNING = "OCCUPIED_WARNING"
    OCCUPIED_HAZARD = "OCCUPIED_HAZARD"
    UNKNOWN = "UNKNOWN"


@dataclass
class RackState:
    """Everything believed about one rack (statemachine.md §4)."""

    rack_id: int
    mode: RackMode = RackMode.UNKNOWN
    mode_since: float = field(default_factory=time.time)
    occupancy: Occupancy = Occupancy.UNKNOWN
    presence: float | None = None
    zero_presence_streak: int = 0
    event_latch: bool = False
    atmosphere: Atmosphere = Atmosphere.UNKNOWN
    worst: dict[str, float | None] = field(default_factory=dict)
    projected: dict[str, float | None] = field(default_factory=dict)
    slope: dict[str, float] = field(default_factory=dict)          # per tick
    hazards: dict[str, str] = field(default_factory=dict)
    sensor_faults: list[str] = field(default_factory=list)
    humidity: float | None = None
    power_kw: float | None = None          # smoothed over power_smoothing_ticks (None if blind now)
    power_raw: float | None = None         # this tick's worst good reading
    airflow: float | None = None
    fire_phase: str = "none"
    fire_electrical: bool = False
    fire_inferred: bool = False
    fire_active: bool = False
    fire_residual: bool = False
    gas_discharging: bool = False
    agent_present: bool = False
    water_on: bool = False
    wet: bool = False
    breaker_open: bool = False
    energised: bool = True
    breaker_cut: bool = False      # commanded and effectively open, not faulted (ignores the guarantee)
    breaker_cut_ticks: int = 0     # ticks breaker_cut has held
    power_falling: bool = True     # smoothed power still dropping since the cut (draining)
    drained_since_cut: bool = False  # smoothed power fell to energised_kw or below since the cut
    power_back: bool = False       # drained since the cut, smoothed power above energised_kw again (worn breaker)
    water_ticks: int = 0           # ticks the sprinkler has been commanded or running without a break
    exhaust_on: bool = False
    hvac_on: bool = False
    alarm_on: bool = False
    evac_on: bool = False
    door_locked: bool = False
    faulted_actuators: list[str] = field(default_factory=list)
    ineffective_actuators: list[str] = field(default_factory=list)
    actuators_missing: bool = False
    egress: Egress = Egress.OPEN
    advice: list[str] = field(default_factory=list)

    @property
    def not_empty(self) -> bool:
        return self.occupancy != Occupancy.EMPTY_CONFIRMED

    @property
    def verified_empty(self) -> bool:
        return self.occupancy == Occupancy.EMPTY_CONFIRMED

    def atmosphere_at_least(self, level: Atmosphere) -> bool:
        return ATMOSPHERE_RANK[self.atmosphere] >= ATMOSPHERE_RANK[level]

    @property
    def real_hazards(self) -> dict[str, str]:
        """Hazards from measured values, without the blind-spot marker."""
        return {k: v for k, v in self.hazards.items() if k != "sensor_fault"}

    @property
    def fire_level(self) -> str:
        """none | possible | likely | confirmed (wavebreaker.md §4.4)."""
        event_fire = self.fire_phase in ACTIVE_FIRE_PHASES
        if event_fire and self.fire_inferred:
            return "confirmed"
        if self.fire_active:
            return "likely"
        if self.fire_residual or self.real_hazards:
            return "possible"
        return "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rack_id": self.rack_id,
            "mode": self.mode.value,
            "mode_since": now_iso(self.mode_since),
            "occupancy": {"state": self.occupancy.value, "presence": rnd(self.presence),
                          "zero_presence_streak": self.zero_presence_streak,
                          "entry_event_latched": self.event_latch},
            "atmosphere": {"state": self.atmosphere.value,
                           "worst": {k: rnd(v) for k, v in self.worst.items()},
                           "projected": {k: rnd(v) for k, v in self.projected.items()},
                           "slope_per_tick": {k: rnd(v) for k, v in self.slope.items()},
                           "hazards": dict(self.hazards),
                           "humidity": rnd(self.humidity), "power_kw": rnd(self.power_kw), "power_raw_kw": rnd(self.power_raw),
                           "airflow": rnd(self.airflow)},
            "fire": {"phase": self.fire_phase, "level": self.fire_level, "active": self.fire_active,
                     "inferred_from_sensors": self.fire_inferred, "residual": self.fire_residual,
                     "electrical": self.fire_electrical},
            "suppression": {"gas_discharging": self.gas_discharging, "agent_present": self.agent_present,
                            "water_on": self.water_on, "wet": self.wet, "breaker_open": self.breaker_open,
                            "energised": self.energised, "breaker_cut_ticks": self.breaker_cut_ticks, "power_falling": self.power_falling,
                            "power_back": self.power_back, "water_ticks": self.water_ticks, "exhaust_on": self.exhaust_on, "hvac_on": self.hvac_on},
            "egress": {"state": self.egress.value, "alarm_on": self.alarm_on,
                       "evac_light_on": self.evac_on, "door_locked": self.door_locked},
            "faults": {"sensors": list(self.sensor_faults), "actuators": list(self.faulted_actuators),
                       "ineffective": list(self.ineffective_actuators),
                       "actuators_missing": self.actuators_missing},
            "advice": list(self.advice),
        }


@dataclass
class Snapshot:
    """One coherent read of readings, actuators and events, plus the raw responses."""

    fetched_at: float                         # wall clock
    fetched_mono: float                       # monotonic
    readings: dict[str, Any]
    quality: dict[str, Any]
    actuators: dict[str, dict[str, Any]]      # /actuators -> details
    events: list[dict[str, Any]]
    fire_states: dict[str, dict[str, Any]]
    version: int | None = None
    tick: int | None = None                   # max sample_tick
    raw_readings: dict[str, Any] = field(default_factory=dict)
    raw_actuators: dict[str, Any] = field(default_factory=dict)
    raw_events: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_responses(cls, readings: Mapping[str, Any], actuators: Mapping[str, Any],
                       events: Mapping[str, Any], fetched_at: float | None = None) -> "Snapshot":
        quality = dict(readings.get("quality") or {})
        ticks = [q.get("sample_tick") for q in quality.values()
                 if isinstance(q, dict) and isinstance(q.get("sample_tick"), int)]
        return cls(
            fetched_at=fetched_at if fetched_at is not None else time.time(),
            fetched_mono=time.monotonic(),
            readings=dict(readings.get("readings") or {}),
            quality=quality,
            actuators=dict(actuators.get("details") or {}),
            events=list(events.get("events") or []),
            fire_states=dict(events.get("fire_states") or {}),
            version=readings.get("version"),
            tick=max(ticks) if ticks else None,
            raw_readings=dict(readings), raw_actuators=dict(actuators), raw_events=dict(events),
        )

    def sensor(self, rack: int, position: str, sensor_type: str) -> tuple[float | None, str, Any]:
        name = f"rack{rack}-{position}-{sensor_type}"
        value = self.readings.get(name)
        quality = self.quality.get(name)
        if not isinstance(quality, dict):
            return value, "missing", None
        return value, str(quality.get("status", "missing")), quality.get("sample_tick")

    def rack_ids(self) -> list[int]:
        ids = set()
        for name in self.readings:
            m = SENSOR_RE.match(name)
            if m:
                ids.add(int(m.group(1)))
        for name in self.actuators:
            m = ACTUATOR_RE.match(name)
            if m:
                ids.add(int(m.group(1)))
        return sorted(ids)

    def commanded(self, actuator: str) -> int | None:
        d = self.actuators.get(actuator)
        if not isinstance(d, dict):
            return None
        return 1 if float(d.get("commanded") or 0.0) >= 0.5 else 0


def _measurand_level(measurand: str, value: float | None, thresholds: dict) -> Atmosphere | None:
    if value is None:
        return None
    for band, level in (("immediate", Atmosphere.IMMEDIATE), ("hazard", Atmosphere.HAZARDOUS),
                        ("warning", Atmosphere.WARNING)):
        limit = thresholds[band].get(measurand)
        if limit is None:
            continue
        if (value <= limit) if measurand == "oxygen" else (value >= limit):
            return level
    return Atmosphere.SAFE


def derive_state(s: RackState, actuators: Mapping[str, Mapping[str, Any]], neighbours: list[RackState],
                 cfg: dict, now_sim: float, last_water_on: float | None,
                 status: Mapping[str, ActuatorStatus] | None = None) -> tuple[dict | None, float | None]:
    """Actuator-derived flags, egress and composite mode for one rack, in place.

    Returns (mode transition or None, updated last_water_on). Pure apart from
    mutating ``s``, so it can run on a copy for hypothetical states.
    """
    rack = s.rack_id
    status = status or {}
    missing = False

    def act(kind: str) -> tuple[float, float, bool]:
        nonlocal missing
        detail = actuators.get(f"rack{rack}-{kind}")
        if not isinstance(detail, Mapping):
            missing = True
            return 0.0, 0.0, False
        return (float(detail.get("commanded") or 0.0), float(detail.get("effective") or 0.0),
                bool(detail.get("faulted", False)))

    def effective_ok(kind: str) -> bool:
        return status.get(f"rack{rack}-{kind}") not in NOT_EFFECTIVE

    # Hazard conditions use commanded OR effective; enabling conditions use
    # effective AND not faulted AND not reported ineffective by the guarantee.
    gas_c, gas_e, _ = act("gas_pump")
    door_c, door_e, _ = act("door_lock")
    alarm_c, alarm_e, alarm_f = act("alarm")
    evac_c, evac_e, evac_f = act("evac_light")
    hvac_c, hvac_e, _ = act("hvac")
    exh_c, exh_e, _ = act("exhaust_fan")
    spr_c, spr_e, _ = act("sprinkler")
    pb_c, pb_e, pb_f = act("power_breaker")

    s.faulted_actuators = sorted(
        name.split("-", 1)[1] for name, d in actuators.items()
        if name.startswith(f"rack{rack}-") and isinstance(d, Mapping) and d.get("faulted"))
    s.ineffective_actuators = sorted(
        name.split("-", 1)[1] for name, st in status.items()
        if name.startswith(f"rack{rack}-") and st in NOT_EFFECTIVE)
    s.actuators_missing = missing
    s.gas_discharging = gas_c >= 0.5 or gas_e > 0.05
    s.door_locked = door_c >= 0.5 or door_e >= 0.5
    s.alarm_on = alarm_e >= 0.5 and not alarm_f and effective_ok("alarm")
    s.evac_on = evac_e >= 0.5 and not evac_f and effective_ok("evac_light")
    s.hvac_on = hvac_c >= 0.5 or hvac_e >= 0.5
    s.exhaust_on = exh_c >= 0.5 or exh_e >= 0.5
    s.water_on = spr_c >= 0.5 or spr_e > 0.05
    # Water on a live rack destroys its hardware (scoring loss 1.0 vs 0.2), so "de-energised"
    # must be proven. People are not at risk from water (team decision 2026-11-28).
    s.breaker_cut = pb_c >= 0.5 and pb_e >= 0.5 and not pb_f
    s.breaker_open = s.breaker_cut and effective_ok("power_breaker")
    s.energised = (not s.breaker_open) or s.power_kw is None or s.power_kw > float(cfg["energised_kw"])
    if s.water_on:
        last_water_on = now_sim
    recently_sprinkled = last_water_on is not None and now_sim - last_water_on < float(cfg["wet_hold_sim_s"])
    s.wet = (s.water_on or recently_sprinkled
             or (s.humidity is not None and s.humidity >= float(cfg["wet_humidity"])))
    agent = s.worst.get("gas_agent")
    s.agent_present = s.gas_discharging or (agent is not None and agent >= float(cfg["agent_present"]))

    def side_blocked(n: RackState | None) -> bool:
        if n is None:
            return False
        smoke = n.worst.get("smoke")
        return n.fire_active or (smoke is not None and smoke >= float(cfg["neighbour_smoke_block"]))

    left = next((n for n in neighbours if n.rack_id == rack - 1), None)
    right = next((n for n in neighbours if n.rack_id == rack + 1), None)
    boxed_in = side_blocked(left) and side_blocked(right)
    if s.not_empty and (s.door_locked or boxed_in):
        s.egress = Egress.TRAPPED
    elif s.door_locked:
        s.egress = Egress.LOCKED
    elif s.alarm_on or s.evac_on:
        s.egress = Egress.EVACUATING
    else:
        s.egress = Egress.OPEN

    neighbour_fire = any(n.fire_active for n in neighbours)
    mode = composite_mode(s, neighbour_fire)
    transition = None
    if mode != s.mode:
        transition = {"at": now_iso(), "rack_id": rack, "from": s.mode.value, "to": mode.value,
                      "occupancy": s.occupancy.value, "atmosphere": s.atmosphere.value,
                      "fire_phase": s.fire_phase, "egress": s.egress.value}
        s.mode = mode
        s.mode_since = time.time()
    s.advice = advice(s)
    return transition, last_water_on


def composite_mode(s: RackState, neighbour_fire: bool) -> RackMode:
    if s.occupancy == Occupancy.UNKNOWN or s.atmosphere == Atmosphere.UNKNOWN or s.actuators_missing:
        return RackMode.UNKNOWN
    if s.not_empty:
        if s.atmosphere_at_least(Atmosphere.HAZARDOUS) or s.fire_active or s.gas_discharging:
            return RackMode.OCCUPIED_HAZARD
        if (s.atmosphere == Atmosphere.WARNING or s.fire_residual or s.agent_present
                or neighbour_fire or s.egress == Egress.TRAPPED):
            return RackMode.OCCUPIED_WARNING
        return RackMode.OCCUPIED_NORMAL
    if s.gas_discharging or s.agent_present:
        return RackMode.SUPPRESSING
    if s.fire_active or s.atmosphere_at_least(Atmosphere.HAZARDOUS):
        return RackMode.FIRE_EMPTY
    if s.atmosphere == Atmosphere.WARNING or s.fire_residual:
        return RackMode.WARNING_EMPTY
    return RackMode.NORMAL_EMPTY


def advice(s: RackState) -> list[str]:
    """Informational hints (statemachine.py); the supervisor acts on its own rules."""
    out: list[str] = []
    exposed = s.mode in (RackMode.OCCUPIED_HAZARD, RackMode.OCCUPIED_WARNING, RackMode.UNKNOWN)
    if exposed:
        if not s.alarm_on:
            out.append("alarm=1")
        if not s.evac_on:
            out.append("evac_light=1")
        if s.door_locked:
            out.append("door_lock=0")
        if s.gas_discharging:
            out.append("gas_pump=0")
        if ({"smoke", "co2", "gas_agent", "oxygen"} & set(s.hazards)) and not s.exhaust_on:
            out.append("exhaust_fan=1")
    if s.water_on and s.energised and not s.breaker_cut:
        out.append("HARDWARE RISK, water on a live rack: power_breaker=1")
    return out


class RackTracker:
    """Advances one rack's RackState from snapshots; keeps the history the state needs."""

    def __init__(self, rack_id: int):
        self.state = RackState(rack_id)
        self.history: deque[tuple[int, dict[str, float | None]]] = deque(maxlen=32)
        self.last_good: dict[str, float] = {}
        self.last_prox_tick: Any = None
        self.last_version: Any = None
        self.last_water_on: float | None = None   # simulated seconds
        self.power_hist: deque[tuple[int, float]] = deque(maxlen=4)
        self.cur_tick: int | None = None
        self.open_since_tick: int | None = None
        self.cut_power: deque[tuple[int, float]] = deque(maxlen=8)   # (tick, smoothed power) while cut
        self.drained_since_cut = False
        self.water_since_tick: int | None = None

    def observe(self, snap: Snapshot, cfg: dict, entered: bool, left: bool) -> None:
        s = self.state
        rack = s.rack_id
        faults: list[str] = []

        worst: dict[str, float | None] = {}
        for m in ATMOSPHERE_MEASURANDS:
            good: list[float] = []
            for pos in POSITIONS:
                value, status, _ = snap.sensor(rack, pos, m)
                if status == "good" and value is not None:
                    good.append(float(value))
                else:
                    faults.append(f"{pos}-{m}:{status}")
            pick = min if m == "oxygen" else max
            if len(good) == len(POSITIONS):
                worst[m] = pick(good)
                self.last_good[m] = worst[m]
            elif good:
                prev = self.last_good.get(m)
                worst[m] = pick(good + ([prev] if prev is not None else []))
            else:
                worst[m] = self.last_good.get(m)
        s.worst = worst
        s.humidity = _max_good(snap, rack, "humidity")
        # Power: one reading is too noisy (sigma ~0.15 kW + drift) to prove a rack dead at 0.5 kW.
        # Smooth the worst-of-two over the last few ticks; blind now = None (counts as energised).
        s.power_raw = _max_good(snap, rack, "power")
        ptick = snap.tick if snap.tick is not None else -1
        if s.power_raw is None:
            s.power_kw = None
        else:
            if self.power_hist and self.power_hist[-1][0] == ptick:
                self.power_hist[-1] = (ptick, s.power_raw)
            else:
                self.power_hist.append((ptick, s.power_raw))
            s.power_kw = sum(v for _, v in self.power_hist) / len(self.power_hist)
        s.airflow = _max_good(snap, rack, "airflow")

        tick = snap.tick if snap.tick is not None else (self.history[-1][0] + 1 if self.history else 0)
        self.cur_tick = tick
        if self.history and self.history[-1][0] == tick:
            self.history[-1] = (tick, dict(worst))
        else:
            self.history.append((tick, dict(worst)))
        window = int(cfg["trend_window_ticks"])
        horizon = float(cfg["trend_horizon_ticks"])
        projected: dict[str, float | None] = {}
        slopes: dict[str, float] = {}
        for m, value in worst.items():
            if value is None:
                projected[m] = None
                continue
            slope = self._slope(m, tick, window)
            slopes[m] = slope
            projected[m] = value + (min(0.0, slope) if m == "oxygen" else max(0.0, slope)) * horizon
        s.projected = projected
        s.slope = slopes

        th = cfg["thresholds"]
        hazards: dict[str, str] = {}
        level = Atmosphere.SAFE
        for m in ATMOSPHERE_MEASURANDS:
            lvl = _measurand_level(m, projected.get(m), th)
            if lvl is not None and lvl != Atmosphere.SAFE:
                hazards[m] = lvl.value
                if ATMOSPHERE_RANK[lvl] > ATMOSPHERE_RANK[level]:
                    level = lvl
        if any(projected.get(m) is None for m in REQUIRED_MEASURANDS):
            level = Atmosphere.UNKNOWN
        elif level == Atmosphere.SAFE and any(
                f.split(":")[0].split("-", 1)[1] in ATMOSPHERE_MEASURANDS for f in faults):
            level = Atmosphere.WARNING
            hazards["sensor_fault"] = Atmosphere.WARNING.value
        s.atmosphere = level
        s.hazards = hazards

        floor = float(cfg["presence_floor"])
        prox = [snap.sensor(rack, pos, "proximity") for pos in POSITIONS]
        for (value, status, _), pos in zip(prox, POSITIONS):
            if status != "good" or value is None:
                faults.append(f"{pos}-proximity:{status}")
        if entered:
            s.event_latch = True
            s.zero_presence_streak = 0
        if left:
            s.event_latch = False
        values = [float(v) for v, _, _ in prox if v is not None]
        presence = max(values) if values else None
        s.presence = presence

        if any(status != "good" or value is None for value, status, _ in prox):
            s.occupancy = Occupancy.UNKNOWN
            s.zero_presence_streak = 0
        elif entered or (presence is not None and presence >= floor):
            s.occupancy = Occupancy.OCCUPIED
            s.zero_presence_streak = 0
        else:
            ticks = [t for _, _, t in prox if t is not None]
            ptick = max(ticks) if ticks else None
            if ptick is not None:
                fresh = self.last_prox_tick is None or ptick > self.last_prox_tick
            else:
                fresh = snap.version is not None and snap.version != self.last_version
            if fresh:
                s.zero_presence_streak += 1
            if s.event_latch and s.zero_presence_streak >= int(cfg["event_clear_samples"]):
                s.event_latch = False
            confirmed = not s.event_latch and s.zero_presence_streak >= int(cfg["empty_confirm_samples"])
            s.occupancy = Occupancy.EMPTY_CONFIRMED if confirmed else Occupancy.CLEARING
            self.last_prox_tick = ptick if ptick is not None else self.last_prox_tick
        self.last_version = snap.version
        s.sensor_faults = faults

        fire = snap.fire_states.get(f"rack{rack}") or {}
        s.fire_phase = str(fire.get("phase", "none"))
        s.fire_electrical = bool(fire.get("electrical", False))
        fi = cfg["fire_inference"]
        smoke, temp = projected.get("smoke"), projected.get("temperature")
        s.fire_inferred = (smoke is not None and temp is not None
                           and smoke >= fi["smoke"] and temp >= fi["temperature"])
        s.fire_active = s.fire_phase in ACTIVE_FIRE_PHASES or s.fire_inferred
        s.fire_residual = s.fire_phase == "suppressed"

    def _slope(self, measurand: str, tick: int, window: int) -> float:
        current = self.history[-1][1].get(measurand)
        if current is None:
            return 0.0
        for t, values in self.history:
            if tick - t <= window and values.get(measurand) is not None:
                dt = tick - t
                return (current - values[measurand]) / dt if dt >= 1 else 0.0
        return 0.0

    def derive(self, actuators: Mapping[str, Mapping[str, Any]], neighbours: list[RackState], cfg: dict,
               now_sim: float, status: Mapping[str, ActuatorStatus] | None = None) -> dict | None:
        transition, self.last_water_on = derive_state(self.state, actuators, neighbours, cfg, now_sim,
                                                      self.last_water_on, status)
        tick = self.cur_tick if self.cur_tick is not None else 0
        if self.state.breaker_cut:
            if self.open_since_tick is None:
                self.open_since_tick = tick
            self.state.breaker_cut_ticks = tick - self.open_since_tick
            p = self.state.power_kw
            if p is not None and (not self.cut_power or self.cut_power[-1][0] != tick):
                self.cut_power.append((tick, p))
            window = int(cfg.get("drain_plateau_ticks", 5))
            recent = [v for t, v in self.cut_power if tick - t <= window]
            # Still draining if the smoothed power fell by more than drain_plateau_kw over the window.
            self.state.power_falling = (len(recent) < 2 or
                                        recent[0] - recent[-1] > float(cfg.get("drain_plateau_kw", 0.1)))
            # A breaker that drained the rack once and lets the power back later is worn: the power
            # comes back while the breaker stays open (smoothed power, so one noisy sample doesn't count).
            if p is not None:
                energised_kw = float(cfg["energised_kw"])
                self.drained_since_cut = self.drained_since_cut or p <= energised_kw
                self.state.power_back = self.drained_since_cut and p > energised_kw
            self.state.drained_since_cut = self.drained_since_cut
        else:
            self.open_since_tick = None
            self.state.breaker_cut_ticks = 0
            self.cut_power.clear()
            self.state.power_falling = True
            self.drained_since_cut = False
            self.state.drained_since_cut = self.state.power_back = False
        if self.state.water_on:
            if self.water_since_tick is None:
                self.water_since_tick = tick
            self.state.water_ticks = tick - self.water_since_tick
        else:
            self.water_since_tick = None
            self.state.water_ticks = 0
        return transition


def _max_good(snap: Snapshot, rack: int, sensor_type: str) -> float | None:
    good = [float(v) for v, st, _ in (snap.sensor(rack, p, sensor_type) for p in POSITIONS)
            if st == "good" and v is not None]
    return max(good) if good else None


@dataclass
class Belief:
    """Immutable-by-convention view of the plant published once per poll."""

    plant_mode: PlantMode
    racks: dict[int, RackState]
    snapshot: Snapshot | None
    tick: int | None
    cfg: dict
    status: dict[str, ActuatorStatus] = field(default_factory=dict)
    last_water_on: dict[int, float | None] = field(default_factory=dict)
    published_mono: float = field(default_factory=time.monotonic)

    @property
    def now_sim(self) -> float:
        return float(self.tick or 0) * float(self.cfg["seconds_per_tick"])

    @property
    def version(self) -> int | None:
        return self.snapshot.version if self.snapshot else None

    def age(self) -> float:
        """Wall-clock seconds since the snapshot was fetched (inf without one)."""
        if self.snapshot is None:
            return float("inf")
        return time.monotonic() - self.snapshot.fetched_mono

    def neighbours(self, rack_id: int) -> list[RackState]:
        return [self.racks[n] for n in (rack_id - 1, rack_id + 1) if n in self.racks]

    def neighbour_ids(self, rack_id: int) -> list[int]:
        return [n for n in (rack_id - 1, rack_id + 1) if n in self.racks]

    def actuator_detail(self, actuator: str) -> dict[str, Any]:
        if self.snapshot is None:
            return {}
        return dict(self.snapshot.actuators.get(actuator) or {})

    def commanded(self, actuator: str) -> int | None:
        return self.snapshot.commanded(actuator) if self.snapshot else None

    def actuator_names(self) -> list[str]:
        if self.snapshot and self.snapshot.actuators:
            return sorted(self.snapshot.actuators)
        return [f"rack{r}-{k}" for r in self.racks for k in ACTUATOR_TYPES]

    def hypothetical_rack(self, rack_id: int, overlay: Mapping[str, int]) -> RackState:
        """Rack state if the actuators in ``overlay`` were commanded to those values.

        Works on a copy; the published belief is never mutated.
        """
        base = self.racks[rack_id]
        mine = {a: v for a, v in overlay.items() if a.startswith(f"rack{rack_id}-")}
        if not mine or self.snapshot is None:
            return base
        state = copy.copy(base)
        actuators = {name: dict(d) for name, d in self.snapshot.actuators.items()
                     if name.startswith(f"rack{rack_id}-")}
        for name, value in mine.items():
            actuators.setdefault(name, {"effective": 0.0, "faulted": False})["commanded"] = float(value)
        derive_state(state, actuators, self.neighbours(rack_id), self.cfg, self.now_sim,
                     self.last_water_on.get(rack_id), self.status)
        return state

    def to_dict(self) -> dict[str, Any]:
        return {"plant_mode": self.plant_mode.value, "tick": self.tick, "snapshot_version": self.version,
                "snapshot_age_s": None if self.snapshot is None else round(self.age(), 3),
                "racks": {str(r): s.to_dict() for r, s in sorted(self.racks.items())}}


class BeliefBuilder:
    """Stateful tracker set: folds snapshots into per-rack states."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.trackers: dict[int, RackTracker] = {}
        self._seen: deque[tuple] = deque(maxlen=2000)
        self._seen_set: set[tuple] = set()

    def apply(self, snap: Snapshot, status: Mapping[str, ActuatorStatus] | None = None) -> list[dict]:
        entered: set[int] = set()
        left: set[int] = set()
        for ev in snap.events:
            if not isinstance(ev, dict):
                continue
            key = (ev.get("timestamp"), ev.get("rack_id"), ev.get("event"))
            if key in self._seen_set:
                continue
            if len(self._seen) == self._seen.maxlen:
                self._seen_set.discard(self._seen[0])
            self._seen.append(key)
            self._seen_set.add(key)
            try:
                rid = int(ev.get("rack_id"))
            except (TypeError, ValueError):
                continue
            if ev.get("event") == "occupants_entered":
                entered.add(rid)
                left.discard(rid)
            elif ev.get("event") == "occupants_left":
                left.add(rid)
                entered.discard(rid)
        for rack_id in snap.rack_ids():
            self.trackers.setdefault(rack_id, RackTracker(rack_id))
        for rack_id, tracker in self.trackers.items():
            tracker.observe(snap, self.cfg, rack_id in entered, rack_id in left)
        now_sim = float(snap.tick or 0) * float(self.cfg["seconds_per_tick"])
        transitions = []
        for rack_id, tracker in self.trackers.items():
            neighbours = [self.trackers[n].state for n in (rack_id - 1, rack_id + 1) if n in self.trackers]
            t = tracker.derive(snap.actuators, neighbours, self.cfg, now_sim, status)
            if t:
                transitions.append(t)
        return transitions

    def publish(self, plant_mode: PlantMode, snap: Snapshot | None, tick: int | None,
                status: Mapping[str, ActuatorStatus] | None = None) -> Belief:
        return Belief(plant_mode=plant_mode,
                      racks={r: copy.deepcopy(t.state) for r, t in self.trackers.items()},
                      snapshot=snap, tick=tick, cfg=self.cfg, status=dict(status or {}),
                      last_water_on={r: t.last_water_on for r, t in self.trackers.items()})


def plant_mode_from_racks(racks: Iterable[RackState]) -> PlantMode:
    emergency = {RackMode.OCCUPIED_HAZARD, RackMode.FIRE_EMPTY, RackMode.SUPPRESSING}
    if any(s.mode in emergency or s.fire_active for s in racks):
        return PlantMode.EMERGENCY
    return PlantMode.NORMAL
