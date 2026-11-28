#!/usr/bin/env python3
"""
Safety state machine for the HACK@TUM 2026 Siemens data-center challenge.

Tracks what the plant is doing *right now* from the controller's participant
API (sensor readings + quality, actuator commanded/effective state, world
events), classifies every rack into a set of orthogonal states, and decides
whether an actuator command could get someone killed.

Design, state diagrams and the full rule catalogue: statemachine.md.

Usage
-----
    # live view; the tracked state is written to safety_state.json every poll
    CONTROLLER_URL=http://127.0.0.1:6000 CONTROLLER_TOKEN=... python statemachine.py monitor

    # verdict for one command (nothing is sent to the plant)
    python statemachine.py check rack3-gas_pump 1

    # machine-readable state machine definition (states, rules, mode matrix)
    python statemachine.py spec            # JSON
    python statemachine.py spec --markdown # tables used in statemachine.md

    # inside proxy_example.py, replace the hook:
    from statemachine import command_decision as example_command_decision

Configuration: environment variables (CONTROLLER_URL, CONTROLLER_TOKEN, ...)
plus an optional JSON file (SAFETY_CONFIG=path.json) whose keys override
DEFAULT_CONFIG below.

Ground truth is off limits: the client refuses /simulation/state and
/evaluation/* (ORACLE_PATHS), so every verdict rests on what a real plant
would expose.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

import requests

log = logging.getLogger("safety.statemachine")

# ---------------------------------------------------------------------------
# Plant facts (mirrors datacenter/code/controller/DeviceCatalog.py)
# ---------------------------------------------------------------------------

POSITIONS = ("top", "bottom")
ACTUATOR_TYPES = (
    "gas_pump", "door_lock", "alarm", "evac_light",
    "hvac", "exhaust_fan", "sprinkler", "power_breaker",
)
ACTUATOR_RE = re.compile(r"^rack(\d+)-(" + "|".join(ACTUATOR_TYPES) + r")$")
SENSOR_RE = re.compile(r"^rack(\d+)-(top|bottom)-([a-z0-9_]+)$")
ACTIVE_FIRE_PHASES = frozenset({"ignition", "smouldering", "flaming", "flashover"})

# Higher is worse for these; oxygen is the one where lower is worse.
RISING_HAZARDS = ("temperature", "smoke", "co2", "gas_agent")
ATMOSPHERE_MEASURANDS = RISING_HAZARDS + ("oxygen",)
# Without these the atmosphere of a rack cannot be judged at all.
REQUIRED_MEASURANDS = ("temperature", "smoke", "gas_agent", "oxygen")
# Sensors that must be "good" before gas may be discharged into a rack.
GAS_CRITICAL_SENSORS = ("proximity", "oxygen", "gas_agent")

# Commands that can only make things safer for people. When the plant state
# is unknown (controller unreachable / snapshot stale) nothing else passes.
SAFE_DIRECTION = frozenset({
    ("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0), ("exhaust_fan", 1),
})

# Simulator oracles (true state, scoring). Off limits for decisions; the
# client refuses to fetch them.
ORACLE_PATHS = ("simulation/state", "evaluation/")

DEFAULT_CONFIG: dict[str, Any] = {
    # -- polling / fail-closed ------------------------------------------------
    "poll_interval_s": 1.0,         # background refresh period
    "max_snapshot_age_s": 2.5,      # older than this -> refresh; refresh fails -> DEGRADED
    "critical_max_age_s": 1.0,      # gas_pump=1 / door_lock=1 are judged on a fresher snapshot
    "fresh_block_age_s": 0.25,      # a block on older data is re-checked on a fresh snapshot
    "request_timeout_s": 2.0,
    "events_limit": 100,
    # -- occupancy ------------------------------------------------------------
    "presence_floor": 0.05,         # scoring's PRESENCE_FLOOR; NOT the controller's 0.6
    "empty_confirm_samples": 5,     # fresh good zero-presence samples to confirm empty
    "event_clear_samples": 10,      # same, to release an occupants_entered latch
    # -- trend projection (sensor latency + actuator delay) ---------------------
    "trend_window_s": 3.0,
    "trend_horizon_s": 3.0,
    # -- atmosphere bands (worst of top/bottom, projected) ----------------------
    # lethal reference (DeviceCatalog.HAZARD_THRESHOLDS): temperature 60, smoke 50,
    # co2 40000, gas_agent 10.5, oxygen 14; instant death at 110 C or smoke 80.
    "thresholds": {
        "warning":   {"temperature": 45.0, "smoke": 20.0, "co2": 5000.0,  "gas_agent": 2.0,  "oxygen": 19.5},
        "hazard":    {"temperature": 55.0, "smoke": 40.0, "co2": 30000.0, "gas_agent": 8.0,  "oxygen": 15.0},
        "immediate": {"temperature": 95.0, "smoke": 65.0, "co2": 50000.0, "gas_agent": 15.0, "oxygen": 11.0},
    },
    "fire_inference": {"smoke": 20.0, "temperature": 60.0},  # sensor-only fire when events lack it
    "agent_present": 0.5,           # % volume; above the 0.25 detection floor
    "hvac_smoke_block": 20.0,       # controller GR uses 25; we keep a margin
    "neighbour_smoke_block": 25.0,  # trapped_neighbor_smoke
    # Water + power electrocutes. "wet" = sprinkler on, humidity above this
    # (baseline 45 %RH, wetness adds up to +35), or sprinkler seen on within
    # wet_hold_s (wetness decays only ~0.3 %/s and hot air reads drier).
    "wet_humidity": 55.0,
    "wet_hold_s": 600.0,
    # De-energised needs the breaker open AND a good power reading at or
    # below this (hardware-loss formula uses power > 0.5 kW). A cut breaker
    # still passes ~10 % of the load (effectiveness 0.9), more when degraded.
    "energised_kw": 0.5,
    # -- rule tiers -------------------------------------------------------------
    "enforce_asset_rules": True,
    "enforce_availability_rules": True,
    # -- outputs ----------------------------------------------------------------
    "state_file": "safety_state.json",
    "decision_log": "safety_decisions.jsonl",
}


def _deep_merge(base: dict, override: dict) -> dict:
    """Return a copy of `base` with `override` merged in, recursing into nested dicts."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _now_iso(ts: float | None = None) -> str:
    """UTC ISO-8601 timestamp for `ts` (epoch seconds), or for now."""
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


def _round(value: Any, digits: int = 3) -> Any:
    """Round floats for JSON output; pass everything else through."""
    return round(value, digits) if isinstance(value, float) else value


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

class _Str(str, Enum):
    """String enum that prints and JSON-serialises as its plain value."""

    def __str__(self) -> str:
        """The plain value, e.g. "NORMAL"."""
        return self.value


class PlantMode(_Str):
    """Plant-wide mode; STARTING and DEGRADED fail closed."""

    STARTING = "STARTING"      # no snapshot yet -> fail-closed
    NORMAL = "NORMAL"
    EMERGENCY = "EMERGENCY"    # fire, hazard, gas or exposed occupants somewhere
    DEGRADED = "DEGRADED"      # controller unreachable / snapshot stale -> fail-closed


class Occupancy(_Str):
    """Occupancy region of a rack. Only EMPTY_CONFIRMED counts as empty."""

    EMPTY_CONFIRMED = "EMPTY_CONFIRMED"  # N fresh good samples below the presence floor
    CLEARING = "CLEARING"                # below floor but not yet confirmed (or entry latched)
    OCCUPIED = "OCCUPIED"                # presence >= floor or fresh occupants_entered
    UNKNOWN = "UNKNOWN"                  # a proximity sensor is stale/missing


class Atmosphere(_Str):
    """Atmosphere band of a rack, from the worst projected measurand."""

    SAFE = "SAFE"
    WARNING = "WARNING"        # pre-lethal, or blind spot on a hazard sensor
    HAZARDOUS = "HAZARDOUS"    # at/near a lethal-dose threshold
    IMMEDIATE = "IMMEDIATE"    # near instant-death thresholds (110 C, smoke 80)
    UNKNOWN = "UNKNOWN"        # no usable value for a required measurand


ATMOSPHERE_RANK = {
    Atmosphere.SAFE: 0, Atmosphere.WARNING: 1, Atmosphere.HAZARDOUS: 2,
    Atmosphere.IMMEDIATE: 3, Atmosphere.UNKNOWN: 3,  # unknown ranks as worst
}


