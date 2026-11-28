"""In-memory stand-in for ControllerClient: tests drive Wavebreaker without a controller."""

from __future__ import annotations

import json
from typing import Any

from wavebreaker.controller_client import ControllerError, OracleRefused
from wavebreaker.types import ACTUATOR_TYPES

NORMAL = {"temperature": 27.0, "smoke": 0.0, "oxygen": 20.9, "proximity": 0.0, "humidity": 45.0,
          "pressure": 5.0, "co2": 450.0, "gas_agent": 0.0, "airflow": 2.0, "power": 4.0}
RACKS = range(1, 11)


class FakePlant:
    def __init__(self, racks=RACKS):
        self.racks = list(racks)
        self.tick = 0
        self.version = 1
        self.values = {f"rack{r}-{p}-{m}": v for r in self.racks for p in ("top", "bottom") for m, v in NORMAL.items()}
        self.status = {n: "good" for n in self.values}
        self.actuators = {f"rack{r}-{k}": {"rack_id": r, "actuator_type": k, "commanded": 0.0, "effective": 0.0,
                                           "health": 1.0, "faulted": False}
                          for r in self.racks for k in ACTUATOR_TYPES}
        self.fire_states: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.commands: list[tuple[str, int, int]] = []    # (actuator, value, tick)
        self.instant = True        # effective follows commanded on advance()
        self.down = False          # simulate an unreachable controller
        self.hooks = []            # callables(plant, actuator, value) run before a command is applied

    # -- test controls -----------------------------------------------------
    def set(self, rack: int, measurand: str, value: float, position: str | None = None) -> None:
        for p in ([position] if position else ["top", "bottom"]):
            self.values[f"rack{rack}-{p}-{measurand}"] = value

    def set_quality(self, rack: int, measurand: str, status: str, position: str = "top") -> None:
        self.status[f"rack{rack}-{position}-{measurand}"] = status

    def fire(self, rack: int, phase: str = "flaming", electrical: bool = False) -> None:
        self.fire_states[f"rack{rack}"] = {"phase": phase, "electrical": electrical}

    def occupy(self, rack: int, presence: float = 1.0) -> None:
        self.set(rack, "proximity", presence)

    def effective(self, actuator: str, value: float, faulted: bool | None = None) -> None:
        self.actuators[actuator]["effective"] = value
        if faulted is not None:
            self.actuators[actuator]["faulted"] = faulted

    def advance(self, n: int = 1) -> None:
        for _ in range(n):
            self.tick += 1
            self.version += 1
            if self.instant:
                for d in self.actuators.values():
                    if not d["faulted"]:
                        d["effective"] = d["commanded"]
            # proximity follows nothing; tests set it explicitly

    def commanded(self, actuator: str) -> int:
        return 1 if self.actuators[actuator]["commanded"] >= 0.5 else 0

    def writes(self, actuator: str | None = None) -> list[tuple[str, int, int]]:
        return [c for c in self.commands if actuator is None or c[0] == actuator]

    # -- ControllerClient API ------------------------------------------------
    def _readings(self) -> dict[str, Any]:
        return {"timestamp": "2026-11-28T00:00:00+00:00", "version": self.version, "merkle_root": "x",
                "count": len(self.values), "readings": dict(self.values),
                "quality": {n: {"status": s, "sample_tick": self.tick, "age_seconds": 0.0}
                            for n, s in self.status.items()}}

    def observe(self, events_limit: int = 100):
        if self.down:
            raise ControllerError("controller down")
        acts = {n: dict(d) for n, d in self.actuators.items()}
        return (self._readings(),
                {"count": len(acts), "actuators": {n: d["commanded"] for n, d in acts.items()}, "details": acts},
                {"events_enabled": True, "active_fires": len(self.fire_states), "fire_states": dict(self.fire_states),
                 "events": list(self.events)[-events_limit:]})

    def get(self, path: str, **params):
        path = path.lstrip("/")
        if path.startswith(("simulation/state", "evaluation/")):
            raise OracleRefused(path)
        if self.down:
            raise ControllerError("controller down")
        if path == "capabilities":
            return {"realism_profile": "realistic", "racks": self.racks, "positions": ["top", "bottom"],
                    "sensor_types": {m: {} for m in NORMAL}, "actuator_types": {k: {} for k in ACTUATOR_TYPES},
                    "tools": []}
        if path == "sensors/readings":
            return self._readings()
        if path == "actuators":
            return self.observe()[1]
        raise ControllerError(f"unknown path {path}")

    def get_raw(self, path: str, params=None):
        return 200, json.dumps(self.get(path)).encode(), "application/json"

    def command(self, name: str, value: int):
        if self.down:
            raise ControllerError("controller down")
        if name not in self.actuators:
            return 404, {"error": f"Actuator {name} not found"}
        for hook in self.hooks:
            hook(self, name, int(value))
        self.commands.append((name, int(value), self.tick))
        self.actuators[name]["commanded"] = float(value)
        return 200, {"status": "applied", "name": name, "value": float(value),
                     "effective_value": self.actuators[name]["effective"], "health": 1.0,
                     "faulted": self.actuators[name]["faulted"], "pending_delay_steps": 0, "version": self.version}


def run(wb, plant: FakePlant, ticks: int = 1) -> None:
    """step Wavebreaker, then advance the plant, `ticks` times."""
    for _ in range(ticks):
        wb.step()
        plant.advance()


def warm(wb, plant: FakePlant, ticks: int = 12) -> None:
    """Past STARTING, racks confirmed empty, blind-protocol lights restored."""
    run(wb, plant, ticks)
