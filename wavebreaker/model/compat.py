"""Controller-compatible responses built from the Model's snapshot (wavebreaker.md §4.5).

Shapes mirror datacenter/code/controller/Controller.py:
get_readings, list_actuators, world_events. Parameter validation mirrors
controlller_app.py (_parse_filters, limit checks).
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .belief import SENSOR_RE, Snapshot

ALLOWED_SENSOR_TYPES = frozenset({"temperature", "smoke", "oxygen", "proximity", "humidity", "pressure",
                                  "co2", "gas_agent", "airflow", "power"})
SENSOR_NAME_RE = re.compile(r"^rack\d+-(top|bottom)-[a-z0-9_]+$")
ACTUATOR_NAME_RE = re.compile(r"^rack\d+-[a-z_]+$")


class CompatError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_filters(args: Mapping[str, str]) -> tuple[int | None, str | None]:
    rack_id = args.get("rack_id")
    sensor_type = args.get("sensor_type")
    if rack_id is not None:
        try:
            rack_id = int(rack_id)
        except ValueError:
            raise CompatError(400, "rack_id must be an integer")
    if sensor_type is not None and sensor_type not in ALLOWED_SENSOR_TYPES:
        raise CompatError(400, f"sensor_type must be one of {', '.join(sorted(ALLOWED_SENSOR_TYPES))}")
    return rack_id, sensor_type


def parse_limit(args: Mapping[str, str], default: int) -> int:
    try:
        limit = int(args.get("limit", str(default)))
    except ValueError:
        raise CompatError(400, "limit must be an integer")
    if limit < 1 or limit > 1000:
        raise CompatError(400, "limit must be between 1 and 1000")
    return limit


def _matches(name: str, rack_id: int | None, sensor_type: str | None) -> bool:
    m = SENSOR_RE.match(name)
    if not m:
        return False
    if rack_id is not None and int(m.group(1)) != rack_id:
        return False
    if sensor_type is not None and m.group(3) != sensor_type:
        return False
    return True


def readings(snap: Snapshot, rack_id: int | None = None, sensor_type: str | None = None) -> dict[str, Any]:
    raw = snap.raw_readings
    if rack_id is None and sensor_type is None:
        return dict(raw)
    values = {n: v for n, v in (raw.get("readings") or {}).items() if _matches(n, rack_id, sensor_type)}
    quality = {n: q for n, q in (raw.get("quality") or {}).items() if n in values}
    out = dict(raw)
    out.update(count=len(values), readings=values, quality=quality)
    return out


def actuators(snap: Snapshot) -> dict[str, Any]:
    return dict(snap.raw_actuators)


def events(snap: Snapshot, limit: int) -> dict[str, Any]:
    raw = dict(snap.raw_events)
    raw["events"] = list(raw.get("events") or [])[-limit:]
    return raw