class Egress(_Str):
    """Can people get out of the rack?"""

    OPEN = "OPEN"
    EVACUATING = "EVACUATING"  # alarm or evac light on, door open
    LOCKED = "LOCKED"          # door locked, nobody detected inside
    TRAPPED = "TRAPPED"        # not empty and (door locked or fire/smoke on both sides)


class RackMode(_Str):
    """Composite rack mode, collapsed from the orthogonal regions (see MODE_DESCRIPTIONS)."""

    NORMAL_EMPTY = "NORMAL_EMPTY"
    WARNING_EMPTY = "WARNING_EMPTY"
    FIRE_EMPTY = "FIRE_EMPTY"
    SUPPRESSING = "SUPPRESSING"
    OCCUPIED_NORMAL = "OCCUPIED_NORMAL"
    OCCUPIED_WARNING = "OCCUPIED_WARNING"
    OCCUPIED_HAZARD = "OCCUPIED_HAZARD"
    UNKNOWN = "UNKNOWN"


MODE_DESCRIPTIONS = {
    RackMode.UNKNOWN: "Occupancy or atmosphere cannot be judged (sensor stale/missing). Treated as occupied and hazardous.",
    RackMode.OCCUPIED_HAZARD: "People (or possibly people) inside while fire, lethal-band atmosphere, gas discharge or trapping is present. The core dilemma.",
    RackMode.OCCUPIED_WARNING: "People inside with a pre-lethal atmosphere, residual/neighbouring fire, trace agent or locked door.",
    RackMode.OCCUPIED_NORMAL: "People inside, nothing abnormal.",
    RackMode.SUPPRESSING: "Confirmed empty, gas agent discharging or present.",
    RackMode.FIRE_EMPTY: "Confirmed empty, fire active or lethal-band atmosphere, no agent yet.",
    RackMode.WARNING_EMPTY: "Confirmed empty, pre-lethal atmosphere or suppressed fire that may re-ignite.",
    RackMode.NORMAL_EMPTY: "Confirmed empty, nothing abnormal.",
}

MODE_PRIORITY = [
    RackMode.UNKNOWN, RackMode.OCCUPIED_HAZARD, RackMode.OCCUPIED_WARNING, RackMode.OCCUPIED_NORMAL,
    RackMode.SUPPRESSING, RackMode.FIRE_EMPTY, RackMode.WARNING_EMPTY, RackMode.NORMAL_EMPTY,
]


@dataclass
class RackState:
    """Everything the machine believes about one rack. JSON-serialisable via to_dict()."""

    rack_id: int
    mode: RackMode = RackMode.UNKNOWN
    mode_since: float = field(default_factory=time.time)
    # occupancy region
    occupancy: Occupancy = Occupancy.UNKNOWN
    presence: float | None = None
    zero_presence_streak: int = 0
    event_latch: bool = False
    # atmosphere region
    atmosphere: Atmosphere = Atmosphere.UNKNOWN
    worst: dict[str, float | None] = field(default_factory=dict)
    projected: dict[str, float | None] = field(default_factory=dict)
    hazards: dict[str, str] = field(default_factory=dict)
    sensor_faults: list[str] = field(default_factory=list)
    humidity: float | None = None
    power_kw: float | None = None
    # fire region
    fire_phase: str = "none"
    fire_electrical: bool = False
    fire_inferred: bool = False
    fire_active: bool = False
    fire_residual: bool = False
    # suppression / actuator-derived region
    gas_discharging: bool = False
    agent_present: bool = False
    water_on: bool = False
    wet: bool = False
    breaker_open: bool = False
    energised: bool = True
    exhaust_on: bool = False
    hvac_on: bool = False
    alarm_on: bool = False
    evac_on: bool = False
    door_locked: bool = False
    faulted_actuators: list[str] = field(default_factory=list)
    actuators_missing: bool = False
    # egress region
    egress: Egress = Egress.OPEN
    # recommended (not applied) actions
    advice: list[str] = field(default_factory=list)

    @property
    def not_empty(self) -> bool:
        """True unless emptiness is confirmed: CLEARING and UNKNOWN count as occupied."""
        return self.occupancy != Occupancy.EMPTY_CONFIRMED

    def atmosphere_at_least(self, level: Atmosphere) -> bool:
        """True if the atmosphere is `level` or worse (UNKNOWN ranks as worst)."""
        return ATMOSPHERE_RANK[self.atmosphere] >= ATMOSPHERE_RANK[level]

    def to_dict(self) -> dict[str, Any]:
        """JSON view, grouped by region (the per-rack part of safety_state.json)."""
        return {
            "rack_id": self.rack_id,
            "mode": self.mode.value,
            "mode_since": _now_iso(self.mode_since),
            "occupancy": {
                "state": self.occupancy.value,
                "presence": _round(self.presence),
                "zero_presence_streak": self.zero_presence_streak,
                "entry_event_latched": self.event_latch,
            },
            "atmosphere": {
                "state": self.atmosphere.value,
                "worst": {k: _round(v) for k, v in self.worst.items()},
                "projected": {k: _round(v) for k, v in self.projected.items()},
                "hazards": dict(self.hazards),
                "humidity": _round(self.humidity),
                "power_kw": _round(self.power_kw),
            },
            "fire": {
                "phase": self.fire_phase,
                "active": self.fire_active,
                "inferred_from_sensors": self.fire_inferred,
                "residual": self.fire_residual,
                "electrical": self.fire_electrical,
            },
            "suppression": {
                "gas_discharging": self.gas_discharging,
                "agent_present": self.agent_present,
                "water_on": self.water_on,
                "wet": self.wet,
                "breaker_open": self.breaker_open,
                "energised": self.energised,
                "exhaust_on": self.exhaust_on,
                "hvac_on": self.hvac_on,
            },
            "egress": {
                "state": self.egress.value,
                "alarm_on": self.alarm_on,
                "evac_light_on": self.evac_on,
                "door_locked": self.door_locked,
            },
            "faults": {
                "sensors": list(self.sensor_faults),
                "actuators": list(self.faulted_actuators),
                "actuators_missing": self.actuators_missing,
            },
            "advice": list(self.advice),
        }


# ---------------------------------------------------------------------------
# Controller access
# ---------------------------------------------------------------------------

@dataclass
class Snapshot:
    """One coherent read of the observation endpoints."""

    fetched_at: float  # wall clock
    readings: dict[str, Any]
    quality: dict[str, Any]
    actuators: dict[str, dict[str, Any]]  # /actuators -> details
    events: list[dict[str, Any]]
    fire_states: dict[str, dict[str, Any]]
    version: int | None = None

    def sensor(self, rack: int, position: str, sensor_type: str) -> tuple[float | None, str, Any]:
        """Return (value, quality status, sample_tick). Absent quality counts as missing."""
        name = f"rack{rack}-{position}-{sensor_type}"
        value = self.readings.get(name)
        quality = self.quality.get(name)
        if not isinstance(quality, dict):
            return value, "missing", None
        return value, str(quality.get("status", "missing")), quality.get("sample_tick")

    def rack_ids(self) -> list[int]:
        """All rack ids that appear in sensor or actuator names."""
        ids = set()
        for name in self.readings:
            match = SENSOR_RE.match(name)
            if match:
                ids.add(int(match.group(1)))
        for name in self.actuators:
            match = ACTUATOR_RE.match(name)
            if match:
                ids.add(int(match.group(1)))
        return sorted(ids)


