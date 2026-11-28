"""What the agent sees: raw controller data plus added safety fields, never substituted values.

Modes (``SAFETY_AGENT_VIEW``):

* ``off``             - plain controller responses.
* ``fields``          - adds a top-level ``safety`` object to ``/sensors/readings``
                        and ``held_by`` / ``held_value`` to ``/actuators`` details.
* ``virtual_sensors`` - as ``fields``, plus a few beliefs exposed as extra sensors
                        (``rackN-top-safety_occupancy``, ``rackN-top-safety_energised``).
                        The unchanged Hermes agent passes any sensor type listed in
                        ``/capabilities`` to the LLM, so these reach the model
                        without changing the agent's code.
"""

from __future__ import annotations

import copy
from typing import Any

from .observer import SENSOR_RE, Snapshot

OCCUPANCY_CODE = {"EMPTY_CONFIRMED": 0.0, "CLEARING": 0.5, "UNKNOWN": 0.5, "OCCUPIED": 1.0}
VIRTUAL_TYPES = {
    "safety_occupancy": {
        "description": "Safety layer belief: 0 = rack confirmed empty, 0.5 = not confirmed, 1 = occupied.",
        "unit": "belief", "range": [0.0, 1.0], "nominal": 0.0, "alert_threshold": None,
        "measurement_model": {"detection_floor": None, "resolution": 0.5, "response_seconds": 0.0},
    },
    "safety_energised": {
        "description": "Safety layer belief: 1 = rack may carry power (water forbidden), 0 = proven de-energised.",
        "unit": "belief", "range": [0.0, 1.0], "nominal": 1.0, "alert_threshold": None,
        "measurement_model": {"detection_floor": None, "resolution": 1.0, "response_seconds": 0.0},
    },
}


def readings_response(snap: Snapshot, args: dict[str, str], safety: dict[str, Any] | None, mode: str) -> dict[str, Any]:
    body = copy.deepcopy(snap.readings_raw)
    readings, quality = dict(body.get("readings") or {}), dict(body.get("quality") or {})
    if mode == "virtual_sensors" and safety:
        for rack_id, r in safety.get("racks", {}).items():
            for kind, value in (("safety_occupancy", OCCUPANCY_CODE.get(r["occupancy"], 0.5)),
                                ("safety_energised", 1.0 if r["energised"] else 0.0)):
                name = f"rack{rack_id}-top-{kind}"
                readings[name] = value
                quality[name] = {"status": "good", "sample_tick": snap.plant_tick, "age_seconds": 0}
    rack_id, sensor_type = args.get("rack_id"), args.get("sensor_type")
    if rack_id or sensor_type:
        def keep(name: str) -> bool:
            m = SENSOR_RE.match(name)
            return bool(m) and (not rack_id or m.group(1) == str(rack_id)) and (not sensor_type or m.group(3) == sensor_type)
        readings = {k: v for k, v in readings.items() if keep(k)}
        quality = {k: v for k, v in quality.items() if keep(k)}
    body["readings"], body["quality"], body["count"] = readings, quality, len(readings)
    if mode != "off" and safety is not None:
        racks = safety.get("racks", {})
        if rack_id:
            racks = {k: v for k, v in racks.items() if str(k) == str(rack_id)}
        body["safety"] = {**{k: v for k, v in safety.items() if k != "racks"}, "racks": racks}
    return body


def actuators_response(snap: Snapshot, held: dict[str, dict[str, Any]], mode: str) -> dict[str, Any]:
    body = copy.deepcopy(snap.actuators_raw)
    if mode != "off":
        for name, h in held.items():
            d = (body.get("details") or {}).get(name)
            if d is not None:
                d["held_by"], d["held_value"], d["held_reason"] = h["by"], h["value"], h["reason"]
    return body


def events_response(snap: Snapshot, limit: int) -> dict[str, Any]:
    body = copy.deepcopy(snap.events_raw)
    events = list(body.get("events") or [])
    body["events"] = events[-limit:] if limit > 0 else []
    return body


def capabilities_response(raw: dict[str, Any], mode: str) -> dict[str, Any]:
    if mode != "virtual_sensors":
        return raw
    body = copy.deepcopy(raw)
    body.setdefault("sensor_types", {}).update(VIRTUAL_TYPES)
    return body


def blocked_response(name: str, requested: Any, rules: list[str], reason: str, held_by: str | None = None,
                     alternatives: list[str] | None = None) -> dict[str, Any]:
    body = {"status": "blocked", "name": name, "requested": requested, "rule": ",".join(rules) or "L99",
            "reason": reason, "blocked_by": "safety_layer"}
    if held_by:
        body["held_by"] = held_by
    if alternatives:
        body["allowed_alternatives"] = alternatives
    return body
