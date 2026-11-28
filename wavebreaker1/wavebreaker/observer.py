"""The only component that reads the controller.

``Observer.poll()`` fetches readings, actuators and events once per tick and
returns an immutable ``Snapshot``. Everything else (the model, the agent's
reads, the dashboard) works from snapshots. Rarely needed endpoints
(capabilities, history, ...) are fetched on demand and cached for one tick.
The Actuator Guarantee is the only other user of the client, and it only POSTs.
"""

from __future__ import annotations

import itertools
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests

from .config import ORACLE_PREFIXES, Config

SENSOR_RE = re.compile(r"^rack(\d+)-(top|bottom)-([a-z0-9_]+)$")
ACTUATOR_RE = re.compile(r"^rack(\d+)-([a-z_]+)$")


class PlantError(RuntimeError):
    """The controller could not be reached or answered with an error."""


class PlantClient:
    """Thin HTTP client. Refuses the simulator's oracle endpoints."""

    def __init__(self, base_url: str, token: str, timeout: float = 2.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {token}"})

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        if path.startswith(ORACLE_PREFIXES):
            raise PlantError(f"{path} is a simulator oracle and off limits")
        try:
            r = self._session.get(f"{self.base_url}{path}", params=params or None, timeout=self.timeout)
        except requests.RequestException as exc:
            raise PlantError(f"GET {path}: {exc.__class__.__name__}") from exc
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"raw": r.text}

    def get_ok(self, path: str, params: dict[str, Any] | None = None) -> Any:
        status, body = self.get(path, params)
        if status != 200:
            raise PlantError(f"GET {path}: HTTP {status}")
        return body

    def command(self, name: str, value: int) -> tuple[int, Any]:
        try:
            r = self._session.post(f"{self.base_url}/actuator/{name}/command", json={"value": value},
                                   timeout=self.timeout)
        except requests.RequestException as exc:
            raise PlantError(f"POST command {name}: {exc.__class__.__name__}") from exc
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"raw": r.text}


@dataclass(frozen=True)
class Snapshot:
    """One coherent read of the three observation endpoints."""

    id: int
    fetched_at: float                         # wall clock
    plant_tick: int | None                    # max sample_tick over all sensors
    readings_raw: dict[str, Any]              # full /sensors/readings body
    actuators_raw: dict[str, Any]             # full /actuators body
    events_raw: dict[str, Any]                # full /simulation/events body

    @property
    def readings(self) -> dict[str, Any]:
        return self.readings_raw.get("readings") or {}

    @property
    def quality(self) -> dict[str, Any]:
        return self.readings_raw.get("quality") or {}

    @property
    def actuators(self) -> dict[str, dict[str, Any]]:
        return self.actuators_raw.get("details") or {}

    @property
    def events(self) -> list[dict[str, Any]]:
        return list(self.events_raw.get("events") or [])

    @property
    def fire_states(self) -> dict[str, dict[str, Any]]:
        return dict(self.events_raw.get("fire_states") or {})

    def sensor(self, rack: int, position: str, kind: str) -> tuple[float | None, str, Any]:
        """(value, status, sample_tick); absent quality counts as missing."""
        name = f"rack{rack}-{position}-{kind}"
        value = self.readings.get(name)
        q = self.quality.get(name)
        if not isinstance(q, dict):
            return value, "missing", None
        return value, str(q.get("status", "missing")), q.get("sample_tick")

    def commanded(self) -> dict[str, int]:
        return {name: int(round(float(d.get("commanded") or 0.0))) for name, d in self.actuators.items()}

    def rack_ids(self) -> list[int]:
        ids = {int(m.group(1)) for n in self.readings if (m := SENSOR_RE.match(n))}
        ids |= {int(m.group(1)) for n in self.actuators if (m := ACTUATOR_RE.match(n))}
        return sorted(ids)


def make_snapshot(snapshot_id: int, readings: dict, actuators: dict, events: dict,
                  fetched_at: float | None = None) -> Snapshot:
    ticks = [q.get("sample_tick") for q in (readings.get("quality") or {}).values()
             if isinstance(q, dict) and isinstance(q.get("sample_tick"), int)]
    return Snapshot(snapshot_id, time.time() if fetched_at is None else fetched_at,
                    max(ticks) if ticks else None, readings, actuators, events)


@dataclass
class Observer:
    client: PlantClient
    cfg: Config
    _ids: Any = field(default_factory=lambda: itertools.count(1))
    _cache: dict[tuple, tuple[float, int, Any]] = field(default_factory=dict)
    _cache_lock: threading.Lock = field(default_factory=threading.Lock)
    last_error: str | None = None

    def poll(self) -> Snapshot | None:
        """Fetch one snapshot; None (and ``last_error``) if the controller is unreachable."""
        try:
            readings = self.client.get_ok("/sensors/readings")
            actuators = self.client.get_ok("/actuators")
            events = self.client.get_ok("/simulation/events", {"limit": self.cfg.events_limit})
        except PlantError as exc:
            self.last_error = str(exc)
            return None
        self.last_error = None
        return make_snapshot(next(self._ids), readings, actuators, events)

    def cached_get(self, path: str, params: dict[str, Any] | None = None,
                   ttl: float | None = None) -> tuple[int, Any]:
        """On-demand GET for endpoints outside the snapshot, cached for one tick."""
        key = (path, tuple(sorted((params or {}).items())))
        ttl = 1.0 / self.cfg.hz if ttl is None else ttl
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1], hit[2]
        status, body = self.client.get(path, params)
        with self._cache_lock:
            self._cache[key] = (now, status, body)
        return status, body