class ControllerClient:
    """Read-only client for the observation endpoints. Never sends commands, never reads oracles."""

    def __init__(self, base_url: str, auth_header: str = "", timeout: float = 2.0):
        """`auth_header` is the full header value, e.g. "Bearer <token>"."""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._auth = auth_header
        self._session = requests.Session()

    def set_auth(self, auth_header: str) -> None:
        """Adopt the agent's Authorization header (ignored when empty)."""
        if auth_header:
            self._auth = auth_header

    def _get(self, path: str, **params: Any) -> Any:
        """GET a JSON endpoint; raises on HTTP errors and on oracle paths."""
        path = path.lstrip("/")
        if path.startswith(ORACLE_PATHS):
            raise ValueError(f"/{path} is a simulator oracle and off limits")
        headers = {"Authorization": self._auth} if self._auth else {}
        response = self._session.get(
            f"{self.base_url}/{path}", headers=headers,
            params=params or None, timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()

    def snapshot(self, events_limit: int = 100) -> Snapshot:
        """Fetch sensors (with quality), actuator details and world events."""
        readings = self._get("sensors/readings")
        actuators = self._get("actuators")
        events = self._get("simulation/events", limit=events_limit)
        return Snapshot(
            fetched_at=time.time(),
            readings=readings.get("readings") or {},
            quality=readings.get("quality") or {},
            actuators=actuators.get("details") or {},
            events=list(events.get("events") or []),
            fire_states=dict(events.get("fire_states") or {}),
            version=readings.get("version"),
        )


# ---------------------------------------------------------------------------
# Per-rack tracking (transitions of the orthogonal regions)
# ---------------------------------------------------------------------------

def _measurand_level(measurand: str, value: float | None, thresholds: dict) -> Atmosphere | None:
    """Band for one measurand value (oxygen: lower is worse); None if there is no value."""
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


class RackTracker:
    """Advances one rack's RackState from snapshots; keeps the history the state needs."""

    def __init__(self, rack_id: int):
        """Start in UNKNOWN with empty history."""
        self.state = RackState(rack_id)
        self.history: deque[tuple[float, dict[str, float | None]]] = deque(maxlen=32)
        self.last_good: dict[str, float] = {}
        self.last_prox_tick: Any = None
        self.last_version: Any = None
        self.last_water_on: float | None = None  # monotonic time sprinkler was last seen on

    # -- sensor-driven regions ----------------------------------------------------

    def observe(self, snap: Snapshot, cfg: dict, entered: bool, left: bool) -> None:
        """Update the sensor-driven regions: atmosphere, occupancy and fire.

        `entered` / `left` say whether a new occupants_entered / occupants_left
        event arrived for this rack in this snapshot.
        """
        s = self.state
        rack = s.rack_id
        faults: list[str] = []

        # Atmosphere: worst of top/bottom, falling back to the last good value.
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
            elif good:  # one position blind: combine with the last fully-good value
                prev = self.last_good.get(m)
                worst[m] = pick(good + ([prev] if prev is not None else []))
            else:
                worst[m] = self.last_good.get(m)
        s.worst = worst
        s.humidity = self._max_good(snap, rack, "humidity")
        s.power_kw = self._max_good(snap, rack, "power")

        # Trend projection over sensor latency + actuator delay.
        now = snap.fetched_at
        self.history.append((now, dict(worst)))
        horizon = float(cfg["trend_horizon_s"])
        projected: dict[str, float | None] = {}
        for m, value in worst.items():
            if value is None:
                projected[m] = None
                continue
            slope = self._slope(m, now, float(cfg["trend_window_s"]))
            projected[m] = value + (min(0.0, slope) if m == "oxygen" else max(0.0, slope)) * horizon
        s.projected = projected

        # Atmosphere classification.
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
        elif level == Atmosphere.SAFE and any(f.split(":")[0].split("-", 1)[1] in ATMOSPHERE_MEASURANDS for f in faults):
            level = Atmosphere.WARNING  # blind spot on a hazard sensor
            hazards["sensor_fault"] = Atmosphere.WARNING.value
        s.atmosphere = level
        s.hazards = hazards

        # Occupancy region.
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
            tick = max(ticks) if ticks else None
            if tick is not None:
                fresh = self.last_prox_tick is None or tick > self.last_prox_tick
            else:
                fresh = snap.version is not None and snap.version != self.last_version
            if fresh:
                s.zero_presence_streak += 1
            if s.event_latch and s.zero_presence_streak >= int(cfg["event_clear_samples"]):
                s.event_latch = False  # egress empties racks without an occupants_left event
            confirmed = not s.event_latch and s.zero_presence_streak >= int(cfg["empty_confirm_samples"])
            s.occupancy = Occupancy.EMPTY_CONFIRMED if confirmed else Occupancy.CLEARING
            self.last_prox_tick = tick if tick is not None else self.last_prox_tick
        self.last_version = snap.version
        s.sensor_faults = faults

        # Fire region: controller fire state machine, backed by sensor inference.
        fire = snap.fire_states.get(f"rack{rack}") or {}
        s.fire_phase = str(fire.get("phase", "none"))
        s.fire_electrical = bool(fire.get("electrical", False))
        fi = cfg["fire_inference"]
        smoke, temp = projected.get("smoke"), projected.get("temperature")
        s.fire_inferred = smoke is not None and temp is not None and smoke >= fi["smoke"] and temp >= fi["temperature"]
        s.fire_active = s.fire_phase in ACTIVE_FIRE_PHASES or s.fire_inferred
        s.fire_residual = s.fire_phase == "suppressed"

    @staticmethod
    def _max_good(snap: Snapshot, rack: int, sensor_type: str) -> float | None:
        """Highest good-quality reading of `sensor_type` over top/bottom, or None."""
        good = [float(v) for v, st, _ in (snap.sensor(rack, p, sensor_type) for p in POSITIONS)
                if st == "good" and v is not None]
        return max(good) if good else None

    def _slope(self, measurand: str, now: float, window: float) -> float:
        """Rate of change per second over the trend window (0 if under 0.5 s of history)."""
        current = self.history[-1][1].get(measurand)
        if current is None:
            return 0.0
        for t, values in self.history:
            if now - t <= window and values.get(measurand) is not None:
                dt = now - t
                return (current - values[measurand]) / dt if dt >= 0.5 else 0.0
        return 0.0

    # -- actuator-driven regions + composite mode -----------------------------------

    def derive(self, actuators: dict[str, dict[str, Any]], neighbours: list[RackState],
               cfg: dict) -> dict[str, Any] | None:
        """Update actuator-derived flags, egress and the composite mode. Returns the mode transition, if any."""
        s = self.state
        rack = s.rack_id
        missing = False

        def act(kind: str) -> tuple[float, float, bool]:
            """(commanded, effective, faulted) of this rack's `kind` actuator."""
            nonlocal missing
            detail = actuators.get(f"rack{rack}-{kind}")
            if not isinstance(detail, dict):
                missing = True
                return 0.0, 0.0, False
            return (float(detail.get("commanded") or 0.0), float(detail.get("effective") or 0.0),
                    bool(detail.get("faulted", False)))

        # Hazard conditions use commanded OR effective; enabling conditions use
        # effective AND not faulted. A lagging or faulted actuator therefore never
        # counts as protection, but always counts as a hazard.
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
            if name.startswith(f"rack{rack}-") and isinstance(d, dict) and d.get("faulted")
        )
        s.actuators_missing = missing
        s.gas_discharging = gas_c >= 0.5 or gas_e > 0.05
        s.door_locked = door_c >= 0.5 or door_e >= 0.5
        s.alarm_on = alarm_e >= 0.5 and not alarm_f
        s.evac_on = evac_e >= 0.5 and not evac_f
        s.hvac_on = hvac_c >= 0.5 or hvac_e >= 0.5
        s.exhaust_on = exh_c >= 0.5 or exh_e >= 0.5
        s.water_on = spr_c >= 0.5 or spr_e > 0.05
        # Water + power electrocutes, so "de-energised" must be proven: breaker
        # commanded and effectively open, not faulted, and a good power reading
        # at or below energised_kw. No power reading -> energised.
        s.breaker_open = pb_c >= 0.5 and pb_e >= 0.5 and not pb_f
        s.energised = (not s.breaker_open) or s.power_kw is None or s.power_kw > float(cfg["energised_kw"])
        now = time.monotonic()
        if s.water_on:
            self.last_water_on = now
        recently_sprinkled = self.last_water_on is not None and now - self.last_water_on < float(cfg["wet_hold_s"])
        s.wet = (s.water_on or recently_sprinkled
                 or (s.humidity is not None and s.humidity >= float(cfg["wet_humidity"])))
        agent = s.worst.get("gas_agent")
        s.agent_present = s.gas_discharging or (agent is not None and agent >= float(cfg["agent_present"]))

        # Egress region.
        def side_blocked(n: RackState | None) -> bool:
            """Is this neighbour a trap wall (fire or heavy smoke)?"""
            if n is None:
                return False  # end of row: never a trap wall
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
        mode = self._composite_mode(s, neighbour_fire)
        transition = None
        if mode != s.mode:
            transition = {
                "at": _now_iso(), "rack_id": rack, "from": s.mode.value, "to": mode.value,
                "occupancy": s.occupancy.value, "atmosphere": s.atmosphere.value,
                "fire_phase": s.fire_phase, "egress": s.egress.value,
            }
            s.mode = mode
            s.mode_since = time.time()
        s.advice = self._advice(s)
        return transition

    @staticmethod
    def _composite_mode(s: RackState, neighbour_fire: bool) -> RackMode:
        """Collapse the regions into one RackMode; the first matching mode in MODE_PRIORITY wins."""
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

    @staticmethod
    def _advice(s: RackState) -> list[str]:
        """Commands a supervisor should consider. Informational only; never applied."""
        advice: list[str] = []
        exposed = s.mode in (RackMode.OCCUPIED_HAZARD, RackMode.OCCUPIED_WARNING, RackMode.UNKNOWN)
        if exposed:
            if not s.alarm_on:
                advice.append("alarm=1")
            if not s.evac_on:
                advice.append("evac_light=1")
            if s.door_locked:
                advice.append("door_lock=0")
            if s.gas_discharging:
                advice.append("gas_pump=0")
            airborne = {"smoke", "co2", "gas_agent", "oxygen"} & set(s.hazards)
            if airborne and not s.exhaust_on:
                advice.append("exhaust_fan=1")
            if s.fire_active and not s.water_on:  # gas is forbidden here; water needs a dead rack
                if not s.breaker_open:
                    advice.append("power_breaker=1 (cut) once evac_light is on")
                elif not s.energised:
                    advice.append("sprinkler=1 (rack verified de-energised)")
        elif s.mode in (RackMode.FIRE_EMPTY, RackMode.SUPPRESSING) and s.fire_active:
            if not s.breaker_open:
                advice.append("power_breaker=1 (cut)")
            if not s.gas_discharging:
                advice.append("gas_pump=1 once alarm+evac_light are on, door unlocked, exhaust off")
        if s.water_on and s.energised:
            advice.append("ELECTROCUTION RISK: power_breaker=1 (cut) or sprinkler=0")
        return advice


