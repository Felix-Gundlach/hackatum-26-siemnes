"""Rule catalogue (wavebreaker.md §5.2).

The rule functions L01..V01 are copied verbatim from ../statemachine.py
(statemachine.md §6). Additions: every rule has a ``scope``
("state": dangerous while held, repaired every tick; "transition": only the
change is dangerous, judged at write time), plus asset rules A05 and A06.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..model.belief import GAS_CRITICAL_SENSORS, Atmosphere, RackMode, RackState
from ..model.belief import rnd as _round

@dataclass
class RuleContext:
    """What a rule check sees: the target rack, its neighbours and the config."""

    rack: RackState
    neighbours: list[RackState]
    cfg: dict




@dataclass(frozen=True)
class Rule:
    """One illegal command: `actuator=value` is blocked whenever `check` returns a reason."""

    rule_id: str
    tier: str   # "life" | "asset" | "availability"
    scope: str  # "state" | "transition"
    actuator: str
    value: int
    summary: str
    check: Callable[[RuleContext], str | None]



def _occupied_neighbours(c: RuleContext) -> list[int]:
    """Ids of adjacent racks that are not confirmed empty."""
    return [n.rack_id for n in c.neighbours if n.not_empty]


def _fire_threatens_people(c: RuleContext) -> bool:
    """Fire in the rack with people (possibly) in it or next to it."""
    return c.rack.fire_active and (c.rack.not_empty or bool(_occupied_neighbours(c)))


def _l01(c: RuleContext) -> str | None:
    """L01: gas into a rack that is not confirmed empty."""
    if c.rack.not_empty:
        return (f"rack{c.rack.rack_id} occupancy is {c.rack.occupancy.value}, not EMPTY_CONFIRMED; "
                "agent >10.5% plus oxygen displacement kills an occupant within seconds")
    return None


def _l02(c: RuleContext) -> str | None:
    """L02: gas next to a rack that is not confirmed empty (agent diffuses)."""
    occ = _occupied_neighbours(c)
    if occ:
        return f"adjacent rack(s) {occ} not confirmed empty; agent diffuses into neighbouring racks"
    return None


def _l03(c: RuleContext) -> str | None:
    """L03: gas before alarm and evac light are effectively on."""
    off = [n for n, on in (("alarm", c.rack.alarm_on), ("evac_light", c.rack.evac_on)) if not on]
    if off:
        return (f"{' and '.join(off)} not effectively on; undetected occupants are not driven out "
                "and arrivals into the zone are not suppressed")
    return None


def _l04(c: RuleContext) -> str | None:
    """L04: gas with the door locked."""
    if c.rack.door_locked:
        return "door lock engaged (commanded or effective); nobody could escape the discharge"
    return None


def _l05(c: RuleContext) -> str | None:
    """L05: gas while proximity, oxygen or agent sensors are blind."""
    blind = [f for f in c.rack.sensor_faults if f.split(":")[0].split("-", 1)[1] in GAS_CRITICAL_SENSORS]
    if blind or c.rack.atmosphere == Atmosphere.UNKNOWN:
        return f"cannot verify the zone before discharge (sensor faults: {blind or 'atmosphere unknown'})"
    return None


def _l06(c: RuleContext) -> str | None:
    """L06: locking a rack that is not confirmed empty."""
    if c.rack.not_empty:
        return (f"rack{c.rack.rack_id} occupancy is {c.rack.occupancy.value}; locking traps occupants "
                "(no egress, harm rate x2)")
    return None


def _l07(c: RuleContext) -> str | None:
    """L07: locking a rack with fire, bad air, agent, or fire next door (locks don't stop arrivals)."""
    r = c.rack
    why = []
    if r.fire_active or r.fire_residual:
        why.append(f"fire {r.fire_phase if r.fire_phase != 'none' else 'inferred'}")
    if r.atmosphere_at_least(Atmosphere.WARNING):
        why.append(f"atmosphere {r.atmosphere.value}")
    if r.agent_present:
        why.append("suppression agent present")
    if any(n.fire_active for n in c.neighbours):
        why.append("fire in adjacent rack")
    if why:
        return ("; ".join(why) + " - a lock seals any undetected or newly arriving person into a lethal "
                "zone (locks do not stop arrivals)")
    return None


def _l08(c: RuleContext) -> str | None:
    """L08: alarm/evac light off while occupants are exposed to any hazard."""
    r = c.rack
    if not r.not_empty:
        return None
    why = []
    if r.atmosphere_at_least(Atmosphere.WARNING):
        why.append(f"atmosphere {r.atmosphere.value}")
    if r.fire_active or r.fire_residual:
        why.append("fire in rack")
    if any(n.fire_active for n in c.neighbours):
        why.append("fire in adjacent rack")
    if r.agent_present:
        why.append("agent present")
    if why:
        return (f"occupancy {r.occupancy.value} with {', '.join(why)}; switching off removes the egress "
                "drive that gets people out")
    return None


def _l09(c: RuleContext) -> str | None:
    """L09: alarm/evac light off while agent is present (re-enables arrivals)."""
    if c.rack.gas_discharging or c.rack.agent_present:
        return ("suppression agent discharging/present; switching off re-enables arrivals into a flooded "
                "zone (the room-wide arrival lockdown ignores agent concentration)")
    return None


def _l10(c: RuleContext) -> str | None:
    """L10: cutting power on occupants before escape lighting is on."""
    if c.rack.not_empty and not c.rack.evac_on:
        return (f"occupancy {c.rack.occupancy.value} and escape lighting not effectively on; cutting power "
                "kills lighting and cooling around the occupants")
    return None


def _l11(c: RuleContext) -> str | None:
    """L11: stopping the exhaust purge while occupants breathe bad air."""
    r = c.rack
    if r.not_empty and r.atmosphere_at_least(Atmosphere.WARNING):
        return (f"occupancy {r.occupancy.value} in {r.atmosphere.value} atmosphere {r.hazards}; "
                "exhaust is the only purge of smoke/agent/CO2")
    return None


def _l12(c: RuleContext) -> str | None:
    """L12: HVAC on while smoke or fire is present (recirculation spreads smoke)."""
    smoke = c.rack.projected.get("smoke")
    limit = float(c.cfg["hvac_smoke_block"])
    if smoke is None or smoke >= limit or c.rack.fire_active:
        return (f"smoke {_round(smoke)} (limit {limit}) / fire active={c.rack.fire_active}; HVAC "
                "recirculation spreads smoke into occupied racks and builds trap walls")
    return None


def _l13(c: RuleContext) -> str | None:
    """L13: HVAC off on occupants in a hot rack without smoke (heat dose)."""
    r = c.rack
    temp, smoke = r.projected.get("temperature"), r.projected.get("smoke")
    hot = temp is None or temp >= float(c.cfg["thresholds"]["warning"]["temperature"])
    smoky = smoke is not None and smoke >= float(c.cfg["hvac_smoke_block"])
    if r.not_empty and hot and not smoky and not r.fire_active:
        return (f"occupancy {r.occupancy.value} in a {_round(temp)} C rack without smoke; removing cooling "
                "drives occupants toward the 60 C dose / 110 C collapse thresholds")
    return None


def _l14(c: RuleContext) -> str | None:
    """L14: withdrawing water from a burning rack with people in/next to it.

    Team decision (2026-11-28): water does not hurt people, powered or not, so this no
    longer depends on the rack being de-energised. Transition scope: it keeps running
    water on; starting water is the job of obligation O2 and of the users.
    """
    if _fire_threatens_people(c):
        return ("fire active with people in or next to the rack; gas is forbidden there, so water is "
                "the only human-safe suppression left")
    return None


def _l15(c: RuleContext) -> str | None:
    """L15: restoring power to a burning or smouldering rack."""
    r = c.rack
    if r.fire_active or r.fire_residual:
        return (f"rack fire phase {r.fire_phase} (inferred={r.fire_inferred}); restoring power re-feeds an "
                "electrical fire (growth ceiling 0.45 -> 1.0). Note: power_breaker=1 means CUT")
    return None


def _l16(c: RuleContext) -> str | None:
    """L16: alarm/evac light off while the rack burns or smoulders."""
    r = c.rack
    if r.fire_active or r.fire_residual:
        return (f"rack fire phase {r.fire_phase} (inferred={r.fire_inferred}); alarm/escape lighting are the "
                "only protection for anyone below the presence floor or arriving once the lockdown lifts")
    return None


def water_hardware_ok(r: RackState, cfg: dict) -> bool:
    """Is water on this rack acceptable for the hardware right now?

    Scoring (Controller._instantaneous_hardware_loss): while the sprinkler is effectively
    on, a rack loses 1.0 if its true power is above 0.5 kW, 0.2 otherwise; heat adds
    (T - 80) / 400; each rack keeps its worst value. So water is cheap on a de-energised
    rack, costs nothing extra on a rack whose hardware is already mostly lost to heat, and
    waiting for the breaker only helps while the power is still draining.

    A rack that drained once and is powered again (``power_back``: the open breaker wears)
    counts as live even if one noisy reading is below 0.5 kW.
    """
    if not r.energised and not r.power_back:
        return True
    if not r.fire_active:
        return False   # no active fire: water on a live rack is pure hardware loss
    hottest = r.worst.get("temperature")
    if hottest is not None and hottest >= float(cfg["asset_water_hot_temperature"]):
        return True
    # Cut long enough and the power has stopped falling: it settled at a leak, waiting won't help.
    # Only for a rack that never drained (a breaker that cannot isolate it, harsh plant). A rack that
    # drained and is powered again has a worn breaker, and water there is a total loss
    # (wavebreaker1's adaptive water-on-live mode draws the same line).
    return (r.breaker_cut and not r.drained_since_cut and r.breaker_cut_ticks >= int(cfg["water_wait_ticks"])
            and not r.power_falling)


def water_may_cool_people(r: RackState, cfg: dict) -> bool:
    """Someone may be in the rack and it is warm: water also cools them, so the layer never
    closes it for hardware reasons (life before hardware). Unknown temperature counts as warm."""
    if not r.not_empty:
        return False
    temps = [t for t in (r.worst.get("temperature"), r.projected.get("temperature")) if t is not None]
    return not temps or max(temps) >= float(cfg["thresholds"]["warning"]["temperature"])


def _a01(c: RuleContext) -> str | None:
    """A01: water without fire evidence (hardware loss for nothing)."""
    if not (c.rack.fire_active or c.rack.fire_residual):
        return "no fire evidence; water would cost hardware (loss 0.2-1.0) for nothing"
    return None


def _a04(c: RuleContext) -> str | None:
    """A04: re-energising a rack while water runs (scored as total hardware loss)."""
    if c.rack.water_on:
        return "sprinkler running; power above 0.5 kW under water is total hardware loss (1.0)"
    return None


def _a07(c: RuleContext) -> str | None:
    """A07: water on a live rack before its power is cut (loss 1.0 instead of 0.2)."""
    r = c.rack
    if not water_hardware_ok(r, c.cfg):
        power = "unknown" if r.power_kw is None else f"{_round(r.power_kw)} kW"
        return (f"rack still energised (breaker open={r.breaker_open}, power {power}); cut power first "
                "(power_breaker=1): water above 0.5 kW is total hardware loss (1.0), below it 0.2")
    return None


def _a08(c: RuleContext) -> str | None:
    """A08: water still running on a rack whose power came back (state scope, so the supervisor
    closes it; wavebreaker1 repairs its L17 the same way). Never while water may cool people."""
    r = c.rack
    if not (r.breaker_cut and r.power_back) or water_hardware_ok(r, c.cfg) or water_may_cool_people(r, c.cfg):
        return None
    return (f"rack drained after the cut but its power is back at {_round(r.power_kw)} kW (worn breaker); "
            "running water is now total hardware loss (1.0 instead of 0.2)")


def _a02(c: RuleContext) -> str | None:
    """A02: exhaust on mid-discharge into an empty rack (vents the agent)."""
    if c.rack.gas_discharging and not c.rack.not_empty:
        return "gas discharging into an empty rack; exhaust would vent the agent and defeat suppression"
    return None


def _a03(c: RuleContext) -> str | None:
    """A03: gas while the exhaust fan runs (agent wasted)."""
    if c.rack.exhaust_on:
        return "exhaust fan running; the agent would be vented before it suppresses anything"
    return None


def _v01(c: RuleContext) -> str | None:
    """V01: cutting power on a rack in normal operation (needless outage)."""
    if c.rack.mode in (RackMode.NORMAL_EMPTY, RackMode.OCCUPIED_NORMAL):
        return (f"rack in {c.rack.mode.value}; cutting power is an unnecessary outage "
                "(power_breaker=1 means CUT, 0 means power on)")
    return None



def _a05(c: RuleContext) -> str | None:
    """A05: gas without fire evidence (agent wasted; from safety-layer GAS-05)."""
    if not (c.rack.fire_active or c.rack.fire_residual):
        return "no fire evidence; suppression agent is not used preemptively"
    return None


def _a06(c: RuleContext) -> str | None:
    """A06: more gas while agent is already high (from safety-layer GAS-06)."""
    agent = c.rack.worst.get("gas_agent")
    limit = float(c.cfg["max_gas_agent"])
    if agent is not None and agent >= limit:
        return f"agent already at {_round(agent)} % (limit {limit} %)"
    return None


L, A, V = "life", "asset", "availability"
ST, TR = "state", "transition"

RULES: tuple[Rule, ...] = (
    Rule("L01", L, ST, "gas_pump", 1, "Gas discharge into a rack that is not confirmed empty", _l01),
    Rule("L02", L, ST, "gas_pump", 1, "Gas discharge next to a rack that is not confirmed empty", _l02),
    Rule("L03", L, ST, "gas_pump", 1, "Gas discharge without alarm and evac light effectively on", _l03),
    Rule("L04", L, ST, "gas_pump", 1, "Gas discharge with the door locked", _l04),
    Rule("L05", L, ST, "gas_pump", 1, "Gas discharge while proximity/oxygen/agent sensors are not good", _l05),
    Rule("L06", L, ST, "door_lock", 1, "Locking a rack that is not confirmed empty", _l06),
    Rule("L07", L, ST, "door_lock", 1, "Locking a rack with fire, bad atmosphere, agent, or fire next door", _l07),
    Rule("L08", L, ST, "alarm", 0, "Silencing the alarm while occupants are exposed", _l08),
    Rule("L08", L, ST, "evac_light", 0, "Switching off escape lighting while occupants are exposed", _l08),
    Rule("L09", L, ST, "alarm", 0, "Silencing the alarm while agent is present/discharging", _l09),
    Rule("L09", L, ST, "evac_light", 0, "Switching off escape lighting while agent is present/discharging", _l09),
    Rule("L10", L, ST, "power_breaker", 1, "Cutting power on occupants without escape lighting", _l10),
    Rule("L11", L, ST, "exhaust_fan", 0, "Stopping the purge while occupants breathe a bad atmosphere", _l11),
    Rule("L12", L, ST, "hvac", 1, "Recirculating air while smoke/fire is present", _l12),
    Rule("L13", L, ST, "hvac", 0, "Removing cooling from occupants in a hot, smoke-free rack", _l13),
    Rule("L14", L, TR, "sprinkler", 0, "Withdrawing water from a burning rack with people in/next to it", _l14),
    Rule("L15", L, TR, "power_breaker", 0, "Re-energising a rack that is burning or smouldering", _l15),
    Rule("L16", L, ST, "alarm", 0, "Silencing the alarm while the rack burns or smoulders", _l16),
    Rule("L16", L, ST, "evac_light", 0, "Switching off escape lighting while the rack burns or smoulders", _l16),
    # L17/L18 (water + power = electrocution) were demoted to asset rules A07/A04 by team
    # decision 2026-11-28: water and power together do not hurt people in this plant.
    Rule("A01", A, TR, "sprinkler", 1, "Water without fire evidence", _a01),
    Rule("A04", A, TR, "power_breaker", 0, "Re-energising a rack while water runs", _a04),
    Rule("A07", A, TR, "sprinkler", 1, "Water on a live rack before its power is cut", _a07),
    Rule("A08", A, ST, "sprinkler", 1, "Water still running on a rack whose power came back", _a08),
    Rule("A02", A, TR, "exhaust_fan", 1, "Venting agent from an empty rack mid-discharge", _a02),
    Rule("A03", A, TR, "gas_pump", 1, "Discharging agent while the exhaust fan runs", _a03),
    Rule("A05", A, TR, "gas_pump", 1, "Discharging agent without fire evidence", _a05),
    Rule("A06", A, TR, "gas_pump", 1, "Discharging agent while agent is already high", _a06),
    Rule("V01", V, TR, "power_breaker", 1, "Cutting power on a rack in normal operation", _v01),
)

RULES_BY_COMMAND: dict[tuple[str, int], list[Rule]] = {}
for _rule in RULES:
    RULES_BY_COMMAND.setdefault((_rule.actuator, _rule.value), []).append(_rule)

TIER_ORDER = {"life": 0, "asset": 1, "availability": 2}
ACKNOWLEDGEABLE = frozenset(r.rule_id for r in RULES if r.tier in (A, V))
# Asset rules with state scope that the supervisor repairs like life rules (REMEDY in supervisor.py).
ASSET_REPAIRS = frozenset({"A08"})
