"""Pending agent requests: refused gas or water that will become legal soon.

The agent decides one rack about every 9 ticks, so it comes back to a rack only every
~90 ticks. A suppression request refused for a reason that clears by itself (rack not
yet confirmed empty, alarm not yet effective, ...) or that the layer can fix safely
(exhaust still running, power still on) would otherwise cost a whole cycle of fire.

Such a request is kept as a *pending* claim for ``pending_ticks``. The layer adds the
safe preconditions as claims of its own (exhaust off for gas; alarm, escape light, door
unlocked; power cut for water). Every tick the resolver evaluates them with exactly the
same rules as a fresh command, at the agent's priority, after all held claims. A pending
request is carried out the moment every rule allows, and dropped when it expires, when it
is refused for a reason that is not worth waiting for (for example A05: the fire is out),
or when the agent sends a command that contradicts it.
"""

from __future__ import annotations

from .claims import Claim, new_claim
from .rules import parse

SUPPRESSION = frozenset({("gas_pump", 1), ("sprinkler", 1)})

# Refusals that clear by themselves or that the preconditions fix. Anything else
# (A05/A04 no fire, L99 malformed, KILL-01, ...) is not worth waiting for.
WAITABLE = frozenset({
    "L00",     # blind for a moment
    "L01", "L02",   # rack / neighbours not confirmed empty yet
    "L03",     # alarm or escape light not yet effective
    "L04",     # door locked (repair unlocks it during a fire)
    "L05",     # gas-critical sensor briefly blind
    "L17",     # rack still powered: the power cut is a precondition
    "A03",     # exhaust running: switching it off is a precondition
    "ARB-01",  # held by the fail-safe or a human: may be released
})

PRECONDITIONS = {
    "gas_pump": (("exhaust_fan", 0), ("alarm", 1), ("evac_light", 1), ("door_lock", 0)),
    "sprinkler": (("power_breaker", 1),),
}


def worth_waiting(actuator: str, value: int, rules: list[str]) -> bool:
    parsed = parse(actuator)
    return (parsed is not None and (parsed[1], value) in SUPPRESSION and bool(rules)
            and set(rules) <= WAITABLE)


def make_pending(actuator: str, value: int, tick: int, ttl: int, now: float, priority: int | None = None,
                 owner: str | None = None) -> tuple[Claim, list[Claim]]:
    """The pending claim and its precondition claims (created just before it, so they are decided first).

    Both keep the requesting agent's priority and name.
    """
    rack_id, kind = parse(actuator)
    expires = tick + ttl
    pending = new_claim("agent", actuator, value, f"pending agent request (waits until {expires})",
                        created=now, expires_tick=expires, priority=priority, owner=owner)
    pre = [new_claim("agent", f"rack{rack_id}-{k}", v, f"precondition for pending {kind}={value}",
                     created=now - 0.001, expires_tick=expires, pending_for=actuator, priority=priority, owner=owner)
           for k, v in PRECONDITIONS.get(kind, ())]
    return pending, pre


def conflicts(actuator: str, value: int, pending: Claim, preconditions: list[Claim]) -> bool:
    """Does a new agent command contradict a pending request or one of its preconditions?"""
    if pending.actuator == actuator:
        return True   # a new command on the same actuator replaces the pending one
    return any(p.actuator == actuator and p.value != value for p in preconditions)