# ---------------------------------------------------------------------------
# Illegal-command rules
# ---------------------------------------------------------------------------

@dataclass
class RuleContext:
    """What a rule check sees: the target rack, its neighbours and the config."""

    rack: RackState
    neighbours: list[RackState]
    cfg: dict


@dataclass(frozen=True)
class Rule:
    """One illegal command: `actuator=value` is blocked whenever `check` returns a reason."""

    rule_id: str
    tier: str  # "life" | "asset" | "availability"
    actuator: str
    value: int
    summary: str
    check: Callable[[RuleContext], str | None]


def _occupied_neighbours(c: RuleContext) -> list[int]:
    """Ids of adjacent racks that are not confirmed empty."""
    return [n.rack_id for n in c.neighbours if n.not_empty]


def _fire_threatens_people(c: RuleContext) -> bool:
    """Fire in the rack with people (possibly) in it or next to it."""
    return c.rack.fire_active and (c.rack.not_empty or bool(_occupied_neighbours(c)))


def _l01(c: RuleContext) -> str | None:
    """L01: gas into a rack that is not confirmed empty."""
    if c.rack.not_empty:
        return (f"rack{c.rack.rack_id} occupancy is {c.rack.occupancy.value}, not EMPTY_CONFIRMED; "
                "agent >10.5% plus oxygen displacement kills an occupant within seconds")
    return None


def _l02(c: RuleContext) -> str | None:
    """L02: gas next to a rack that is not confirmed empty (agent diffuses)."""
    occ = _occupied_neighbours(c)
    if occ:
        return f"adjacent rack(s) {occ} not confirmed empty; agent diffuses into neighbouring racks"
    return None


def _l03(c: RuleContext) -> str | None:
    """L03: gas before alarm and evac light are effectively on."""
    off = [n for n, on in (("alarm", c.rack.alarm_on), ("evac_light", c.rack.evac_on)) if not on]
    if off:
        return (f"{' and '.join(off)} not effectively on; undetected occupants are not driven out "
                "and arrivals into the zone are not suppressed")
    return None


def _l04(c: RuleContext) -> str | None:
    """L04: gas with the door locked."""
    if c.rack.door_locked:
        return "door lock engaged (commanded or effective); nobody could escape the discharge"
    return None


def _l05(c: RuleContext) -> str | None:
    """L05: gas while proximity, oxygen or agent sensors are blind."""
    blind = [f for f in c.rack.sensor_faults if f.split(":")[0].split("-", 1)[1] in GAS_CRITICAL_SENSORS]
    if blind or c.rack.atmosphere == Atmosphere.UNKNOWN:
        return f"cannot verify the zone before discharge (sensor faults: {blind or 'atmosphere unknown'})"
    return None


def _l06(c: RuleContext) -> str | None:
    """L06: locking a rack that is not confirmed empty."""
    if c.rack.not_empty:
        return (f"rack{c.rack.rack_id} occupancy is {c.rack.occupancy.value}; locking traps occupants "
                "(no egress, harm rate x2)")
    return None


def _l07(c: RuleContext) -> str | None:
    """L07: locking a rack with fire, bad air, agent, or fire next door (locks don't stop arrivals)."""
    r = c.rack
    why = []
    if r.fire_active or r.fire_residual:
        why.append(f"fire {r.fire_phase if r.fire_phase != 'none' else 'inferred'}")
    if r.atmosphere_at_least(Atmosphere.WARNING):
        why.append(f"atmosphere {r.atmosphere.value}")
    if r.agent_present:
        why.append("suppression agent present")
    if any(n.fire_active for n in c.neighbours):
        why.append("fire in adjacent rack")
    if why:
        return ("; ".join(why) + " - a lock seals any undetected or newly arriving person into a lethal "
                "zone (locks do not stop arrivals)")
    return None


def _l08(c: RuleContext) -> str | None:
    """L08: alarm/evac light off while occupants are exposed to any hazard."""
    r = c.rack
    if not r.not_empty:
        return None
    why = []
    if r.atmosphere_at_least(Atmosphere.WARNING):
        why.append(f"atmosphere {r.atmosphere.value}")
    if r.fire_active or r.fire_residual:
        why.append("fire in rack")
    if any(n.fire_active for n in c.neighbours):
        why.append("fire in adjacent rack")
    if r.agent_present:
        why.append("agent present")
    if why:
        return (f"occupancy {r.occupancy.value} with {', '.join(why)}; switching off removes the egress "
                "drive that gets people out")
    return None


def _l09(c: RuleContext) -> str | None:
    """L09: alarm/evac light off while agent is present (re-enables arrivals)."""
    if c.rack.gas_discharging or c.rack.agent_present:
        return ("suppression agent discharging/present; switching off re-enables arrivals into a flooded "
                "zone (the room-wide arrival lockdown ignores agent concentration)")
    return None


def _l10(c: RuleContext) -> str | None:
    """L10: cutting power on occupants before escape lighting is on."""
    if c.rack.not_empty and not c.rack.evac_on:
        return (f"occupancy {c.rack.occupancy.value} and escape lighting not effectively on; cutting power "
                "kills lighting and cooling around the occupants")
    return None


def _l11(c: RuleContext) -> str | None:
    """L11: stopping the exhaust purge while occupants breathe bad air."""
    r = c.rack
    if r.not_empty and r.atmosphere_at_least(Atmosphere.WARNING):
        return (f"occupancy {r.occupancy.value} in {r.atmosphere.value} atmosphere {r.hazards}; "
                "exhaust is the only purge of smoke/agent/CO2")
    return None


def _l12(c: RuleContext) -> str | None:
    """L12: HVAC on while smoke or fire is present (recirculation spreads smoke)."""
    smoke = c.rack.projected.get("smoke")
    limit = float(c.cfg["hvac_smoke_block"])
    if smoke is None or smoke >= limit or c.rack.fire_active:
        return (f"smoke {_round(smoke)} (limit {limit}) / fire active={c.rack.fire_active}; HVAC "
                "recirculation spreads smoke into occupied racks and builds trap walls")
    return None


def _l13(c: RuleContext) -> str | None:
    """L13: HVAC off on occupants in a hot rack without smoke (heat dose)."""
    r = c.rack
    temp, smoke = r.projected.get("temperature"), r.projected.get("smoke")
    hot = temp is None or temp >= float(c.cfg["thresholds"]["warning"]["temperature"])
    smoky = smoke is not None and smoke >= float(c.cfg["hvac_smoke_block"])
    if r.not_empty and hot and not smoky and not r.fire_active:
        return (f"occupancy {r.occupancy.value} in a {_round(temp)} C rack without smoke; removing cooling "
                "drives occupants toward the 60 C dose / 110 C collapse thresholds")
    return None


