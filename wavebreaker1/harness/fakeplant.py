"""An in-memory stand-in for the controller, shaped like Wavebreaker's PlantClient.

Readings, quality, actuator details and events have the controller's JSON format.
Commands take effect immediately (effective = commanded) unless the actuator is
in ``stuck`` (then it reports faulted and stays at 0). A tripped breaker drops the
rack's power to ``drained_kw``. A running gas pump raises the agent concentration by 6 points per
tick and lowers oxygen; both recover once it stops. Water raises humidity by up to 35 points and the
wetness decays slowly after the sprinkler stops, as in the simulator.

``history`` records every command together with the plant's effective actuator
state *before* it was applied, so tests can check what was on at that moment.
"""

from __future__ import annotations

from typing import Any

from wavebreaker.config import ACTUATOR_KINDS, POSITIONS
from wavebreaker.observer import PlantError

BASE = {"temperature": 25.0, "smoke": 0.0, "co2": 450.0, "gas_agent": 0.0, "oxygen": 20.9, "humidity": 45.0,
        "power": 4.0, "proximity": 0.0, "airflow": 2.0, "pressure": 0.0}
ACTIVE_PHASES = ("ignition", "smouldering", "flaming", "flashover")


class FakePlant:
    def __init__(self, racks: int = 10, drained_kw: float = 0.3):
        self.tick = 1
        self.racks = list(range(1, racks + 1))
        self.values = {r: dict(BASE) for r in self.racks}
        self.status: dict[str, str] = {}            # sensor name -> "stale" / "missing"
        self.act = {f"rack{r}-{k}": {"actuator_type": k, "rack_id": r, "commanded": 0.0, "effective": 0.0,
                                     "faulted": False, "health": 1.0} for r in self.racks for k in ACTUATOR_KINDS}
        self.events: list[dict[str, Any]] = []
        self.fire: dict[int, str] = {}
        self.wet = {r: 0.0 for r in self.racks}
        self.stuck: set[str] = set()
        self.commands: list[tuple[str, int]] = []
        self.history: list[tuple[str, int, int, dict[str, float]]] = []
        self.down = False          # nothing reachable
        self.reads_down = False    # observation endpoints fail, commands still work
        self.drained_kw = drained_kw

    # --- test controls --------------------------------------------------
    def set(self, rack: int, **values: float) -> None:
        self.values[rack].update(values)

    def advance(self, n: int = 1) -> None:
        for _ in range(n):
            self.tick += 1
            for r in self.racks:
                on = self.act[f"rack{r}-sprinkler"]["effective"] >= 0.5
                self.wet[r] = 1.0 if on else self.wet[r] * 0.997
                v = self.values[r]
                if self.act[f"rack{r}-gas_pump"]["effective"] >= 0.5:      # agent floods the rack, O2 falls
                    v["gas_agent"] = min(40.0, v["gas_agent"] + 6.0)
                    v["oxygen"] = max(10.0, v["oxygen"] - 0.8)
                elif v["gas_agent"] > 0:
                    v["gas_agent"] = round(v["gas_agent"] * 0.6, 2) if v["gas_agent"] > 0.1 else 0.0
                    v["oxygen"] = min(20.9, v["oxygen"] + 0.5)

    def _event(self, name: str, rack: int) -> None:
        self.events.append({"event": name, "rack_id": rack, "timestamp": f"t{self.tick}-{rack}-{len(self.events)}",
                            "detail": {}})

    def enter(self, rack: int) -> None:
        self.values[rack]["proximity"] = 0.9
        self._event("occupants_entered", rack)

    def leave(self, rack: int) -> None:
        self.values[rack]["proximity"] = 0.0

    def ignite(self, rack: int, phase: str = "flaming") -> None:
        self.fire[rack] = phase
        self._event(f"fire_{phase}" if phase in ACTIVE_PHASES else "suppressed_by_agent", rack)

    def extinguish(self, rack: int) -> None:
        self.fire.pop(rack, None)
        self._event("fire_burnt_out", rack)

    def force(self, name: str, value: int) -> None:
        """Set an actuator behind the layer's back (as if it was like that before we connected)."""
        self.act[name]["commanded"] = self.act[name]["effective"] = float(value)

    def ever(self, name: str, value: int, since: int = 0) -> bool:
        return any(n == name and v == value for n, v in self.commands[since:])

    # --- PlantClient interface -----------------------------------------
    def _readings(self) -> dict[str, Any]:
        readings, quality = {}, {}
        for r in self.racks:
            for kind, value in self.values[r].items():
                if kind == "power" and self.act[f"rack{r}-power_breaker"]["effective"] >= 0.5:
                    value = self.drained_kw
                if kind == "humidity":
                    value = value + 35.0 * self.wet[r]
                for pos in POSITIONS:
                    name = f"rack{r}-{pos}-{kind}"
                    status = self.status.get(name, "good")
                    readings[name] = None if status == "missing" else value
                    quality[name] = {"status": status, "sample_tick": self.tick, "age_seconds": 0}
        return {"readings": readings, "quality": quality, "count": len(readings), "version": self.tick}

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        if self.down or (self.reads_down and path in ("/sensors/readings", "/actuators", "/simulation/events")):
            raise PlantError("down")
        if path == "/sensors/readings":
            return 200, self._readings()
        if path == "/actuators":
            return 200, {"actuators": {n: d["commanded"] for n, d in self.act.items()}, "count": len(self.act),
                         "details": {n: dict(d) for n, d in self.act.items()}}
        if path == "/simulation/events":
            limit = int((params or {}).get("limit", 50))
            states = {f"rack{r}": {"phase": self.fire.get(r, "none"), "electrical": False, "rack_id": r}
                      for r in self.racks}
            return 200, {"events": self.events[-limit:], "fire_states": states, "active_fires": len(self.fire),
                         "events_enabled": True}
        if path == "/capabilities":
            return 200, {"sensor_types": {k: {} for k in BASE}, "positions": list(POSITIONS)}
        if path == "/health":
            return 200, {"status": "ok"}
        return 404, {"error": "not found"}

    def get_ok(self, path: str, params: dict[str, Any] | None = None) -> Any:
        status, body = self.get(path, params)
        if status != 200:
            raise PlantError(f"HTTP {status}")
        return body

    def command(self, name: str, value: int) -> tuple[int, Any]:
        if self.down:
            raise PlantError("down")
        if name not in self.act:
            return 404, {"error": f"unknown actuator {name}"}
        self.history.append((name, value, self.tick, {n: d["effective"] for n, d in self.act.items()}))
        self.commands.append((name, value))
        d = self.act[name]
        d["commanded"] = float(value)
        if name in self.stuck:
            d["faulted"] = True
        else:
            d["effective"] = float(value)
        return 200, {"status": "applied", "name": name, "value": float(value), "effective_value": d["effective"]}
