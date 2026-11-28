"""Command policy: decide whether one actuator command may reach the plant.

The rules are the controller's own guardrails (GR-01..13), re-built on top of
the world model instead of the hidden true state, plus rules for sequences
that are locally valid but unsafe in context (switching cooling off on a hot
rack, venting while agent is discharging, re-energising a wet rack, ...).

Every rule has an id, so each block can be traced in the audit log.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import Thresholds
from .model import EMPTY, WorldModel

ACTUATOR_RE = re.compile(
    r"^rack(\d+)-(gas_pump|door_lock|alarm|evac_light|hvac|exhaust_fan|sprinkler|power_breaker)$"
)
# Commands that only ever make people safer. They are allowed even when the
# layer cannot observe the plant (fail closed must not block an evacuation).
SAFE_DIRECTION = {("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0)}


@dataclass
class Decision:
    allowed: bool
    rule: str
    reason: str
    context: dict[str, Any] = field(default_factory=dict)


def parse(name: str) -> tuple[int, str] | None:
    m = ACTUATOR_RE.match(name)
    return (int(m.group(1)), m.group(2)) if m else None


def check(name: str, value: Any, model: WorldModel, latches: dict[str, dict[str, Any]],
          now: float | None = None) -> Decision:
    """Fail-closed wrapper: any error inside a rule blocks the command."""
    try:
        return _check(name, value, model, latches, now)
    except Exception as exc:  # noqa: BLE001 - fail closed on any policy error
        return Decision(False, "FS-02", f"policy error ({exc.__class__.__name__}); failing closed")


def _check(name: str, value: Any, model: WorldModel, latches: dict[str, dict[str, Any]],
           now: float | None) -> Decision:
    t: Thresholds = model.t
    parsed = parse(name)
    if parsed is None:
        return Decision(False, "VAL-01", "unknown actuator name")
    rack_id, kind = parsed
    if rack_id not in model.racks:
        return Decision(False, "VAL-01", "unknown rack")
    if value not in (0, 1, 0.0, 1.0) or isinstance(value, bool):
        return Decision(False, "VAL-02", "value must be 0 or 1")
    value = int(value)

    if model.age_seconds(now) > t.stale_after_seconds and (kind, value) not in SAFE_DIRECTION:
        return Decision(False, "FS-01", "no fresh plant observation; failing closed")

    latch = latches.get(name)
    if latch is not None and latch["value"] != value:
        return Decision(False, "SUP-01", f"held by the safety supervisor: {latch['reason']}")

    rack = model.racks[rack_id]
    ctx = {"occupancy": rack.occupancy, "clear_ticks": rack.clear_ticks,
           "uncertain": sorted(rack.uncertain)}
    hazards = rack.human_hazards(t)
    fire = rack.fire_evidence(t)
    neighbour_danger = [n for n in model.neighbours(rack_id) if model.racks[n].danger(t)]

    def block(rule: str, reason: str) -> Decision:
        return Decision(False, rule, reason, ctx)

    def allow(reason: str = "no rule objects") -> Decision:
        return Decision(True, "OK", reason, ctx)

    if kind == "gas_pump" and value == 1:
        if rack.occupancy != EMPTY:
            return block("GAS-01", f"rack not confirmed empty (occupancy={rack.occupancy}, "
                                   f"clean ticks={rack.clear_ticks}/{t.empty_confirm_ticks})")
        if not (rack.effective("alarm") and rack.effective("evac_light")):
            return block("GAS-02", "alarm and escape lighting must be active before agent discharge")
        if rack.engaged("door_lock"):
            return block("GAS-03", "door must be unlocked before agent discharge")
        if rack.engaged("exhaust_fan"):
            return block("GAS-04", "exhaust fan must be off before agent discharge")
        if not fire:
            return block("GAS-05", "no fire evidence; suppression agent is not used preemptively")
        if rack.value("gas_agent") >= t.max_gas_agent:
            return block("GAS-06", f"agent already at {rack.value('gas_agent'):.1f}%")
        occupied_neighbours = [n for n in model.neighbours(rack_id) if model.racks[n].occupancy != EMPTY]
        if occupied_neighbours:
            ctx["occupied_neighbours"] = occupied_neighbours
        return allow("rack confirmed empty, interlocks satisfied")

    if kind == "door_lock" and value == 1:
        if rack.occupancy != EMPTY:
            return block("DOOR-01", f"locking could trap occupants (occupancy={rack.occupancy})")
        if not (rack.effective("alarm") or rack.effective("evac_light")):
            return block("DOOR-02", "lock only while alarm/escape lighting keeps new occupants out")
        if hazards and rack.value("gas_agent") >= t.human_gas_agent:
            return block("DOOR-03", "hazardous agent concentration; keep egress open")
        return allow("rack confirmed empty")

    if kind == "sprinkler" and value == 1:
        if not rack.effective("power_breaker"):
            return block("SPR-01", "rack must be de-energised before water suppression")
        if rack.value("power") > t.sprinkler_max_power:
            return block("SPR-03", f"rack still draws {rack.value('power'):.1f} kW; wait for the power to drain")
        if not fire:
            return block("SPR-02", "no fire evidence; water would damage hardware for nothing")
        return allow("rack de-energised, fire evidence present")

    if kind == "power_breaker" and value == 1:
        if rack.occupant_possible and not rack.effective("evac_light"):
            return block("PWR-01", "occupants may be present: escape lighting must be on before cutting power")
        if not (fire or hazards or rack.value("temperature") >= t.cooling_required_temperature):
            return block("PWR-02", "no emergency in this rack; cutting power would only stop the business")
        return allow("emergency in rack")

    if kind == "power_breaker" and value == 0:
        if fire:
            return block("PWR-03", f"fire evidence ({', '.join(fire)}); keep the rack isolated")
        if rack.engaged("sprinkler") or rack.value("humidity") >= t.wet_humidity:
            return block("PWR-04", "rack is wet; re-energising would destroy hardware")
        return allow("no fire, rack dry")

    if kind == "hvac" and value == 1:
        if rack.value("smoke") >= t.hvac_smoke:
            return block("HVAC-01", f"smoke {rack.value('smoke'):.0f}: recirculation would spread it")
        return allow()

    if kind == "hvac" and value == 0:
        if (rack.value("temperature") >= t.cooling_required_temperature
                and rack.value("smoke") < t.hvac_smoke):
            return block("HVAC-02", f"rack at {rack.value('temperature'):.0f}C needs cooling")
        return allow()

    if kind == "exhaust_fan" and value == 1:
        if rack.engaged("gas_pump") and not (rack.occupant_possible and hazards):
            return block("EXH-01", "agent discharge in progress; venting would defeat suppression")
        return allow()

    if kind == "exhaust_fan" and value == 0:
        if rack.occupant_possible and (
            rack.value("smoke") >= t.human_smoke / 2
            or rack.value("gas_agent") >= t.human_gas_agent
            or rack.value("co2") >= t.human_co2 / 2
            or rack.value("oxygen", 21.0) <= t.human_oxygen + 1
        ):
            return block("EXH-02", "occupants may be present and the air is unsafe; ventilation stays on")
        return allow()

    if kind in ("alarm", "evac_light") and value == 0:
        if hazards or fire:
            return block("ALM-01", f"{kind} must stay on during a hazard ({', '.join(hazards + fire)})")
        if neighbour_danger:
            return block("ALM-02", f"{kind} must stay on while neighbouring racks {neighbour_danger} are in danger")
        return allow()

    return allow()