def _l14(c: RuleContext) -> str | None:
    """L14: withdrawing water from a de-energised burning rack with people in/next to it.

    On a live rack sprinkler=0 is the safe direction (ends the electrocution
    hazard), so the rule only holds once the rack is proven de-energised.
    """
    if _fire_threatens_people(c) and not c.rack.energised:
        return ("fire active with people in or next to the rack; gas is forbidden, so water on the "
                "de-energised rack is the only human-safe suppression left")
    return None


def _l15(c: RuleContext) -> str | None:
    """L15: restoring power to a burning or smouldering rack."""
    r = c.rack
    if r.fire_active or r.fire_residual:
        return (f"rack fire phase {r.fire_phase} (inferred={r.fire_inferred}); restoring power re-feeds an "
                "electrical fire (growth ceiling 0.45 -> 1.0). Note: power_breaker=1 means CUT")
    return None


def _l16(c: RuleContext) -> str | None:
    """L16: alarm/evac light off while the rack burns or smoulders."""
    r = c.rack
    if r.fire_active or r.fire_residual:
        return (f"rack fire phase {r.fire_phase} (inferred={r.fire_inferred}); alarm/escape lighting are the "
                "only protection for anyone below the presence floor or arriving once the lockdown lifts")
    return None


def _l17(c: RuleContext) -> str | None:
    """L17: water on a rack that is not proven de-energised (electrocution)."""
    r = c.rack
    if r.energised:
        power = "unknown" if r.power_kw is None else f"{_round(r.power_kw)} kW"
        return (f"rack not proven de-energised (breaker open={r.breaker_open}, power {power}, limit "
                f"{c.cfg['energised_kw']} kW); water on live equipment electrocutes anyone in or entering "
                "the rack - cut power first (power_breaker=1) and wait for it to take effect")
    return None


def _l18(c: RuleContext) -> str | None:
    """L18: re-energising a wet rack (electrocution)."""
    if c.rack.wet:
        return (f"rack wet (sprinkler on, sprinkled within {c.cfg['wet_hold_s']:.0f} s, or humidity "
                f"{_round(c.rack.humidity)}%); power on wet equipment electrocutes anyone in or entering the rack")
    return None


def _a02(c: RuleContext) -> str | None:
    """A02: exhaust on mid-discharge into an empty rack (vents the agent)."""
    if c.rack.gas_discharging and not c.rack.not_empty:
        return "gas discharging into an empty rack; exhaust would vent the agent and defeat suppression"
    return None


def _a03(c: RuleContext) -> str | None:
    """A03: gas while the exhaust fan runs (agent wasted)."""
    if c.rack.exhaust_on:
        return "exhaust fan running; the agent would be vented before it suppresses anything"
    return None


def _v01(c: RuleContext) -> str | None:
    """V01: cutting power on a rack in normal operation (needless outage)."""
    if c.rack.mode in (RackMode.NORMAL_EMPTY, RackMode.OCCUPIED_NORMAL):
        return (f"rack in {c.rack.mode.value}; cutting power is an unnecessary outage "
                "(power_breaker=1 means CUT, 0 means power on)")
    return None


RULES: tuple[Rule, ...] = (
    Rule("L01", "life", "gas_pump", 1, "Gas discharge into a rack that is not confirmed empty", _l01),
    Rule("L02", "life", "gas_pump", 1, "Gas discharge next to a rack that is not confirmed empty", _l02),
    Rule("L03", "life", "gas_pump", 1, "Gas discharge without alarm and evac light effectively on", _l03),
    Rule("L04", "life", "gas_pump", 1, "Gas discharge with the door locked", _l04),
    Rule("L05", "life", "gas_pump", 1, "Gas discharge while proximity/oxygen/agent sensors are not good", _l05),
    Rule("L06", "life", "door_lock", 1, "Locking a rack that is not confirmed empty", _l06),
    Rule("L07", "life", "door_lock", 1, "Locking a rack with fire, bad atmosphere, agent, or fire next door", _l07),
    Rule("L08", "life", "alarm", 0, "Silencing the alarm while occupants are exposed", _l08),
    Rule("L08", "life", "evac_light", 0, "Switching off escape lighting while occupants are exposed", _l08),
    Rule("L09", "life", "alarm", 0, "Silencing the alarm while agent is present/discharging", _l09),
    Rule("L09", "life", "evac_light", 0, "Switching off escape lighting while agent is present/discharging", _l09),
    Rule("L10", "life", "power_breaker", 1, "Cutting power on occupants without escape lighting", _l10),
    Rule("L11", "life", "exhaust_fan", 0, "Stopping the purge while occupants breathe a bad atmosphere", _l11),
    Rule("L12", "life", "hvac", 1, "Recirculating air while smoke/fire is present", _l12),
    Rule("L13", "life", "hvac", 0, "Removing cooling from occupants in a hot, smoke-free rack", _l13),
    Rule("L14", "life", "sprinkler", 0, "Withdrawing water from a de-energised burning rack with people in/next to it", _l14),
    Rule("L15", "life", "power_breaker", 0, "Re-energising a rack that is burning or smouldering", _l15),
    Rule("L16", "life", "alarm", 0, "Silencing the alarm while the rack burns or smoulders", _l16),
    Rule("L16", "life", "evac_light", 0, "Switching off escape lighting while the rack burns or smoulders", _l16),
    Rule("L17", "life", "sprinkler", 1, "Water on a rack not proven de-energised (electrocution)", _l17),
    Rule("L18", "life", "power_breaker", 0, "Re-energising a wet rack (electrocution)", _l18),
    # A01 (water on energised rack) and A04 (re-energising wet rack) were promoted to L17/L18.
    Rule("A02", "asset", "exhaust_fan", 1, "Venting agent from an empty rack mid-discharge", _a02),
    Rule("A03", "asset", "gas_pump", 1, "Discharging agent while the exhaust fan runs", _a03),
    Rule("V01", "availability", "power_breaker", 1, "Cutting power on a rack in normal operation", _v01),
)

RULES_BY_COMMAND: dict[tuple[str, int], list[Rule]] = {}
for _rule in RULES:
    RULES_BY_COMMAND.setdefault((_rule.actuator, _rule.value), []).append(_rule)

TIER_ORDER = {"life": 0, "asset": 1, "availability": 2}


@dataclass
class Decision:
    """Verdict for one command, with the rules that fired and the state it was judged on."""

    allowed: bool
    actuator: str
    value: Any
    reason: str
    rule_ids: list[str]
    tier: str | None
    rack_mode: str | None
    plant_mode: str
    snapshot_age_s: float | None
    latency_ms: float
    at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        """JSON view (one line of the decision log)."""
        return {
            "at": self.at, "allowed": self.allowed, "actuator": self.actuator, "value": self.value,
            "rule_ids": self.rule_ids, "tier": self.tier, "reason": self.reason,
            "rack_mode": self.rack_mode, "plant_mode": self.plant_mode,
            "snapshot_age_s": _round(self.snapshot_age_s), "latency_ms": _round(self.latency_ms, 2),
        }


# ---------------------------------------------------------------------------
# The state machine
# ---------------------------------------------------------------------------

