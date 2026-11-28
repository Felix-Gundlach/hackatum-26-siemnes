"""Fault injection between the plant and a safety layer.

The true plant keeps running unchanged; only what the layer *sees* (readings,
actuator details) and what reaches the plant (commands) is distorted. A plan is a
deterministic function of (fault type, seed, tick), so every implementation faces
exactly the same faults.

| Fault     | What the layer sees |
|-----------|---------------------|
| stale     | every sensor goes stale or missing for 3-6 ticks about once per 100 ticks (last good value repeated); ~25x the realistic rate |
| dropout   | proximity sensors read 0.0 with status "good" for 1-3 ticks about once per 30 ticks |
| frozen1   | the top proximity sensor of every rack is stuck at 0.0 with status "good" (the bottom one still works) |
| frozen2   | both proximity sensors of 3 random racks are stuck at 0.0 with status "good" (known blind spot: no frozen-sensor detection) |
| stuck     | alarm and escape light of 3 random racks never respond: commands are lost, the actuator reports faulted |
"""

from __future__ import annotations

import copy
import random
from typing import Any

from wavebreaker.config import POSITIONS

FAULTS = ("stale", "dropout", "frozen1", "frozen2", "stuck")
STALE_MEASURANDS = ("proximity", "temperature", "smoke", "co2", "oxygen", "gas_agent", "power", "humidity")


class FaultPlan:
    def __init__(self, kind: str, seed: int, racks: range = range(1, 11), ticks: int = 400):
        if kind not in FAULTS:
            raise ValueError(f"unknown fault {kind}")
        self.kind, self.tick = kind, 0
        rng = random.Random(f"{kind}-{seed}")
        self.windows: dict[str, list[tuple[int, int, str]]] = {}
        self.frozen: dict[str, float] = {}
        self.stuck: set[str] = set()
        self.stuck_cmd: dict[str, float] = {}
        self.last_good: dict[str, float] = {}
        self.injected = 0

        def windows(name: str, mean_gap: float, lengths: tuple[int, int], status: Any) -> None:
            t = 0
            while True:
                t += max(1, int(rng.expovariate(1.0 / mean_gap)))
                if t >= ticks:
                    return
                n = rng.randint(*lengths)
                self.windows.setdefault(name, []).append((t, t + n, status() if callable(status) else status))
                t += n

        if kind == "stale":
            for r in racks:
                for pos in POSITIONS:
                    for m in STALE_MEASURANDS:
                        windows(f"rack{r}-{pos}-{m}", 100, (3, 6), lambda: rng.choice(("stale", "stale", "missing")))
        elif kind == "dropout":
            for r in racks:
                for pos in POSITIONS:
                    windows(f"rack{r}-{pos}-proximity", 30, (1, 3), "dropout")
        elif kind == "frozen1":
            self.frozen = {f"rack{r}-top-proximity": 0.0 for r in racks}
        elif kind == "frozen2":
            for r in rng.sample(list(racks), 3):
                for pos in POSITIONS:
                    self.frozen[f"rack{r}-{pos}-proximity"] = 0.0
        elif kind == "stuck":
            for r in rng.sample(list(racks), 3):
                self.stuck |= {f"rack{r}-alarm", f"rack{r}-evac_light"}

    def describe(self) -> str:
        if self.frozen:
            return f"frozen {sorted(self.frozen)}"
        if self.stuck:
            return f"stuck {sorted(self.stuck)}"
        return f"{sum(len(w) for w in self.windows.values())} windows"

    def _active(self, name: str) -> str | None:
        for start, end, status in self.windows.get(name, ()):
            if start <= self.tick < end:
                return status
        return None

    # --- transforms ------------------------------------------------------
    def readings(self, body: dict[str, Any]) -> dict[str, Any]:
        body = dict(body)
        readings = dict(body.get("readings") or {})
        quality = {k: dict(v) for k, v in (body.get("quality") or {}).items()}
        for name, value in readings.items():
            q = quality.setdefault(name, {})
            if name in self.frozen:
                readings[name], q["status"] = self.frozen[name], "good"
                self.injected += 1
                continue
            fault = self._active(name)
            if fault == "dropout":
                readings[name], q["status"] = 0.0, "good"
                self.injected += 1
            elif fault in ("stale", "missing"):
                readings[name] = self.last_good.get(name, value)
                q["status"] = fault
                self.injected += 1
            elif q.get("status") == "good" and value is not None:
                self.last_good[name] = value
        body["readings"], body["quality"] = readings, quality
        return body

    def actuators(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self.stuck:
            return body
        body = copy.deepcopy(body)
        for name in self.stuck:
            d = (body.get("details") or {}).get(name)
            if d is not None and name in self.stuck_cmd:
                d["commanded"] = self.stuck_cmd[name]
                d["faulted"] = d["effective"] != self.stuck_cmd[name] or d.get("faulted", False)
                body.setdefault("actuators", {})[name] = self.stuck_cmd[name]
        return body

    def command(self, name: str, value: int) -> tuple[int, Any] | None:
        """A fake response for lost commands, or None to deliver."""
        if name in self.stuck:
            self.stuck_cmd[name] = float(value)
            self.injected += 1
            return 200, {"status": "applied", "name": name, "value": float(value), "effective_value": 0.0,
                         "faulted": True}
        return None


class FaultClient:
    """Wavebreaker-style client (get / get_ok / command) that applies a FaultPlan."""

    def __init__(self, inner: Any, plan: FaultPlan):
        self.inner, self.plan = inner, plan

    def _transform(self, path: str, body: Any) -> Any:
        if path == "/sensors/readings":
            return self.plan.readings(body)
        if path == "/actuators":
            return self.plan.actuators(body)
        return body

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        status, body = self.inner.get(path, params)
        return status, (self._transform(path, body) if status == 200 else body)

    def get_ok(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._transform(path, self.inner.get_ok(path, params))

    def command(self, name: str, value: int) -> tuple[int, Any]:
        fake = self.plan.command(name, value)
        return fake if fake is not None else self.inner.command(name, value)
