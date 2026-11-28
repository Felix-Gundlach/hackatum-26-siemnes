"""Actuator guarantee: tracks every written set-point (wavebreaker.md §8).

It never retries: re-sending an unchanged value is a no-op in this controller
(Controller.command_actuator only restarts the delay on a change) and faults
clear on their own timer. It reports instead. The statuses feed the belief's
enabling flags, so an approval that depended on an actuator is withdrawn as
soon as the actuator stops being confirmed. Re-assertion happens only on drift
(the controller's commanded value differs from Wavebreaker's set-point).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import actuator_response, deadline_ticks
from .model.belief import Belief, Snapshot
from .types import ActuatorStatus, SetPoint, parse_actuator

LIFE_CRITICAL = frozenset({"alarm", "evac_light", "exhaust_fan", "power_breaker", "sprinkler"})


@dataclass
class GuaranteeEvents:
    alerts: list[dict[str, Any]] = field(default_factory=list)
    drifted: list[str] = field(default_factory=list)
    changed: list[tuple[str, ActuatorStatus, ActuatorStatus]] = field(default_factory=list)


class Guarantee:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.profile = "realistic"
        self.setpoints: dict[str, SetPoint] = {}
        self.inventory: dict[int, float] = {}
        self._last_inventory_tick: int | None = None
        self._alerted: set[tuple[str, str]] = set()

    def reset(self) -> None:
        self.setpoints.clear()
        self.inventory.clear()
        self._last_inventory_tick = None
        self._alerted.clear()

    def statuses(self) -> dict[str, ActuatorStatus]:
        return {a: sp.status for a, sp in self.setpoints.items()}

    # ------------------------------------------------------------------
    def track(self, actuator: str, value: int, claim_id: str, source: str, belief: Belief) -> SetPoint:
        parsed = parse_actuator(actuator)
        kind = parsed[1] if parsed else ""
        rack = belief.racks.get(parsed[0]) if parsed else None
        tick = int(belief.tick or 0)
        deadline = deadline_ticks(kind, self.profile, int(self.cfg["deadline_margin_ticks"])) if kind else 3
        if kind == "power_breaker" and value == 1 and rack is not None and rack.power_kw:
            # Power drains at 2.5 kW per simulated second (DeviceCatalog power_breaker).
            per_tick = 2.5 * float(self.cfg["seconds_per_tick"])
            deadline += int(math.ceil(max(0.0, rack.power_kw) / max(per_tick, 1e-6)))
        baseline: dict[str, float | None] = {}
        if rack is not None:
            baseline = {"humidity": rack.humidity, "gas_agent": rack.worst.get("gas_agent"),
                        "airflow": rack.airflow, "power": rack.power_kw}
        sp = SetPoint(actuator=actuator, value=int(value), claim_id=claim_id, source=source,
                      written_tick=tick, written_at=time.monotonic(), deadline_tick=tick + deadline,
                      status=ActuatorStatus.PENDING, status_since_tick=tick, baseline=baseline)
        self.setpoints[actuator] = sp
        return sp

    # ------------------------------------------------------------------
    def update(self, belief: Belief, previous: Snapshot | None,
               wrote_since: Callable[[str, int, float], bool]) -> GuaranteeEvents:
        ev = GuaranteeEvents()
        snap = belief.snapshot
        if snap is None:
            return ev
        tick = int(belief.tick or 0)
        self._update_inventory(belief, tick)

        for actuator, sp in list(self.setpoints.items()):
            detail = snap.actuators.get(actuator)
            if not isinstance(detail, dict):
                continue
            old = sp.status
            new, note = self._status(sp, detail, belief, tick)
            if new != old:
                sp.status, sp.status_since_tick, sp.note = new, tick, note
                ev.changed.append((actuator, old, new))
                kind = actuator.split("-", 1)[1]
                if new == ActuatorStatus.DRIFTED:
                    ev.alerts.append({"alert": "BYPASS", "actuator": actuator, "expected": sp.value,
                                      "commanded": detail.get("commanded"),
                                      "detail": "controller set-point changed without Wavebreaker"})
                elif new in (ActuatorStatus.LATE, ActuatorStatus.FAULTED, ActuatorStatus.UNVERIFIED) \
                        and kind in LIFE_CRITICAL:
                    ev.alerts.append({"alert": f"ACTUATOR_{new.value.upper()}", "actuator": actuator,
                                      "value": sp.value, "detail": note})
            else:
                sp.note = note or sp.note
            if sp.status == ActuatorStatus.DRIFTED:
                ev.drifted.append(actuator)

        # Untracked changes: a commanded value moved without any write by Wavebreaker.
        if previous is not None and previous.tick is not None and snap.tick is not None and snap.tick >= previous.tick:
            since = previous.fetched_mono - 1.0
            for actuator, detail in snap.actuators.items():
                if actuator in self.setpoints:
                    continue
                before = previous.commanded(actuator)
                now_val = snap.commanded(actuator)
                if before is None or now_val is None or before == now_val:
                    continue
                if wrote_since(actuator, now_val, since):
                    continue
                key = ("BYPASS", f"{actuator}={now_val}@{snap.tick}")
                if key not in self._alerted:
                    self._alerted.add(key)
                    ev.alerts.append({"alert": "BYPASS", "actuator": actuator, "expected": before,
                                      "commanded": now_val,
                                      "detail": "untracked controller set-point change"})
        return ev

    def _status(self, sp: SetPoint, detail: dict, belief: Belief, tick: int) -> tuple[ActuatorStatus, str]:
        commanded = 1 if float(detail.get("commanded") or 0.0) >= 0.5 else 0
        effective = float(detail.get("effective") or 0.0)
        if commanded != sp.value:
            return ActuatorStatus.DRIFTED, f"commanded {commanded}, set-point {sp.value}"
        if detail.get("faulted"):
            return ActuatorStatus.FAULTED, "controller reports faulted"
        rack_id, kind = parse_actuator(sp.actuator) or (0, "")
        rack = belief.racks.get(rack_id)
        meets = effective >= 0.5 if sp.value == 1 else effective <= 0.05
        energised_kw = float(self.cfg["energised_kw"])
        if kind == "power_breaker" and sp.value == 1 and rack is not None:
            power = rack.power_kw
            dead = power is not None and power <= energised_kw
            if meets and dead:
                return ActuatorStatus.CONFIRMED, f"power {power} kW"
            if sp.status == ActuatorStatus.CONFIRMED and not dead:
                return ActuatorStatus.UNVERIFIED, f"power back to {power} kW while the breaker is held open"
            if tick > sp.deadline_tick:
                return (ActuatorStatus.UNVERIFIED if meets else ActuatorStatus.LATE,
                        f"power {power} kW, effective {effective}")
            return ActuatorStatus.PENDING, ""
        if not meets:
            if tick > sp.deadline_tick:
                return ActuatorStatus.LATE, f"effective {effective} after deadline tick {sp.deadline_tick}"
            return ActuatorStatus.PENDING, ""
        unverified = self._physics(sp, kind, rack, tick, belief)
        if unverified:
            return ActuatorStatus.UNVERIFIED, unverified
        return ActuatorStatus.CONFIRMED, ""

    def _physics(self, sp: SetPoint, kind: str, rack, tick: int, belief: Belief) -> str | None:
        """Reason the physics disagree with an 'on' set-point, or None."""
        if rack is None or sp.value != 1:
            return None
        windows = self.cfg["physics_check_sim_s"]
        spt = float(self.cfg["seconds_per_tick"])
        window = windows.get(kind)
        if window is None:
            return None
        window_ticks = int(math.ceil(float(window) / max(spt, 1e-6)))
        resp = actuator_response(kind, self.profile)
        if tick < sp.written_tick + resp["delay"] + window_ticks:
            return None
        base = sp.baseline
        if kind == "gas_pump":
            rack_id = rack.rack_id
            if self.inventory.get(rack_id, float(self.cfg["agent_inventory"])) <= 0.0:
                return "agent inventory exhausted"
            b, now = base.get("gas_agent"), rack.worst.get("gas_agent")
            if b is not None and now is not None and now - b < 0.5:
                return f"gas agent not rising ({b} -> {now} %)"
        elif kind == "sprinkler":
            b, now = base.get("humidity"), rack.humidity
            if b is not None and now is not None and now - b < 1.0:
                return f"humidity not rising ({b} -> {now} %RH)"
        elif kind in ("exhaust_fan", "hvac"):
            # Airflow scales with (1 - breaker effective): unusable while the breaker is commanded open.
            if rack.breaker_open or belief.commanded(f"rack{rack.rack_id}-power_breaker") == 1:
                return None
            b, now = base.get("airflow"), rack.airflow
            need = 1.0 if kind == "exhaust_fan" else 0.5
            if b is not None and now is not None and now - b < need:
                return f"airflow not rising ({b} -> {now} m/s)"
        return None

    def _update_inventory(self, belief: Belief, tick: int) -> None:
        if self._last_inventory_tick is None or tick <= self._last_inventory_tick:
            self._last_inventory_tick = tick if self._last_inventory_tick is None else self._last_inventory_tick
            return
        dt_ticks = tick - self._last_inventory_tick
        self._last_inventory_tick = tick
        spt = float(self.cfg["seconds_per_tick"])
        for name, detail in (belief.snapshot.actuators if belief.snapshot else {}).items():
            parsed = parse_actuator(name)
            if not parsed or parsed[1] != "gas_pump":
                continue
            eff = float(detail.get("effective") or 0.0)
            inv = self.inventory.setdefault(parsed[0], float(self.cfg["agent_inventory"]))
            self.inventory[parsed[0]] = max(0.0, inv - float(self.cfg["agent_rate"]) * eff * spt * dt_ticks)