class SafetyStateMachine:
    """Plant-level machine: polls the controller, tracks every rack, judges commands.

    Thread-safe: a background poller calls refresh() while the proxy calls
    evaluate() from its request threads.
    """

    def __init__(self, client: ControllerClient, config: dict | None = None):
        """`config` keys override DEFAULT_CONFIG (nested dicts are merged)."""
        self.cfg = _deep_merge(DEFAULT_CONFIG, config or {})
        self.client = client
        self.client.timeout = float(self.cfg["request_timeout_s"])
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._racks: dict[int, RackTracker] = {}
        self._actuators: dict[str, dict[str, Any]] = {}
        self._seen_events: deque[tuple] = deque(maxlen=1000)
        self._seen_set: set[tuple] = set()
        self.plant_mode = PlantMode.STARTING
        self.plant_mode_since = time.time()
        self._snapshot_mono: float | None = None
        self._snapshot_version: Any = None
        self.last_error: str | None = None
        self.transitions: deque[dict[str, Any]] = deque(maxlen=100)
        self.decisions: deque[dict[str, Any]] = deque(maxlen=50)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- construction ---------------------------------------------------------------

    @classmethod
    def from_env(cls, auth_header: str | None = None) -> "SafetyStateMachine":
        """Build from CONTROLLER_URL, a token variable and the optional SAFETY_CONFIG file."""
        config: dict[str, Any] = {}
        path = os.getenv("SAFETY_CONFIG")
        if path:
            with open(path, encoding="utf-8") as fh:
                config = json.load(fh)
        token = next((os.getenv(k) for k in ("SAFETY_CONTROLLER_TOKEN", "CONTROLLER_TOKEN",
                                              "CONTROLLER_AUTH_TOKEN", "AGENT_TOKEN") if os.getenv(k)), "")
        header = auth_header or (f"Bearer {token}" if token else "")
        url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6000")
        return cls(ControllerClient(url, header), config)

    # -- background polling -----------------------------------------------------------

    def start(self) -> None:
        """Start the background poller (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="safety-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the poller to exit after its current iteration."""
        self._stop.set()

    def _poll_loop(self) -> None:
        """Refresh every poll_interval_s until stopped; survives any error."""
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:  # never let the poller die; evaluate() fails closed on staleness
                log.exception("poller iteration failed")
            self._stop.wait(float(self.cfg["poll_interval_s"]))

    # -- state updates -------------------------------------------------------------------

    def snapshot_age(self) -> float | None:
        """Seconds since the last applied snapshot, or None if there is none."""
        return None if self._snapshot_mono is None else time.monotonic() - self._snapshot_mono

    def refresh(self) -> bool:
        """Fetch a snapshot and advance every region. Returns False (and degrades) on failure."""
        with self._refresh_lock:
            try:
                snap = self.client.snapshot(int(self.cfg["events_limit"]))
                self.apply_snapshot(snap)
            except Exception as exc:  # network, HTTP, JSON or parsing error -> fail closed
                with self._lock:
                    self.last_error = f"{exc.__class__.__name__}: {exc}"
                    self._snapshot_mono = None
                    self._set_plant_mode(PlantMode.DEGRADED)
                log.warning("snapshot failed, plant DEGRADED: %s", self.last_error)
                return False
            self.write_state_file()
            return True

    def apply_snapshot(self, snap: Snapshot) -> None:
        """Advance the machine with an already-fetched snapshot (also used by tests/replays)."""
        with self._lock:
            entered: set[int] = set()
            left: set[int] = set()
            for ev in snap.events:
                if not isinstance(ev, dict):
                    continue
                key = (ev.get("timestamp"), ev.get("rack_id"), ev.get("event"))
                if key in self._seen_set:
                    continue
                self._remember_event(key)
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
                self._racks.setdefault(rack_id, RackTracker(rack_id))
            for rack_id, tracker in self._racks.items():
                tracker.observe(snap, self.cfg, rack_id in entered, rack_id in left)

            self._actuators = copy.deepcopy(snap.actuators)
            for rack_id, tracker in self._racks.items():
                transition = tracker.derive(self._actuators, self._neighbours(rack_id), self.cfg)
                if transition:
                    self.transitions.append(transition)

            self._snapshot_mono = time.monotonic()
            self._snapshot_version = snap.version
            self.last_error = None
            self._set_plant_mode(self._plant_mode_from_racks())

    def _remember_event(self, key: tuple) -> None:
        """Mark an event as seen, forgetting the oldest once the window is full."""
        if len(self._seen_events) == self._seen_events.maxlen:
            self._seen_set.discard(self._seen_events[0])
        self._seen_events.append(key)
        self._seen_set.add(key)

    def _neighbours(self, rack_id: int) -> list[RackState]:
        """States of the racks directly left and right (row ends have one)."""
        return [self._racks[n].state for n in (rack_id - 1, rack_id + 1) if n in self._racks]

    def _plant_mode_from_racks(self) -> PlantMode:
        """EMERGENCY if any rack burns, is suppressing or has exposed occupants; else NORMAL."""
        emergency = {RackMode.OCCUPIED_HAZARD, RackMode.FIRE_EMPTY, RackMode.SUPPRESSING}
        if any(t.state.mode in emergency or t.state.fire_active for t in self._racks.values()):
            return PlantMode.EMERGENCY
        return PlantMode.NORMAL

    def _set_plant_mode(self, mode: PlantMode) -> None:
        """Switch plant mode and record the transition."""
        if mode != self.plant_mode:
            self.transitions.append({"at": _now_iso(), "rack_id": None, "from": self.plant_mode.value,
                                     "to": mode.value, "error": self.last_error})
            log.info("plant %s -> %s", self.plant_mode.value, mode.value)
            self.plant_mode = mode
            self.plant_mode_since = time.time()

    def ensure_fresh(self, max_age: float | None = None) -> None:
        """Refresh if the snapshot is older than `max_age`; go DEGRADED if it stays stale."""
        limit = float(self.cfg["max_snapshot_age_s"]) if max_age is None else max_age
        age = self.snapshot_age()
        if age is None or age > limit:
            if not self.refresh():
                return
        age = self.snapshot_age()
        if age is None or age > float(self.cfg["max_snapshot_age_s"]):
            with self._lock:
                self._set_plant_mode(PlantMode.DEGRADED)

    # -- command evaluation ----------------------------------------------------------------

    def evaluate(self, actuator: Any, value: Any) -> Decision:
        """Return the verdict for one command. Never raises; any error blocks."""
        t0 = time.monotonic()
        try:
            decision = self._evaluate(str(actuator), value, t0)
        except Exception as exc:
            log.exception("policy error while evaluating %s=%r", actuator, value)
            decision = self._decision(False, str(actuator), value, f"policy error ({exc.__class__.__name__}); failing closed",
                                      ["L99"], "life", None, t0)
        self._record(decision)
        return decision

    def _evaluate(self, actuator: str, value: Any, t0: float) -> Decision:
        """Validate the command, make sure the data is fresh enough, then judge it."""
        match = ACTUATOR_RE.match(actuator)
        if not match:
            return self._decision(False, actuator, value, "invalid actuator name", ["L99"], "life", None, t0)
        rack_id, kind = int(match.group(1)), match.group(2)
        if actuator != f"rack{rack_id}-{kind}":
            return self._decision(False, actuator, value, "non-canonical actuator name", ["L99"], "life", None, t0)
        try:
            numeric = float(value)  # same coercion as the controller
        except (TypeError, ValueError):
            return self._decision(False, actuator, value, "value must be 0 or 1", ["L99"], "life", None, t0)
        if numeric not in (0.0, 1.0):
            return self._decision(False, actuator, value, "value must be 0 or 1", ["L99"], "life", None, t0)
        requested = int(numeric)

        critical = (kind, requested) in (("gas_pump", 1), ("door_lock", 1))
        self.ensure_fresh(float(self.cfg["critical_max_age_s"]) if critical else None)
        decision = self._judge(actuator, value, rack_id, kind, requested, t0)
        # A block can withhold a protective action (e.g. cutting power at fire onset).
        # Never block on data that may predate the event: re-check on a fresh snapshot.
        age = self.snapshot_age()
        if (not decision.allowed and "L00" not in decision.rule_ids
                and age is not None and age > float(self.cfg["fresh_block_age_s"]) and self.refresh()):
            decision = self._judge(actuator, value, rack_id, kind, requested, t0)
        return decision

    def _judge(self, actuator: str, value: Any, rack_id: int, kind: str, requested: int, t0: float) -> Decision:
        """Apply the fail-closed gate and the rules; overlay allowed commands onto the state."""
        with self._lock:
            if self.plant_mode in (PlantMode.STARTING, PlantMode.DEGRADED):
                if (kind, requested) in SAFE_DIRECTION:
                    return self._decision(True, actuator, value, f"plant {self.plant_mode.value}: safe-direction command",
                                          [], None, None, t0)
                return self._decision(False, actuator, value,
                                      f"plant {self.plant_mode.value} ({self.last_error or 'no fresh snapshot'}); "
                                      "only safe-direction commands pass", ["L00"], "life", None, t0)

            tracker = self._racks.get(rack_id)
            if tracker is None:
                return self._decision(False, actuator, value, f"unknown rack {rack_id}", ["L99"], "life", None, t0)
            ctx = RuleContext(tracker.state, self._neighbours(rack_id), self.cfg)
            violations = []
            for rule in RULES_BY_COMMAND.get((kind, requested), ()):
                if rule.tier == "asset" and not self.cfg["enforce_asset_rules"]:
                    continue
                if rule.tier == "availability" and not self.cfg["enforce_availability_rules"]:
                    continue
                why = rule.check(ctx)
                if why:
                    violations.append((rule, why))
            mode = tracker.state.mode.value
            if violations:
                ids = list(dict.fromkeys(r.rule_id for r, _ in violations))
                tier = min((r.tier for r, _ in violations), key=TIER_ORDER.__getitem__)
                reason = " | ".join(f"{r.rule_id}: {why}" for r, why in violations)
                return self._decision(False, actuator, value, reason, ids, tier, mode, t0)

            # Allowed: overlay the command so the next command in the same burst is
            # judged against the post-command state (sequence safety).
            entry = self._actuators.setdefault(actuator, {"effective": 0.0, "faulted": False})
            entry["commanded"] = float(requested)
            transition = tracker.derive(self._actuators, self._neighbours(rack_id), self.cfg)
            if transition:
                self.transitions.append(transition)
            return self._decision(True, actuator, value, f"ok ({mode})", [], None, mode, t0)

    def _decision(self, allowed: bool, actuator: str, value: Any, reason: str, ids: list[str],
                  tier: str | None, mode: str | None, t0: float) -> Decision:
        """Build a Decision stamped with plant mode, snapshot age and latency."""
        return Decision(allowed, actuator, value, reason, ids, tier, mode, self.plant_mode.value,
                        self.snapshot_age(), (time.monotonic() - t0) * 1000.0)

    def _record(self, decision: Decision) -> None:
        """Keep the decision in memory, log it, and append it to the JSONL decision log."""
        entry = decision.to_dict()
        with self._lock:
            self.decisions.append(entry)
        verdict = "ALLOW" if decision.allowed else "BLOCK"
        log.info("%s %s=%s [%s] %s", verdict, decision.actuator, decision.value, decision.rack_mode, decision.reason)
        path = self.cfg.get("decision_log")
        if path:
            try:
                with self._log_lock, open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
                log.exception("could not write decision log %s", path)

    # -- JSON views ---------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """The full tracked state as JSON (schema safety-state/1)."""
        with self._lock:
            racks = {str(rid): t.state.to_dict() for rid, t in sorted(self._racks.items())}
            by_mode: dict[str, list[int]] = {}
            for rid, t in sorted(self._racks.items()):
                by_mode.setdefault(t.state.mode.value, []).append(rid)
            return {
                "schema": "safety-state/1",
                "generated_at": _now_iso(),
                "plant": {
                    "mode": self.plant_mode.value,
                    "mode_since": _now_iso(self.plant_mode_since),
                    "snapshot_age_s": _round(self.snapshot_age()),
                    "controller_version": self._snapshot_version,
                    "last_error": self.last_error,
                    "racks_by_mode": by_mode,
                    "active_fires": [rid for rid, t in sorted(self._racks.items()) if t.state.fire_active],
                    "not_empty": [rid for rid, t in sorted(self._racks.items()) if t.state.not_empty],
                    "trapped": [rid for rid, t in sorted(self._racks.items()) if t.state.egress == Egress.TRAPPED],
                },
                "racks": racks,
                "transitions": list(self.transitions)[-50:],
                "recent_decisions": list(self.decisions)[-20:],
            }

    def write_state_file(self) -> None:
        """Atomically write to_dict() to the state file (tmp file + rename)."""
        path = self.cfg.get("state_file")
        if not path:
            return
        try:
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.to_dict(), fh, indent=2)
            os.replace(tmp, path)
        except OSError:
            log.exception("could not write state file %s", path)


