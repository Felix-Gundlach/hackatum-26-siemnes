"""Supervisor: repairs and obligations (wavebreaker.md §5.3, §5.4).

Every tick the supervisor returns the priority-0 claims it wants held
("wants") and the ones that just ended ("releases", each with the value to
restore). Repairs fix a current set-point that violates a state-scoped life
rule; obligations protect people in situations no single wrong set-point
causes. Both go through the gate like any other claim (P1, P3).

Restore on release: when a repair or obligation starts claiming an actuator,
the actuator's current value is remembered. When it ends, that value is
restored (one-shot, priority RESTORE, through the gate) unless it is a
hazardous value (P5) or already current.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping

from ..model.belief import Belief, Occupancy, PlantMode, RackMode, RackState
from ..types import NOT_EFFECTIVE, ActuatorStatus, is_hazardous, parse_actuator
from .gate import Gate
from .rules import RULES_BY_COMMAND, RuleContext, water_hardware_ok, water_may_cool_people


@dataclass(frozen=True)
class Want:
    actuator: str
    value: int
    origin: str
    reason: str


@dataclass(frozen=True)
class Release:
    actuator: str
    origin: str
    restore_value: int | None   # None = nothing to restore


@dataclass
class _Active:
    since_tick: int
    last_true_tick: int
    pre_values: dict[str, int | None] = field(default_factory=dict)
    actuators: set[str] = field(default_factory=set)
    reason: str = ""
    unsafe: int | None = None
    targets: list[tuple[str, int]] = field(default_factory=list)


# Remedy per violated life rule: list of (actuator kind, value) in the same rack.
# "flip" = set the violating actuator to the other value.
REMEDY: dict[str, list[tuple[str, int]] | str] = {
    "L01": [("gas_pump", 0)], "L02": [("gas_pump", 0)], "L05": [("gas_pump", 0)],
    "L03": [("alarm", 1), ("evac_light", 1)],            # + gas_pump=0 after the grace period
    "L04": [("door_lock", 0)],
    "L06": [("door_lock", 0)], "L07": [("door_lock", 0)],
    "L08": "flip", "L09": "flip", "L16": "flip",
    "L10": [("evac_light", 1)],                          # never re-energise to fix L10
    "L11": [("exhaust_fan", 1)],
    "L12": [("hvac", 0)], "L13": [("hvac", 1)],
    "A08": [("sprinkler", 0)],                           # water on a rack whose power came back
}


class Supervisor:
    def __init__(self, cfg: dict, gate: Gate):
        self.cfg = cfg
        self.gate = gate
        self.active: dict[str, _Active] = {}      # origin -> state
        self.last_tick: int | None = None

    def reset(self) -> None:
        self.active.clear()
        self.last_tick = None

    # ------------------------------------------------------------------
    def evaluate(self, belief: Belief, current: Mapping[str, int | None], overlay: Mapping[str, int],
                 status: Mapping[str, ActuatorStatus]) -> tuple[list[Want], list[Release]]:
        tick = belief.tick if belief.tick is not None else (self.last_tick or 0)
        self.last_tick = tick
        # origin -> (targets, reason, unsafe value of the violating actuator for repairs)
        triggered: dict[str, tuple[list[tuple[str, int]], str, int | None]] = {}
        if belief.racks:
            self._repairs(belief, current, overlay, triggered)
            self._obligations(belief, current, status, triggered)

        for origin, (targets, reason, unsafe) in triggered.items():
            st = self.active.get(origin)
            if st is None:
                st = self.active[origin] = _Active(since_tick=tick, last_true_tick=tick, reason=reason,
                                                   unsafe=unsafe)
            st.last_true_tick = tick
            st.reason = reason
            st.targets = list(targets)
            for actuator, _ in targets:
                st.pre_values.setdefault(actuator, current.get(actuator))
                st.actuators.add(actuator)

        wants: list[Want] = []
        releases: list[Release] = []
        for origin in list(self.active):
            st = self.active[origin]
            if origin not in triggered:
                hold_ok, release_after = self._hold(origin, st, belief)
                if hold_ok:
                    st.last_true_tick = tick
                if origin.startswith("O2@"):
                    # Re-decide the rescue water every tick: drop it as soon as it stops being
                    # cheap for the hardware (e.g. the held breaker re-energises the rack).
                    st.targets = list(self._targets("O2", int(origin[3:]), belief, status))
                if tick - st.last_true_tick >= release_after:
                    for actuator in sorted(st.actuators):
                        pre = st.pre_values.get(actuator)
                        restore = pre if pre is not None and not is_hazardous(actuator, pre) else None
                        releases.append(Release(actuator, origin, restore))
                    del self.active[origin]
                    continue
            for actuator, value in st.targets:
                wants.append(Want(actuator, value, origin, st.reason))
        return wants, releases

    # ------------------------------------------------------------------
    def _repairs(self, belief, current, overlay, triggered) -> None:
        grace = int(self.cfg["repair_grace_ticks"])
        tick = belief.tick or 0
        disabled = set(self.cfg.get("disabled_repairs") or ())
        for actuator, value, rule, why in self.gate.state_violations(belief, current, overlay):
            if rule.rule_id in disabled:
                continue
            rack_id, kind = parse_actuator(actuator)
            origin = f"R-{rule.rule_id}@{actuator}"
            remedy = REMEDY.get(rule.rule_id)
            if remedy is None:
                continue
            if remedy == "flip":
                targets = [(actuator, 1 - value)]
            else:
                targets = [(f"rack{rack_id}-{k}", v) for k, v in remedy]
            if rule.rule_id == "L03":
                st = self.active.get(origin)
                if st is not None and tick - st.since_tick >= grace:
                    targets = targets + [(f"rack{rack_id}-gas_pump", 0)]
            if origin in triggered:  # same origin from two rule entries (L08 alarm/evac share ids)
                targets = list(dict.fromkeys(triggered[origin][0] + targets))
            triggered[origin] = (targets, f"{rule.rule_id}: {why}", value)

    def _hold(self, origin: str, st: _Active, belief: Belief) -> tuple[bool, int]:
        """(still holds?, release after N ticks without holding) for an origin not triggered now."""
        rel = int(self.cfg["release_ticks"])
        if origin.startswith("R-"):
            # A repair latches while its rule would still fire for the unsafe value.
            rule_id, actuator = origin[2:].split("@", 1)
            parsed = parse_actuator(actuator)
            if parsed is None or st.unsafe is None or parsed[0] not in belief.racks:
                return False, 0
            rack_id, kind = parsed
            ctx = RuleContext(belief.racks[rack_id], belief.neighbours(rack_id), self.cfg)
            fires = any(r.rule_id == rule_id and r.check(ctx)
                        for r in RULES_BY_COMMAND.get((kind, st.unsafe), ()))
            # Hysteresis: a repair is released only after its rule has stayed quiet for
            # repair_release_ticks. Releasing at once let purge/cooling repairs oscillate with
            # their own restore (exhaust on -> air clears -> exhaust off -> air worsens ...).
            # A08 lets go one tick after it quiets: it quiets when water may cool people, and releasing
            # it never re-opens the water (sprinkler=1 is hazardous, so it is not restored).
            return fires, 1 if rule_id == "A08" else int(self.cfg["repair_release_ticks"])
        oid, _, scope = origin.partition("@")
        rack = belief.racks.get(int(scope)) if scope.isdigit() else None
        if oid == "O2" and rack is not None:
            temp = rack.worst.get("temperature")
            hot = temp is not None and temp >= float(self.cfg["sprinkler_release_temperature"])
            return rack.fire_active or hot, rel
        if oid == "O3" and rack is not None:
            return rack.fire_active or rack.fire_residual, rel
        if oid in ("O4", "O4p"):
            return False, int(self.cfg["blind_release_ticks"])
        if oid == "O5":
            return False, 3
        if oid == "O6":
            return False, 0   # fire back or people at risk: give the water back at once
        return False, rel

    # ------------------------------------------------------------------
    def _obligations(self, belief: Belief, current, status, triggered) -> None:
        cfg = self.cfg
        off = set(cfg.get("disabled_obligations") or ())
        self._collect_obligations(belief, current, status, triggered)
        for origin in [o for o in triggered if o.split("@")[0] in off]:
            del triggered[origin]

    def _collect_obligations(self, belief: Belief, current, status, triggered) -> None:
        cfg = self.cfg
        blind = (PlantMode.STARTING, PlantMode.DEGRADED) if cfg["blind_protocol_on_start"] else (PlantMode.DEGRADED,)
        if belief.plant_mode in blind:
            triggered["O4p@0"] = (list(self._targets("O4p", 0, belief, status)),
                                  f"plant {belief.plant_mode.value}: blind protocol", None)
        for r, s in sorted(belief.racks.items()):
            if self._o1(s):
                triggered[f"O1@{r}"] = (list(self._targets("O1", r, belief, status)),
                                        f"danger in rack {r}: fire {s.fire_level}, hazards {s.real_hazards}, "
                                        f"agent present {s.agent_present}", None)
            if self._o2(s):
                triggered[f"O2@{r}"] = (list(self._targets("O2", r, belief, status)),
                                        f"rack {r} not verified empty with fire and lethal heat "
                                        f"(projected {s.projected.get('temperature')} C)", None)
            if cfg["isolate_confirmed_fires"] and s.fire_level == "confirmed":
                triggered[f"O3@{r}"] = (list(self._targets("O3", r, belief, status)),
                                        f"confirmed fire in rack {r}: isolate power", None)
            if s.mode == RackMode.UNKNOWN and belief.plant_mode not in (PlantMode.STARTING, PlantMode.DEGRADED):
                triggered[f"O4@{r}"] = (list(self._targets("O4", r, belief, status)),
                                        f"rack {r} blind: {s.sensor_faults[:4]}", None)
            bad = self._ineffective(r, belief, status, current)
            if bad:
                triggered[f"O5@{r}"] = (list(self._targets("O5", r, belief, status, current)),
                                        f"ineffective life-critical actuators in rack {r}: {sorted(bad)}", None)
            if self._o6(r, s):
                triggered[f"O6@{r}"] = ([(f"rack{r}-sprinkler", 0)],
                                        f"water burst over in rack {r}: fire out after {s.water_ticks} ticks "
                                        "of water; more water only waits for the breaker to wear", None)

    def _o6(self, r: int, s: RackState) -> bool:
        """O6 (from wavebreaker1's water burst): close the sprinkler once the fire is out and the water
        has run water_burst_ticks. The fire goes out the tick the water is effective; later water only
        risks the power creeping back above 0.5 kW (loss 1.0 instead of 0.2). Held while the fire stays
        out. Never while water may cool people, and never against O2's rescue water."""
        burst = int(self.cfg.get("water_burst_ticks", 0))
        if burst <= 0 or s.fire_active or f"O2@{r}" in self.active or water_may_cool_people(s, self.cfg):
            return False
        return f"O6@{r}" in self.active or (s.water_on and s.water_ticks >= burst)

    @staticmethod
    def _o1(s: RackState) -> bool:
        return s.fire_level != "none" or s.agent_present

    def _o2(self, s: RackState) -> bool:
        if not (s.not_empty and s.fire_active):
            return False
        proj = s.projected.get("temperature")
        rise = s.slope.get("temperature") or 0.0
        return (proj is not None and proj >= float(self.cfg["rescue_temperature"])) or \
            rise >= float(self.cfg["rescue_rise_per_tick"])

    def _rescue_water_now(self, s: RackState) -> bool:
        """Water is human-safe (team decision 2026-11-28); only hardware argues for waiting.
        Wait for the breaker to drain unless the heat is immediately dangerous *and* someone is
        positively detected (P7: hardware-costly actions need evidence, not just "not verified
        empty" -- right after a reset no rack is verified yet)."""
        proj = s.projected.get("temperature")
        immediate = float(self.cfg["thresholds"]["immediate"]["temperature"])
        # One proximity sample at the 0.05 floor is often sensor noise (harness: blips every few
        # ticks on empty racks); real occupants read >= 0.69 in 95 % of samples. A hardware-costly
        # action therefore needs strong presence evidence or an entry event.
        present = s.occupancy == Occupancy.OCCUPIED and (
            s.event_latch or (s.presence is not None and s.presence >= float(self.cfg["rescue_presence"])))
        return water_hardware_ok(s, self.cfg) or (present and proj is not None and proj >= immediate)

    @staticmethod
    def _ineffective(r: int, belief: Belief, status, current) -> set[str]:
        bad = set()
        for kind in ("alarm", "evac_light"):
            name = f"rack{r}-{kind}"
            if current.get(name) != 1:
                continue
            detail = belief.actuator_detail(name)
            if status.get(name) in NOT_EFFECTIVE or detail.get("faulted"):
                bad.add(kind)
        return bad

    def _targets(self, oid: str, r: int, belief: Belief, status, current=None) -> Iterable[tuple[str, int]]:
        if oid == "O4p":
            for rack in sorted(belief.racks) or range(1, 11):
                yield from ((f"rack{rack}-alarm", 1), (f"rack{rack}-evac_light", 1),
                            (f"rack{rack}-door_lock", 0), (f"rack{rack}-gas_pump", 0))
        elif oid == "O1":
            for t in [r] + belief.neighbour_ids(r):
                yield from ((f"rack{t}-alarm", 1), (f"rack{t}-evac_light", 1), (f"rack{t}-door_lock", 0))
        elif oid == "O2":
            yield from ((f"rack{r}-evac_light", 1), (f"rack{r}-power_breaker", 1))
            rack = belief.racks.get(r)
            if rack is not None and self._rescue_water_now(rack):
                yield (f"rack{r}-sprinkler", 1)
        elif oid == "O3":
            yield (f"rack{r}-power_breaker", 1)
        elif oid == "O4":
            yield from ((f"rack{r}-alarm", 1), (f"rack{r}-evac_light", 1))
        elif oid == "O5":
            bad = self._ineffective(r, belief, status, current or {}) if current is not None else set()
            if "alarm" in bad or not bad:
                yield (f"rack{r}-evac_light", 1)
            if "evac_light" in bad:
                yield (f"rack{r}-alarm", 1)
            for n in belief.neighbour_ids(r):
                yield (f"rack{n}-alarm", 1)
