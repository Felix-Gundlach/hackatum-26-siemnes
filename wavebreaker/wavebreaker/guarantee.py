"""Actuator Guarantee: send commands and check that they actually took effect.

* ``send`` POSTs a command and records a deadline (actuator delay + ramp + 1 tick).
* ``verify`` runs on every snapshot: commanded = target and effective close to
  the target and not faulted means verified. A missed deadline is retried every
  ``retry_every_ticks``; after ``escalate_after_misses`` misses the actuator is
  marked *unverified* (it then never counts as a protection) and a
  ``guarantee_failed`` event is emitted, which the fail-safe reacts to (F5).
* Physical evidence for the breaker (power drains below 0.5 kW) is reported,
  not escalated: the rules already treat a rack with measured power as energised.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable

from .config import Config
from .observer import PlantClient, PlantError, Snapshot

DELAY_TICKS = {"gas_pump": 2, "sprinkler": 2, "door_lock": 1, "hvac": 1, "exhaust_fan": 1, "alarm": 0,
               "evac_light": 0, "power_breaker": 0}
EVIDENCE_GRACE_TICKS = 8


@dataclass
class Pending:
    name: str
    target: int
    source: str
    sent_tick: int
    deadline: int
    last_sent: int
    misses: int = 0
    evidence: str = "n/a"


class Guarantee:
    def __init__(self, client: PlantClient, cfg: Config, record: Callable[..., Any]):
        self.client, self.cfg, self.record = client, cfg, record
        self.reset()

    def reset(self) -> None:
        self.pending: dict[str, Pending] = {}
        self.unverified: set[str] = set()
        self.failures: list[dict[str, Any]] = []   # recent guarantee_failed events (dashboard)

    def overlay(self) -> dict[str, int]:
        """Values sent but not yet visible in a snapshot count as commanded."""
        return {n: p.target for n, p in self.pending.items()}

    def send(self, name: str, value: int, source: str, tick: int | None, reason: str = "") -> tuple[int, Any]:
        tick = tick or 0
        try:
            status, body = self.client.command(name, value)
        except PlantError as exc:
            self.record(kind="send", source=source, actuator=name, value=value, status=None, error=str(exc))
            return 502, {"status": "error", "reason": f"controller unreachable: {exc}"}
        self.record(kind="send", source=source, actuator=name, value=value, status=status, reason=reason,
                    controller_status=(body or {}).get("status") if isinstance(body, dict) else None)
        if status == 200 and isinstance(body, dict) and body.get("status", "applied") == "applied":
            kind = name.split("-", 1)[1]
            self.pending[name] = Pending(name, value, source, tick, tick + DELAY_TICKS.get(kind, 1) + 2, tick)
        return status, body

    def verify(self, snap: Snapshot) -> list[dict[str, Any]]:
        tick = snap.plant_tick or 0
        details = snap.actuators
        events: list[dict[str, Any]] = []
        for name, p in list(self.pending.items()):
            d = details.get(name)
            if d is None:
                continue
            commanded = int(round(float(d.get("commanded") or 0.0)))
            eff = float(d.get("effective") or 0.0)
            faulted = bool(d.get("faulted", False))
            ok = commanded == p.target and not faulted and ((eff >= 0.5) if p.target == 1 else (eff < 0.5))
            if p.name.endswith("-power_breaker") and p.target == 1:
                power = self._power(snap, p.name)
                if power is not None and power <= self.cfg.energised_kw:
                    p.evidence = "power drained"
                elif tick > p.sent_tick + EVIDENCE_GRACE_TICKS:
                    p.evidence = f"power still {power} kW"
            if ok:
                if name in self.unverified:
                    self.unverified.discard(name)
                    events.append({"kind": "verify", "actuator": name, "result": "verified again"})
                del self.pending[name]
                continue
            if tick <= p.deadline:
                continue
            p.misses += 1
            p.deadline = tick + self.cfg.retry_every_ticks
            if p.misses >= self.cfg.escalate_after_misses and name not in self.unverified:
                self.unverified.add(name)
                ev = {"kind": "verify", "actuator": name, "result": "guarantee_failed", "target": p.target,
                      "commanded": commanded, "effective": eff, "faulted": faulted, "tick": tick}
                events.append(ev)
                self.failures = (self.failures + [ev])[-20:]
            if tick - p.last_sent >= self.cfg.retry_every_ticks:
                self.send(name, p.target, f"{p.source} (retry)", tick, "deadline missed")
                # send() starts a fresh record; keep the history of the original command.
                fresh = self.pending.get(name)
                if fresh is not None:
                    fresh.source, fresh.sent_tick, fresh.misses = p.source, p.sent_tick, p.misses
                    fresh.deadline, fresh.last_sent, fresh.evidence = p.deadline, tick, p.evidence
        # Actuators marked unverified earlier recover once they behave again.
        for name in list(self.unverified):
            if name in self.pending:
                continue
            d = details.get(name) or {}
            if not d.get("faulted") and abs(float(d.get("effective") or 0) - float(d.get("commanded") or 0)) < 0.5:
                self.unverified.discard(name)
                events.append({"kind": "verify", "actuator": name, "result": "verified again"})
        for ev in events:
            self.record(**ev)
        return events

    @staticmethod
    def _power(snap: Snapshot, breaker_name: str) -> float | None:
        rack = breaker_name.split("-", 1)[0]
        vals = [v for n, v in snap.readings.items() if n.startswith(f"{rack}-") and n.endswith("-power")
                and v is not None]
        return max(vals) if vals else None

    def status(self) -> dict[str, Any]:
        return {"pending": [asdict(p) for p in self.pending.values()], "unverified": sorted(self.unverified),
                "failures": self.failures}