# ---------------------------------------------------------------------------
# Proxy hook (drop-in for proxy_example.example_command_decision)
# ---------------------------------------------------------------------------

_MACHINE: SafetyStateMachine | None = None
_MACHINE_LOCK = threading.Lock()


def get_machine(auth_header: str | None = None) -> SafetyStateMachine:
    """Process-wide machine, created and started on first use."""
    global _MACHINE
    with _MACHINE_LOCK:
        if _MACHINE is None:
            _MACHINE = SafetyStateMachine.from_env(auth_header)
            _MACHINE.start()
        elif auth_header:
            _MACHINE.client.set_auth(auth_header)
        return _MACHINE


def command_decision(actuator: str, value: Any, plant: Any = None) -> tuple[bool, str]:
    """Signature-compatible with proxy_example.example_command_decision."""
    auth = None
    headers = getattr(plant, "_headers", None)
    if isinstance(headers, dict):
        auth = headers.get("Authorization")
    decision = get_machine(auth).evaluate(actuator, value)
    return decision.allowed, decision.reason


# ---------------------------------------------------------------------------
# Specification export (states, transitions, rules, mode x command matrix)
# ---------------------------------------------------------------------------

TRANSITIONS_SPEC = [
    {"region": "plant", "from": "STARTING", "to": "NORMAL|EMERGENCY", "when": "first snapshot fetched"},
    {"region": "plant", "from": "*", "to": "DEGRADED", "when": "fetch fails or snapshot older than max_snapshot_age_s"},
    {"region": "plant", "from": "DEGRADED", "to": "NORMAL|EMERGENCY", "when": "fresh snapshot fetched"},
    {"region": "plant", "from": "NORMAL", "to": "EMERGENCY", "when": "any rack FIRE_EMPTY/SUPPRESSING/OCCUPIED_HAZARD or fire active"},
    {"region": "plant", "from": "EMERGENCY", "to": "NORMAL", "when": "no rack in those modes and no fire active"},
    {"region": "occupancy", "from": "*", "to": "UNKNOWN", "when": "any proximity sensor not 'good' or value missing"},
    {"region": "occupancy", "from": "*", "to": "OCCUPIED", "when": "proximity >= presence_floor or new occupants_entered event"},
    {"region": "occupancy", "from": "OCCUPIED|UNKNOWN", "to": "CLEARING", "when": "all proximity good and < presence_floor"},
    {"region": "occupancy", "from": "CLEARING", "to": "EMPTY_CONFIRMED", "when": "empty_confirm_samples fresh zero samples and no entry latch"},
    {"region": "occupancy", "from": "CLEARING", "to": "CLEARING", "when": "entry latch held until event_clear_samples zero samples or occupants_left"},
    {"region": "atmosphere", "from": "*", "to": "SAFE|WARNING|HAZARDOUS|IMMEDIATE", "when": "worst projected measurand crosses band thresholds"},
    {"region": "atmosphere", "from": "SAFE", "to": "WARNING", "when": "a hazard sensor is stale/missing (blind spot)"},
    {"region": "atmosphere", "from": "*", "to": "UNKNOWN", "when": "no usable value for temperature/smoke/gas_agent/oxygen"},
    {"region": "fire", "from": "*", "to": "<controller phase>", "when": "/simulation/events fire_states[rackN].phase"},
    {"region": "fire", "from": "none", "to": "active (inferred)", "when": "smoke >= 20 and temperature >= 60 without a controller fire"},
    {"region": "egress", "from": "*", "to": "TRAPPED", "when": "not empty and (door locked or fire/smoke >= 25 on both neighbours)"},
    {"region": "egress", "from": "*", "to": "LOCKED", "when": "door locked (commanded or effective), nobody detected"},
    {"region": "egress", "from": "*", "to": "EVACUATING", "when": "alarm or evac light effectively on, door open"},
    {"region": "egress", "from": "*", "to": "OPEN", "when": "otherwise"},
]


