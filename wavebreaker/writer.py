"""Writer: the only component that sends commands to the controller (wavebreaker.md §9.1)."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .controller_client import ControllerClient, ControllerError


@dataclass
class WriteResult:
    ok: bool
    status: int
    body: dict[str, Any]
    error: str | None = None
    latency_ms: float = 0.0


class Writer:
    def __init__(self, client: ControllerClient):
        self.client = client
        self.log: deque[tuple[str, int, int | None, float]] = deque(maxlen=2000)  # (actuator, value, tick, mono)
        self.consecutive_failures = 0

    def write(self, actuator: str, value: int, tick: int | None) -> WriteResult:
        t0 = time.monotonic()
        try:
            status, body = self.client.command(actuator, int(value))
        except ControllerError as exc:
            self.consecutive_failures += 1
            return WriteResult(False, 0, {}, str(exc), (time.monotonic() - t0) * 1000)
        latency = (time.monotonic() - t0) * 1000
        if status != 200 or body.get("status") not in ("applied", None):
            # 4xx (unknown actuator, bad value) or a controller-side guardrail block.
            self.consecutive_failures = 0
            return WriteResult(False, status, body, body.get("error") or body.get("reason") or f"HTTP {status}",
                               latency)
        self.consecutive_failures = 0
        self.log.append((actuator, int(value), tick, time.monotonic()))
        return WriteResult(True, status, body, None, latency)

    def wrote_since(self, actuator: str, value: int, since_mono: float) -> bool:
        return any(a == actuator and v == value and m >= since_mono for a, v, _, m in reversed(self.log))

    def reset(self) -> None:
        self.log.clear()
        self.consecutive_failures = 0
