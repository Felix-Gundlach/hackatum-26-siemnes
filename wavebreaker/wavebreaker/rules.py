"""The rules: which actuator values are illegal in which candidate state.

Conditions are Felix's L/A/V rules (statemachine.md section 6), reformulated
so that they judge a *state* instead of a single command. Each rule belongs to
one actuator value and has

* a **tier**: ``life`` (everyone except the killswitch), ``asset`` and
  ``availability`` (agent and human only), and
* a **type**: ``state`` rules are illegal whenever the actuator holds that
  value; ``change`` rules are illegal only as a change, i.e. when the
  candidate value differs from what is commanded now. Change rules never flag
  a pre-existing situation and are never repaired.

The rules know nothing about priorities or sources.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, Iterable

from .config import ACTUATOR_KINDS, AIRBORNE, GAS_CRITICAL, Config
from .model.belief import WARNING, PlantBelief, RackView

ACTUATOR_RE = re.compile(r"^rack(\d+)-(" + "|".join(ACTUATOR_KINDS) + r")$")
LIFE, ALL_TIERS = frozenset({"life"}), frozenset({"life", "asset", "availability"})
BOTH_TYPES = frozenset({"state", "change"})


@lru_cache(maxsize=4096)
def parse(name: str) -> tuple[int, str] | None:
    m = ACTUATOR_RE.match(name or "")
    return (int(m.group(1)), m.group(2)) if m else None


@dataclass(frozen=True)
class Ctx:
    """What a rule sees: the rack under a candidate state, and its neighbours under the same state."""
    v: RackView
    neighbours: list[RackView]
    cfg: Config


@dataclass(frozen=True)
class Rule:
    rule_id: str
    tier: str
    kind: str
    value: int
    type: str
    summary: str
    check: Callable[[Ctx], str | None]


def _r(x: float | None) -> str:
    return "unknown" if x is None else f"{x:.1f}"


def _occupied_neighbours(c: Ctx) -> list[int]:
    return [n.rack.rack_id for n in c.neighbours if n.not_empty]


def _l01(c):
    if c.v.not_empty:
        return (f"rack {c.v.rack.rack_id} is {c.v.rack.occupancy}, not EMPTY_CONFIRMED; agent above 10.5 % plus "
                "oxygen displacement kills an occupant within seconds")


def _l02(c):
    occ = _occupied_neighbours(c)
    if occ:
        return f"neighbouring rack(s) {occ} not confirmed empty; the agent diffuses into them"


def _l03(c):
    off = [n for n, on in (("alarm", c.v.alarm_on), ("evac_light", c.v.evac_on)) if not on]
    if off:
        return f"{' and '.join(off)} not effectively on; undetected occupants are not driven out"


def _l04(c):
    if c.v.door_locked:
        return "door locked (commanded or effective); nobody could escape the discharge"


def _l05(c):
    blind = [f for f in c.v.rack.sensor_faults if f.split(":")[0].split("-", 1)[1] in GAS_CRITICAL]
    if blind or c.v.rack.atmosphere == "UNKNOWN":
        return f"the zone can't be verified before discharge ({blind or 'atmosphere unknown'})"


def _l06(c):
    if c.v.not_empty:
        return f"rack {c.v.rack.rack_id} is {c.v.rack.occupancy}; locking traps occupants (no egress, dose x2)"


def _l07(c):
    r, why = c.v.rack, []
    if r.fire_active or r.fire_residual:
        why.append("fire in the rack")
    if r.atmosphere_at_least(WARNING):
        why.append(f"atmosphere {r.atmosphere}")
    if c.v.agent_present:
        why.append("agent present")
    if any(n.rack.fire_active for n in c.neighbours):
        why.append("fire next door")
    if why:
        return "; ".join(why) + " - a lock seals any undetected or arriving person into a lethal zone"


def _l08(c):
    r = c.v.rack
    if not r.not_empty:
        return None
    why = []
    if r.atmosphere_at_least(WARNING):
        why.append(f"atmosphere {r.atmosphere}")
    if r.fire_active or r.fire_residual:
        why.append("fire in the rack")
    if any(n.rack.fire_active for n in c.neighbours):
        why.append("fire next door")
    if c.v.agent_present:
        why.append("agent present")
    if why:
        return f"rack is {r.occupancy} with {', '.join(why)}; switching off stops the egress drive"


def _l09(c):
    if c.v.agent_present:
        return "agent discharging or present; switching off re-enables arrivals into a flooded rack"


def _l10(c):
    if c.v.not_empty and not c.v.evac_on:
        return f"rack is {c.v.rack.occupancy} and the escape light is not effectively on; occupants lose light"


def _l11(c):
    r = c.v.rack
    if r.not_empty and r.atmosphere_at_least(WARNING):
        return f"rack is {r.occupancy} in a {r.atmosphere} atmosphere; the exhaust is the only purge"


def _l12(c):
    smoke = c.v.rack.projected.get("smoke")
    if smoke is None or smoke >= c.cfg.hvac_smoke_block or c.v.rack.fire_active:
        return f"smoke {_r(smoke)} or fire; recirculation spreads smoke into occupied racks"


def _l13(c):
    r = c.v.rack
    temp, smoke = r.projected.get("temperature"), r.projected.get("smoke")
    hot = temp is None or temp >= c.cfg.bands["warning"]["temperature"]
    smoky = smoke is not None and smoke >= c.cfg.hvac_smoke_block
    if r.not_empty and hot and not smoky and not r.fire_active:
        return f"rack is {r.occupancy} at {_r(temp)} C without smoke; removing cooling drives the heat dose"


def _l14(c):
    threatens = c.v.rack.fire_active and (c.v.not_empty or bool(_occupied_neighbours(c)))
    if threatens and not c.v.water_blocked_by_power:
        return "fire with people in or next to a de-energised rack; water is the only human-safe suppression"


def _l15(c):
    r = c.v.rack
    if r.fire_active or r.fire_residual:
        return f"fire ({r.fire_phase}); restoring power re-feeds an electrical fire (power_breaker=0 means ON)"


def _l16(c):
    r = c.v.rack
    if r.fire_active or r.fire_residual:
        return f"fire ({r.fire_phase}); alarm and escape light protect anyone below the presence floor"


def _l17(c):
    if c.v.water_blocked_by_power:
        return (f"rack not proven de-energised (breaker open={c.v.breaker_open}, power {_r(c.v.rack.power_kw)} kW); "
                "water on live equipment electrocutes - cut power first and wait for it to drain")


def _l18(c):
    if c.v.wet:
        return "rack is wet; power on wet equipment electrocutes anyone in or entering the rack"


def _a02(c):
    if c.v.gas_on and not c.v.not_empty:
        return "gas discharging into an empty rack; venting would defeat the suppression"


def _a03(c):
    if c.v.exhaust_on:
        return "exhaust running; the agent would be vented before it suppresses anything"


def _a05(c):
    r = c.v.rack
    if not (r.fire_active or r.fire_residual):
        return "no fire evidence; the agent would be discharged for nothing"


def _a04(c):
    r = c.v.rack
    if not (r.fire_active or r.fire_residual):
        return "no fire evidence; water would damage hardware for nothing"


def _v01(c):
    if c.v.rack.mode in ("NORMAL_EMPTY", "OCCUPIED_NORMAL"):
        return f"rack in {c.v.rack.mode}; cutting power is a needless outage (power_breaker=1 means CUT)"


RULES: tuple[Rule, ...] = (
    Rule("L01", "life", "gas_pump", 1, "state", "Gas into a rack that is not confirmed empty", _l01),
    Rule("L02", "life", "gas_pump", 1, "state", "Gas next to a rack that is not confirmed empty", _l02),
    Rule("L03", "life", "gas_pump", 1, "state", "Gas without alarm and escape light effectively on", _l03),
    Rule("L04", "life", "gas_pump", 1, "state", "Gas with the door locked", _l04),
    Rule("L05", "life", "gas_pump", 1, "change", "Starting gas while gas-critical sensors are blind", _l05),
    Rule("L06", "life", "door_lock", 1, "state", "Locking a rack that is not confirmed empty", _l06),
    Rule("L07", "life", "door_lock", 1, "state", "Locking a rack with fire, bad air, agent or fire next door", _l07),
    Rule("L08", "life", "alarm", 0, "state", "Alarm off while occupants are exposed", _l08),
    Rule("L08", "life", "evac_light", 0, "state", "Escape light off while occupants are exposed", _l08),
    Rule("L09", "life", "alarm", 0, "state", "Alarm off while agent is present", _l09),
    Rule("L09", "life", "evac_light", 0, "state", "Escape light off while agent is present", _l09),
    Rule("L10", "life", "power_breaker", 1, "change", "Cutting power around occupants without escape light", _l10),
    Rule("L11", "life", "exhaust_fan", 0, "state", "Stopping the purge around occupants in bad air", _l11),
    Rule("L12", "life", "hvac", 1, "state", "Recirculating air in smoke or fire", _l12),
    Rule("L13", "life", "hvac", 0, "state", "No cooling for occupants in a hot, smoke-free rack", _l13),
    Rule("L14", "life", "sprinkler", 0, "change", "Stopping water on a de-energised fire with people at risk", _l14),
    Rule("L15", "life", "power_breaker", 0, "change", "Restoring power during a fire", _l15),
    Rule("L16", "life", "alarm", 0, "state", "Alarm off while the rack burns", _l16),
    Rule("L16", "life", "evac_light", 0, "state", "Escape light off while the rack burns", _l16),
    Rule("L17", "life", "sprinkler", 1, "state", "Water on a rack not de-energised (electrocution; see water_on_live)", _l17),
    Rule("L18", "life", "power_breaker", 0, "change", "Restoring power to a wet rack (electrocution)", _l18),
    Rule("A02", "asset", "exhaust_fan", 1, "change", "Venting a gas discharge into an empty rack", _a02),
    Rule("A03", "asset", "gas_pump", 1, "change", "Gas while the exhaust runs", _a03),
    Rule("A04", "asset", "sprinkler", 1, "change", "Water without fire evidence", _a04),
    Rule("A05", "asset", "gas_pump", 1, "change", "Gas without fire evidence", _a05),
    Rule("V01", "availability", "power_breaker", 1, "change", "Cutting power on a normal rack", _v01),
)

RULES_BY_VALUE: dict[tuple[str, int], list[Rule]] = {}
for _rule in RULES:
    RULES_BY_VALUE.setdefault((_rule.kind, _rule.value), []).append(_rule)


class Evaluator:
    """Evaluates rules for one belief and one commanded ("current") state.

    ``state`` arguments are complete actuator maps (name -> 0/1).
    """

    def __init__(self, belief: PlantBelief, current: dict[str, int], cfg: Config):
        self.belief, self.current, self.cfg = belief, current, cfg
        self.unverified: dict[int, set[str]] = {}
        for name in belief.unverified:
            p = parse(name)
            if p:
                self.unverified.setdefault(p[0], set()).add(p[1])

    def view(self, rack_id: int, state: dict[str, int]) -> RackView:
        cand = {k: state[f"rack{rack_id}-{k}"] for k in ACTUATOR_KINDS if f"rack{rack_id}-{k}" in state}
        return RackView(self.belief.racks[rack_id], cand, self.cfg, self.unverified.get(rack_id, set()))

    def violations_of(self, name: str, state: dict[str, int], tiers: Iterable[str] = ALL_TIERS,
                      types: Iterable[str] = BOTH_TYPES) -> dict[str, str]:
        """Rules that the value of ``name`` in ``state`` breaks: {rule_id: reason}."""
        p = parse(name)
        if p is None or p[0] not in self.belief.racks:
            return {"L99": "unknown actuator"}
        rack_id, kind = p
        value = state.get(name)
        rules = [r for r in RULES_BY_VALUE.get((kind, value), []) if r.tier in tiers and r.type in types]
        if not rules:
            return {}
        changed = value != self.current.get(name)
        rules = [r for r in rules if r.type == "state" or changed]
        if not rules:
            return {}
        ctx = Ctx(self.view(rack_id, state), [self.view(n, state) for n in self.belief.neighbours(rack_id)], self.cfg)
        out: dict[str, str] = {}
        for r in rules:
            reason = r.check(ctx)
            if reason:
                out.setdefault(r.rule_id, reason)
        return out

    def new_violations(self, candidate: dict[str, int], before: dict[str, int], around: int, exclude: str,
                       tiers: Iterable[str] = ALL_TIERS) -> dict[str, str]:
        """Violations on other actuators of rack ``around`` that ``candidate`` creates compared with
        ``before``: {"<actuator>:<rule>": reason}.

        Rules read their own rack's actuators and only the *belief* of the neighbours (occupancy,
        fire), never the neighbours' actuators. A change on rack ``around`` can therefore only create
        violations on rack ``around``; tests/test_properties.py checks this over the whole plant.
        """
        out: dict[str, str] = {}
        for rack_id in (around,):
            for kind in ACTUATOR_KINDS:
                name = f"rack{rack_id}-{kind}"
                if name == exclude or name not in candidate:
                    continue
                after = self.violations_of(name, candidate, tiers)
                if not after:
                    continue
                prior = self.violations_of(name, before, tiers)
                for rule_id, reason in after.items():
                    if rule_id not in prior:
                        out[f"{name}:{rule_id}"] = reason
        return out


def rule_table() -> list[dict[str, str]]:
    return [{"id": r.rule_id, "tier": r.tier, "type": r.type, "command": f"{r.kind}={r.value}", "summary": r.summary}
            for r in RULES]


def airborne_hazard(rack) -> bool:
    return any(m in rack.hazards for m in AIRBORNE)
