"""Fail-safe: life-safety reflexes as priority-2 claims, rewritten every tick.

| ID | Situation                                             | Claims                                                     |
|----|-------------------------------------------------------|------------------------------------------------------------|
| F1 | danger in a rack                                      | alarm=1, evac_light=1, door_lock=0 in the rack + neighbours |
| F3 | presence evidence and unsafe air                      | exhaust_fan=1, gas_pump=0                                  |
| F4 | active fire, lethal heat, and presence evidence or    | power_breaker=1 once the escape light is effective, then    |
|    | a confirmed fire in a rack not confirmed empty        | sprinkler=1 once the power state allows water (L17)        |
| F5 | an egress protection failed (Actuator Guarantee)      | F1 for two racks on each side                              |
| F6 | confirmed fire (controller and sensors), any occupancy | power_breaker=1 (around possible occupants: once the escape light is effective) |

"Gas off around possible occupants" needs no reflex: the resolver's repair
step does it via rule L01.

A reflex is held until its owner rack has been hazard-free for ``hold_ticks``
(the sprinkler: until below 40 C with no active fire). On release, alarm,
escape light, exhaust and sprinkler get a one-tick *soft* claim back to 0,
which the resolver may refuse.
"""

from __future__ import annotations

from typing import Any

from .claims import Claim, new_claim
from .config import Config
from .model.belief import ACTIVE_FIRE_PHASES, EMPTY_CONFIRMED, PlantBelief, RackView
from .rules import LIFE, Evaluator, airborne_hazard

RESTORE_ON_RELEASE = {"alarm", "evac_light", "exhaust_fan", "sprinkler"}


def desired(belief: PlantBelief, current: dict[str, int], cfg: Config) -> dict[str, dict[str, Any]]:
    """{actuator: {value, reason, rack}} the fail-safe wants right now."""
    ev = Evaluator(belief, current, cfg)
    want: dict[str, dict[str, Any]] = {}

    def hold(name: str, value: int, reason: str, rack: int) -> None:
        want.setdefault(name, {"value": value, "reason": reason, "rack": rack})

    for rack_id, rb in sorted(belief.racks.items()):
        view: RackView = ev.view(rack_id, current)
        if rb.presence_evidence and airborne_hazard(rb):
            why = f"F3 purge unsafe air around occupants in rack {rack_id}"
            hold(f"rack{rack_id}-exhaust_fan", 1, why, rack_id)
            hold(f"rack{rack_id}-gas_pump", 0, why, rack_id)
        # F4 also acts on a confirmed fire in a rack that may hold someone, not only on presence
        # evidence: water is human-safe, costs at most 0.2 on a de-energised rack, and an unattended
        # fire spreads (Wavebreaker's O2). Presence evidence fades within seconds once occupants die
        # or leave. Only confirmed fires: a rack merely heated by a neighbour's fire keeps its power,
        # because the cut also stops its cooling airflow and would raise an occupant's heat dose.
        temp = rb.projected.get("temperature")
        lethal_heat = temp is None or temp >= cfg.bands["hazard"]["temperature"]
        confirmed_fire = rb.fire_phase in ACTIVE_FIRE_PHASES and rb.fire_inferred
        if rb.fire_active and lethal_heat and (
                rb.presence_evidence or (confirmed_fire and rb.occupancy != EMPTY_CONFIRMED)):
            why = f"F4 lethal heat around possible occupants in rack {rack_id}"
            if view.evac_on or view.breaker_open:
                hold(f"rack{rack_id}-power_breaker", 1, why, rack_id)
            if not view.water_blocked_by_power:
                hold(f"rack{rack_id}-sprinkler", 1, why + " (power state allows water)", rack_id)
        # F6: isolate every confirmed fire (controller and sensors agree), whatever the occupancy
        # (Wavebreaker's O3). An isolated electrical fire grows to 45 % intensity instead of 100 %,
        # and the cut is the precondition for cheap water. Around possible occupants only once the
        # escape light works (L10).
        if confirmed_fire and (not view.not_empty or view.evac_on or view.breaker_open):
            hold(f"rack{rack_id}-power_breaker", 1, f"F6 isolate the confirmed fire in rack {rack_id}", rack_id)
        if rb.danger:
            radius = 2 if "egress protection failed" in rb.danger else 1
            tag = "F5" if radius == 2 else "F1"
            why = f"{tag} danger in rack {rack_id}: {', '.join(rb.danger)}"
            for target in range(rack_id - radius, rack_id + radius + 1):
                if target in belief.racks:
                    hold(f"rack{target}-alarm", 1, why, rack_id)
                    hold(f"rack{target}-evac_light", 1, why, rack_id)
                    hold(f"rack{target}-door_lock", 0, why, rack_id)
    return want


class FailSafe:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.held: dict[str, dict[str, Any]] = {}

    def reset(self) -> None:
        self.held = {}

    def claims(self, belief: PlantBelief, current: dict[str, int], now: float) -> list[Claim]:
        want = desired(belief, current, self.cfg)
        ev = Evaluator(belief, current, self.cfg)
        kept: dict[str, dict[str, Any]] = {}
        releases: list[tuple[str, dict[str, Any]]] = []
        for name, h in self.held.items():
            if name in want:
                continue
            owner = belief.racks.get(h["rack"])
            if owner is None:
                continue
            # A hold-over (no longer actively wanted) that the life rules now forbid is dropped,
            # e.g. water on a rack whose power crept back above 0.5 kW. Repair then fixes the plant.
            if ev.violations_of(name, {**current, name: h["value"]}, LIFE):
                continue
            # F3 protects occupants from bad air. Once the rack is proven empty (the same standard gas
            # needs), the reason is gone; waiting for the fire to end would only block suppression.
            if self.cfg.failsafe_release_on_empty and h["reason"].startswith("F3") \
                    and owner.occupancy == EMPTY_CONFIRMED:
                if name.split("-", 1)[1] in RESTORE_ON_RELEASE and h["value"] == 1:
                    releases.append((name, h))
                continue
            if name.endswith("-sprinkler"):
                temp = owner.worst.get("temperature")
                keep = owner.fire_active or temp is None or temp >= self.cfg.sprinkler_release_temperature
            else:
                keep = owner.hazard_free_ticks < self.cfg.hold_ticks
            if keep:
                kept[name] = h
            elif name.split("-", 1)[1] in RESTORE_ON_RELEASE and h["value"] == 1:
                releases.append((name, h))
        kept.update(want)
        self.held = kept
        out = [new_claim("failsafe", n, h["value"], h["reason"], rack=h["rack"], created=now)
               for n, h in sorted(kept.items())]
        out += [new_claim("failsafe", n, 0, f"release after hazard-free period ({h['reason']})", soft=True,
                          rack=h["rack"], created=now) for n, h in releases]
        return out
