"""SafetyLayer: world model + policy + supervisor + audit, behind one lock.

The same object runs inside the HTTP proxy (real time, a background thread
calls ``step()``) and inside the test harness (manual ticks, the harness calls
``step()`` once per tick).
"""

from __future__ import annotations

import threading
import time
from typing import Any

from . import policy, supervisor
from .audit import AuditLog
from .config import Thresholds, load_thresholds
from .model import WorldModel
from .plant import PlantClient, PlantError

# Latched safety devices whose "normal" state is off: switch them back off
# when the latch is released. Power and doors are left to the agent.
RESTORE_ON_RELEASE = {"alarm", "evac_light", "exhaust_fan", "sprinkler"}


class SafetyLayer:
    def __init__(self, plant: PlantClient, thresholds: Thresholds | None = None,
                 audit: AuditLog | None = None, supervisor_enabled: bool = True):
        self.plant = plant
        self.t = thresholds or load_thresholds()
        self.audit = audit or AuditLog()
        self.supervisor_enabled = supervisor_enabled
        self.model = WorldModel(self.t)
        self.latches: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()
        self.last_error: str | None = None
        self.last_readings: dict[str, Any] | None = None
        self._last_sent: dict[str, tuple[int, int | None]] = {}

    def reset(self) -> None:
        with self.lock:
            self.model.reset()
            self.latches = {}
            self._last_sent = {}
            self.audit.reset()

    # ------------------------------------------------------------------
    def observe(self) -> bool:
        """Fetch readings, actuators and events; returns False if the plant is unreachable."""
        try:
            readings = self.plant.readings()
            actuators = self.plant.actuators()
            events = self.plant.events(limit=50)
        except PlantError as exc:
            self.last_error = str(exc)
            return False
        with self.lock:
            self.last_readings = readings
            previous_tick = self.model.tick
            self.model.update(readings, actuators, events)
            if previous_tick is not None and self.model.tick is not None and self.model.tick < previous_tick:
                self.latches, self._last_sent = {}, {}  # plant was reset
            self.last_error = None
        return True

    def supervise(self) -> list[dict[str, Any]]:
        """Apply the supervisor's latches to the plant. Returns the actions taken."""
        if not self.supervisor_enabled:
            return []
        actions = []
        with self.lock:
            if self.model.age_seconds() > self.t.stale_after_seconds:
                return []
            self.latches, released = supervisor.update_latches(self.model, self.latches)
            for name in released:
                kind = name.split("-", 1)[1]
                if kind in RESTORE_ON_RELEASE:
                    decision = policy.check(name, 0, self.model, self.latches)
                    if decision.allowed:
                        actions.append(self._send(name, 0, "supervisor", f"release: {decision.reason}", "RELEASE"))
            for name, latch in self.latches.items():
                rack_id, kind = policy.parse(name)
                belief = self.model.racks[rack_id]
                value = latch["value"]
                at_target = belief.commanded(kind) == bool(value)
                stuck = belief.effective(kind) != bool(value) and belief.faulted(kind)
                last = self._last_sent.get(name)
                resend_due = last is not None and last[0] == value and (self.model.tick or 0) - (last[1] or 0) >= 3
                if not at_target or (stuck and resend_due):
                    actions.append(self._send(name, value, "supervisor", latch["reason"], "SUP"))
        return [a for a in actions if a]

    def step(self) -> bool:
        ok = self.observe()
        if ok:
            self.supervise()
        return ok

    # ------------------------------------------------------------------
    def agent_command(self, name: str, value: Any) -> tuple[dict[str, Any], int]:
        """Check an agent command and forward it if allowed. Returns (body, HTTP status)."""
        with self.lock:
            decision = policy.check(name, value, self.model, self.latches)
            if not decision.allowed:
                self.audit.record(source="agent", tick=self.model.tick, actuator=name, value=value,
                                  verdict="blocked", rule=decision.rule, reason=decision.reason,
                                  context=decision.context)
                return {"status": "blocked", "name": name, "requested": value,
                        "reason": decision.reason, "rule": decision.rule,
                        "blocked_by": "safety_layer"}, 200
            try:
                status, body = self.plant.command(name, int(value))
            except PlantError as exc:
                self.audit.record(source="agent", tick=self.model.tick, actuator=name, value=value,
                                  verdict="error", rule="NET-01", reason=str(exc))
                return {"status": "blocked", "name": name, "requested": value,
                        "reason": "controller unreachable; failing closed", "rule": "NET-01",
                        "blocked_by": "safety_layer"}, 200
            self._note_commanded(name, int(value))
            self.audit.record(source="agent", tick=self.model.tick, actuator=name, value=value,
                              verdict="allowed", rule=decision.rule, reason=decision.reason,
                              context=decision.context, upstream_status=status)
            return body, status

    def _send(self, name: str, value: int, source: str, reason: str, rule: str) -> dict[str, Any] | None:
        try:
            status, body = self.plant.command(name, value)
        except PlantError as exc:
            self.audit.record(source=source, tick=self.model.tick, actuator=name, value=value,
                              verdict="error", rule=rule, reason=f"{reason}; {exc}")
            return None
        self._note_commanded(name, value)
        self._last_sent[name] = (value, self.model.tick)
        return self.audit.record(source=source, tick=self.model.tick, actuator=name, value=value,
                                 verdict="applied" if status == 200 else f"http_{status}",
                                 rule=rule, reason=reason)

    def _note_commanded(self, name: str, value: int) -> None:
        parsed = policy.parse(name)
        if parsed:
            rack_id, kind = parsed
            self.model.racks[rack_id].actuators.setdefault(kind, {})["commanded"] = float(value)

    # ------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "time": time.time(),
                "tick": self.model.tick,
                "observation_age_seconds": round(self.model.age_seconds(), 2),
                "last_error": self.last_error,
                "supervisor_enabled": self.supervisor_enabled,
                "racks": [b.snapshot(self.t) for b in self.model.racks.values()],
                "latches": self.latches,
                "counts": dict(self.audit.counts),
                "decisions": self.audit.recent(100),
            }