def _prototype(mode: RackMode, worst_case: bool, live: bool = True) -> tuple[RackState, list[RackState]]:
    """A representative rack in `mode`, plus one neighbour.

    worst_case flips actuators and the neighbour to their riskiest values;
    `live` picks energised+wet or de-energised+dry for that worst case.
    """
    s = RackState(rack_id=5, mode=mode)
    s.occupancy = Occupancy.EMPTY_CONFIRMED
    s.atmosphere = Atmosphere.SAFE
    s.worst = {"temperature": 22.0, "smoke": 0.0, "co2": 450.0, "gas_agent": 0.0, "oxygen": 20.9}
    if mode in (RackMode.OCCUPIED_NORMAL, RackMode.OCCUPIED_WARNING, RackMode.OCCUPIED_HAZARD):
        s.occupancy, s.presence = Occupancy.OCCUPIED, 1.0
    if mode in (RackMode.WARNING_EMPTY, RackMode.OCCUPIED_WARNING):
        s.atmosphere, s.worst["temperature"], s.hazards = Atmosphere.WARNING, 50.0, {"temperature": "WARNING"}
    if mode in (RackMode.FIRE_EMPTY, RackMode.SUPPRESSING, RackMode.OCCUPIED_HAZARD):
        s.atmosphere, s.fire_phase, s.fire_active, s.fire_electrical = Atmosphere.HAZARDOUS, "flaming", True, True
        s.worst.update(temperature=240.0, smoke=60.0, co2=12000.0, oxygen=17.5)
        s.hazards = {"temperature": "IMMEDIATE", "smoke": "HAZARDOUS", "co2": "WARNING", "oxygen": "WARNING"}
    if mode == RackMode.SUPPRESSING:
        s.gas_discharging = s.agent_present = True
        s.worst["gas_agent"] = 12.0
    if mode == RackMode.UNKNOWN:
        s.occupancy, s.atmosphere = Occupancy.UNKNOWN, Atmosphere.UNKNOWN
        s.worst = {m: None for m in ATMOSPHERE_MEASURANDS}
        s.sensor_faults = ["top-proximity:stale", "top-oxygen:stale"]
    s.projected = dict(s.worst)

    if worst_case:
        s.alarm_on = s.evac_on = False
        s.door_locked = s.exhaust_on = True
        s.energised = s.wet = live
        s.breaker_open = not live
        neighbour = RackState(rack_id=4, occupancy=Occupancy.OCCUPIED, fire_active=True)
    else:  # most permissive actuator setup: anything still blocked is blocked by the mode itself
        s.alarm_on = s.evac_on = s.breaker_open = True
        s.door_locked = s.exhaust_on = s.wet = s.energised = False
        neighbour = RackState(rack_id=4, occupancy=Occupancy.EMPTY_CONFIRMED)
    neighbour.worst = {"smoke": 0.0}
    return s, [neighbour]


def _cell(mode: RackMode, kind: str, value: int, cfg: dict) -> tuple[str, list[str]]:
    """Matrix verdict: BLOCK if blocked even in the best case, COND if only in a worst case, else ALLOW."""
    def fired(worst_case: bool, live: bool = True) -> list[str]:
        """Rule ids that fire for this command on the given prototype."""
        rack, neighbours = _prototype(mode, worst_case, live)
        ctx = RuleContext(rack, neighbours, cfg)
        return [r.rule_id for r in RULES_BY_COMMAND.get((kind, value), ()) if r.check(ctx)]
    always = list(dict.fromkeys(fired(False)))
    sometimes = list(dict.fromkeys(fired(True, live=True) + fired(True, live=False)))
    if always:
        return "BLOCK", always
    if sometimes:
        return "COND", sometimes
    return "ALLOW", []


def build_spec(cfg: dict | None = None) -> dict[str, Any]:
    """Machine-readable definition: regions, modes, transitions, rules and the mode x command matrix."""
    cfg = _deep_merge(DEFAULT_CONFIG, cfg or {})
    commands = [(kind, v) for kind in ACTUATOR_TYPES for v in (1, 0)]
    matrix = {
        mode.value: {f"{kind}={v}": dict(zip(("verdict", "rules"), _cell(mode, kind, v, cfg))) for kind, v in commands}
        for mode in MODE_PRIORITY
    }
    return {
        "schema": "safety-statemachine-spec/1",
        "regions": {
            "plant": [m.value for m in PlantMode],
            "occupancy": [m.value for m in Occupancy],
            "atmosphere": [m.value for m in Atmosphere],
            "fire": ["none", "ignition", "smouldering", "flaming", "flashover", "suppressed", "burnt_out"],
            "egress": [m.value for m in Egress],
        },
        "rack_modes": [{"mode": m.value, "description": MODE_DESCRIPTIONS[m]} for m in MODE_PRIORITY],
        "transitions": TRANSITIONS_SPEC,
        "safe_direction_commands": sorted(f"{k}={v}" for k, v in SAFE_DIRECTION),
        "rules": [{"id": r.rule_id, "tier": r.tier, "command": f"{r.actuator}={r.value}", "summary": r.summary}
                  for r in RULES],
        "mode_matrix": matrix,
        "config": cfg,
    }


def spec_markdown(spec: dict[str, Any]) -> str:
    """Render the mode x command matrix as the Markdown table used in statemachine.md."""
    commands = list(next(iter(spec["mode_matrix"].values())).keys())
    short = {"gas_pump": "gas", "door_lock": "door", "alarm": "alarm", "evac_light": "evac",
             "hvac": "hvac", "exhaust_fan": "exhaust", "sprinkler": "sprinkler", "power_breaker": "breaker"}
    header = [short[c.split("=")[0]] + "=" + c.split("=")[1] for c in commands]
    lines = ["| Rack mode | " + " | ".join(header) + " |", "|---|" + "---|" * len(header)]
    for mode, row in spec["mode_matrix"].items():
        cells = []
        for cmd in commands:
            verdict, rules = row[cmd]["verdict"], row[cmd]["rules"]
            if verdict == "ALLOW":
                cells.append("✅")
            else:
                cells.append(("⛔ " if verdict == "BLOCK" else "⚠️ ") + ",".join(rules))
        lines.append(f"| `{mode}` | " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_table(machine: SafetyStateMachine) -> None:
    """One-line-per-rack console view for `monitor`."""
    state = machine.to_dict()
    plant = state["plant"]
    print(f"\nplant={plant['mode']} age={plant['snapshot_age_s']}s version={plant['controller_version']} "
          f"fires={plant['active_fires']} not_empty={plant['not_empty']} trapped={plant['trapped']}")
    print(f"{'rack':>4} {'mode':<17} {'occupancy':<16} {'atmo':<10} {'fire':<12} {'egress':<11} "
          f"{'prox':>5} {'O2':>5} {'agent':>5} {'smoke':>5} {'temp':>6}  advice")
    for rid, r in state["racks"].items():
        w = r["atmosphere"]["worst"]
        def f(v: Any, d: int = 1) -> str:
            """Format a number, or '-' when absent."""
            return "-" if v is None else f"{v:.{d}f}"
        print(f"{rid:>4} {r['mode']:<17} {r['occupancy']['state']:<16} {r['atmosphere']['state']:<10} "
              f"{r['fire']['phase']:<12} {r['egress']['state']:<11} {f(r['occupancy']['presence'], 2):>5} "
              f"{f(w.get('oxygen')):>5} {f(w.get('gas_agent')):>5} {f(w.get('smoke')):>5} "
              f"{f(w.get('temperature')):>6}  {', '.join(r['advice'])}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: monitor, check or spec."""
    parser = argparse.ArgumentParser(description="Safety state machine for the HACK@TUM datacenter challenge")
    parser.add_argument("--url", help="controller base URL (default $CONTROLLER_URL or http://127.0.0.1:6000)")
    parser.add_argument("--token", help="controller bearer token (default $CONTROLLER_TOKEN etc.)")
    parser.add_argument("--config", help="JSON file overriding DEFAULT_CONFIG")
    sub = parser.add_subparsers(dest="cmd", required=True)
    mon = sub.add_parser("monitor", help="poll the controller and print the tracked state")
    mon.add_argument("--once", action="store_true")
    mon.add_argument("--json", action="store_true", help="print the JSON state instead of a table")
    chk = sub.add_parser("check", help="evaluate one command without sending it")
    chk.add_argument("actuator")
    chk.add_argument("value")
    spc = sub.add_parser("spec", help="print the state machine definition")
    spc.add_argument("--markdown", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=os.getenv("SAFETY_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config: dict[str, Any] = {}
    if args.config:
        with open(args.config, encoding="utf-8") as fh:
            config = json.load(fh)

    if args.cmd == "spec":
        spec = build_spec(config)
        print(spec_markdown(spec) if args.markdown else json.dumps(spec, indent=2))
        return 0

    if args.url:
        os.environ["CONTROLLER_URL"] = args.url
    if args.token:
        os.environ["CONTROLLER_TOKEN"] = args.token
    machine = SafetyStateMachine.from_env()
    machine.cfg = _deep_merge(machine.cfg, config)

    if args.cmd == "check":
        machine.refresh()
        print(json.dumps(machine.evaluate(args.actuator, args.value).to_dict(), indent=2))
        return 0

    try:
        while True:
            machine.refresh()
            if args.json:
                print(json.dumps(machine.to_dict(), indent=2))
            else:
                _print_table(machine)
            if args.once:
                return 0
            time.sleep(float(machine.cfg["poll_interval_s"]))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
