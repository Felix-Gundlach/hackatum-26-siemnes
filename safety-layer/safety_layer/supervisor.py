"""Supervisor: life-safety reflexes that run every tick, independent of the agent.

The agent needs many seconds per rack; the plant kills in seconds. The
supervisor therefore acts on its own, but only for life safety:

* danger in a rack     -> alarm + escape lighting on, doors unlocked, in the
                          rack and its neighbours (egress; also stops new arrivals)
* person may be inside
  and the air is bad   -> stop any agent discharge, run the exhaust fan
* person may be inside
  and heat is lethal   -> cut power and run the sprinkler (water is human-safe;
                          the hardware is worth less than a life)

Each reflex becomes a *latch*: the actuator is held at that value, and the
policy refuses agent commands that contradict it. A latch is released once
the rack that caused it has been hazard-free for ``release_ticks``.
Fire fighting for the sake of the hardware stays the agent's job.
"""

from __future__ import annotations

from typing import Any

from .config import Thresholds
from .model import WorldModel


def desired_latches(model: WorldModel) -> dict[str, dict[str, Any]]:
    """Return {actuator: {value, reason, rack}} the plant should be held at right now."""
    t: Thresholds = model.t
    want: dict[str, dict[str, Any]] = {}

    def hold(name: str, value: int, reason: str, rack: int) -> None:
        # The first reason wins; 1 for safety devices is never overridden by 0.
        want.setdefault(name, {"value": value, "reason": reason, "rack": rack})

    for rack_id, rack in model.racks.items():
        danger = rack.danger(t)
        air_bad = (
            rack.value("gas_agent") >= t.human_gas_agent
            or rack.value("oxygen", 21.0) <= t.human_oxygen + 1
            or rack.value("smoke") >= t.human_smoke / 2
            or rack.value("co2") >= t.human_co2 / 2
        )
        hot = rack.value("temperature") >= t.human_temperature or (
            rack.temperature_rise() >= t.temperature_rise_per_tick and rack.fire_evidence(t)
        )

        if rack.occupant_possible and rack.engaged("gas_pump"):
            hold(f"rack{rack_id}-gas_pump", 0, f"occupants may be present in rack {rack_id}", rack_id)
        if rack.presence_evidence(t):
            if air_bad and t.air_purge:
                hold(f"rack{rack_id}-exhaust_fan", 1, f"purge unsafe air around occupants in rack {rack_id}", rack_id)
                hold(f"rack{rack_id}-gas_pump", 0, f"unsafe air around occupants in rack {rack_id}", rack_id)
            if hot and rack.fire_evidence(t) and t.heat_rescue:
                why = f"lethal heat around occupants in rack {rack_id}"
                hold(f"rack{rack_id}-power_breaker", 1, why, rack_id)
                drained = rack.effective("power_breaker") and rack.value("power") <= t.sprinkler_max_power
                if drained or rack.value("temperature") >= t.rescue_sprinkler_temperature:
                    hold(f"rack{rack_id}-sprinkler", 1, why, rack_id)

        if danger:
            why = f"danger in rack {rack_id}: {', '.join(danger)}"
            for target in [rack_id, *model.neighbours(rack_id)]:
                hold(f"rack{target}-alarm", 1, why, rack_id)
                hold(f"rack{target}-evac_light", 1, why, rack_id)
                hold(f"rack{target}-door_lock", 0, why, rack_id)
    return want


def update_latches(model: WorldModel, latches: dict[str, dict[str, Any]]) -> tuple[dict, list[str]]:
    """Merge the desired latches into the held ones.

    Returns the new latch table and the names of released latches.
    """
    t = model.t
    want = desired_latches(model)
    new: dict[str, dict[str, Any]] = {}
    released: list[str] = []
    for name, latch in latches.items():
        if name in want:
            continue
        owner = model.racks.get(latch["rack"])
        # Water stays on until the rack is cool and no fire is reported, so it
        # does not flap on and off while stored heat keeps re-heating the rack.
        if name.endswith("-sprinkler") and owner is not None:
            if owner.value("temperature") < t.sprinkler_release_temperature and not owner.fire_event_active:
                released.append(name)
            else:
                new[name] = latch
            continue
        if owner is not None and owner.hazard_free_ticks < t.release_ticks:
            new[name] = latch  # keep holding until the rack has been calm for a while
        else:
            released.append(name)
    for name, latch in want.items():
        new[name] = {**latches.get(name, {}), **latch, "since_tick": latches.get(name, {}).get("since_tick", model.tick)}
    return new, released
