"""The Model: the only reader of the controller (wavebreaker.md §4.1)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..controller_client import ControllerClient, ControllerError
from ..types import ActuatorStatus
from .belief import Belief, BeliefBuilder, PlantMode, Snapshot, plant_mode_from_racks
from .store import Store

log = logging.getLogger("wavebreaker.model")


@dataclass
class PollResult:
    ok: bool
    new_tick: bool = False
    reset: bool = False
    error: str | None = None


class Model:
    def __init__(self, client: ControllerClient, cfg: dict,
                 status_provider: Callable[[], Mapping[str, ActuatorStatus]] | None = None):
        self.client = client
        self.cfg = cfg
        self.store = Store()
        self.builder = BeliefBuilder(cfg)
        self.status_provider = status_provider or (lambda: {})
        self.capabilities: dict[str, Any] | None = None
        self.capabilities_at = 0.0
        self.profile = "realistic"
        self.plant_mode = PlantMode.STARTING
        self.fresh_ticks = 0
        self.last_tick: int | None = None
        self.last_ok_mono: float | None = None
        self.last_error: str | None = None
        self.transitions: list[dict] = []
        self._last_critical_refresh = 0.0
        self._reset_flag = False
        self._lock = threading.RLock()
        self.belief: Belief = self.builder.publish(PlantMode.STARTING, None, None)

    # ------------------------------------------------------------------
    def load_capabilities(self, force: bool = False) -> dict[str, Any] | None:
        now = time.monotonic()
        if not force and self.capabilities is not None and \
                now - self.capabilities_at < float(self.cfg["capabilities_refresh_s"]):
            return self.capabilities
        try:
            caps = self.client.get("capabilities")
        except ControllerError as exc:
            self.last_error = str(exc)
            return self.capabilities
        self.capabilities, self.capabilities_at = caps, now
        profile = str(caps.get("realism_profile") or "realistic")
        if profile in ("conservative", "realistic", "harsh"):
            self.profile = profile
        return caps

    def reset(self) -> None:
        """Forget everything (new episode or plant reset)."""
        with self._lock:
            self.builder = BeliefBuilder(self.cfg)
            self.store.clear()
            self.fresh_ticks = 0
            self.last_tick = None
            self.plant_mode = PlantMode.STARTING
            self.belief = self.builder.publish(PlantMode.STARTING, None, None)

    def poll(self) -> PollResult:
        try:
            readings, actuators, events = self.client.observe(int(self.cfg["events_limit"]))
        except (ControllerError, ValueError) as exc:
            with self._lock:
                self.last_error = str(exc)
                self._check_staleness()
            return PollResult(ok=False, error=str(exc))
        snap = Snapshot.from_responses(readings, actuators, events)
        return self.apply(snap)

    def apply(self, snap: Snapshot) -> PollResult:
        """Fold an already-fetched snapshot into the belief (also used by tests)."""
        with self._lock:
            reset = (snap.tick is not None and self.last_tick is not None and snap.tick < self.last_tick)
            if reset:
                log.warning("plant tick went back %s -> %s: reset", self.last_tick, snap.tick)
                self.reset()
                self._reset_flag = True
            new_tick = snap.tick is None or self.last_tick is None or snap.tick > self.last_tick
            if new_tick:
                self.fresh_ticks += 1
            self.last_tick = snap.tick
            self.store.add(snap)
            self.transitions.extend(self.builder.apply(snap, self.status_provider()))
            del self.transitions[:-1000]   # bounded even if nobody drains
            self.last_ok_mono = time.monotonic()
            self.last_error = None
            racks_mode = plant_mode_from_racks(t.state for t in self.builder.trackers.values())
            if self.fresh_ticks < int(self.cfg["warmup_ticks"]):
                mode = PlantMode.STARTING
            else:
                mode = racks_mode
            self._set_mode(mode)
            self.belief = self.builder.publish(self.plant_mode, snap, snap.tick, self.status_provider())
            return PollResult(ok=True, new_tick=new_tick, reset=reset)

    def _check_staleness(self) -> None:
        age = float("inf") if self.last_ok_mono is None else time.monotonic() - self.last_ok_mono
        if age > float(self.cfg["max_snapshot_age_s"]) and self.plant_mode != PlantMode.STARTING:
            self._set_mode(PlantMode.DEGRADED)
            b = self.belief
            self.belief = Belief(PlantMode.DEGRADED, b.racks, b.snapshot, b.tick, b.cfg, b.status,
                                 b.last_water_on)

    def check_staleness(self) -> None:
        with self._lock:
            self._check_staleness()

    def _set_mode(self, mode: PlantMode) -> None:
        if mode != self.plant_mode:
            self.transitions.append({"at": time.time(), "rack_id": None, "from": self.plant_mode.value,
                                     "to": mode.value, "error": self.last_error})
            log.info("plant %s -> %s", self.plant_mode.value, mode.value)
            self.plant_mode = mode

    def refresh_for_critical(self, max_age: float) -> bool:
        """Refresh if the belief is older than max_age (rate-capped). Returns True if refreshed."""
        if self.belief.age() <= max_age:
            return False
        now = time.monotonic()
        if now - self._last_critical_refresh < float(self.cfg["critical_refresh_min_interval_s"]):
            return False
        self._last_critical_refresh = now
        return self.poll().ok

    def drain_transitions(self) -> list[dict]:
        """Return and forget the mode transitions recorded since the last call."""
        with self._lock:
            out, self.transitions = self.transitions, []
        return out

    def take_reset(self) -> bool:
        """True once after the model detected a plant reset (from any poll path)."""
        flag, self._reset_flag = self._reset_flag, False
        return flag

    def age(self) -> float:
        return float("inf") if self.last_ok_mono is None else time.monotonic() - self.last_ok_mono
