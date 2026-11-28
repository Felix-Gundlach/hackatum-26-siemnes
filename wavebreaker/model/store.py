"""Snapshot history (wavebreaker.md §4.2)."""

from __future__ import annotations

import threading
from collections import deque
from typing import Any

from .belief import Snapshot


class Store:
    def __init__(self, capacity: int = 600):
        self._snapshots: deque[Snapshot] = deque(maxlen=capacity)
        self._events: deque[dict[str, Any]] = deque(maxlen=2000)
        self._seen: set[tuple] = set()
        self._lock = threading.Lock()

    def add(self, snap: Snapshot) -> None:
        with self._lock:
            self._snapshots.append(snap)
            for ev in snap.events:
                key = (ev.get("timestamp"), ev.get("event"), ev.get("rack_id"))
                if key not in self._seen:
                    self._seen.add(key)
                    self._events.append(ev)

    def clear(self) -> None:
        with self._lock:
            self._snapshots.clear()
            self._events.clear()
            self._seen.clear()

    def latest(self) -> Snapshot | None:
        with self._lock:
            return self._snapshots[-1] if self._snapshots else None

    def previous_tick_snapshot(self) -> Snapshot | None:
        """The newest snapshot of an earlier plant tick than the latest one."""
        with self._lock:
            if not self._snapshots:
                return None
            tick = self._snapshots[-1].tick
            for snap in reversed(self._snapshots):
                if snap.tick != tick:
                    return snap
            return None

    def series(self, sensor: str, limit: int = 60) -> list[dict[str, Any]]:
        """Per-tick samples of one sensor from the stored snapshots (oldest first)."""
        out: list[dict[str, Any]] = []
        last_tick = None
        with self._lock:
            snaps = list(self._snapshots)
        for snap in snaps:
            if snap.tick == last_tick:
                continue
            last_tick = snap.tick
            if sensor in snap.readings:
                out.append({"tick": snap.tick, "value": snap.readings.get(sensor),
                            "quality": snap.quality.get(sensor)})
        return out[-limit:]

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)[-limit:]
