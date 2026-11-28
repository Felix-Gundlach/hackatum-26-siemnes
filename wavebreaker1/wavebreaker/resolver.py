"""The resolver: one pure function from (claims, belief, commanded state) to a target state.

Claims are decided from the highest to the lowest priority. A claim is
accepted if

1. **own**  - its actuator's value breaks no rule in the candidate state, and
2. **side** - it creates no *new* violation on any other actuator.

After the claims, a **repair** step flips every unclaimed actuator whose own
value breaks a life ``state`` rule, provided the flipped value is legal and
creates nothing new. Actuators are binary, so flipping is the only fix.

The same inputs always give the same result (``replay.py`` relies on that).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .claims import Claim
from .config import SAFE_DIRECTION, Config
from .model.belief import PlantBelief
from .rules import ALL_TIERS, LIFE, Evaluator, parse

ACCEPTED, OVERRIDDEN, BLOCKED, REPAIRED = "accepted", "overridden", "blocked", "repaired"
CRITICAL_VALUES = {("gas_pump", 1), ("door_lock", 1)}


def tiers_for(source: str) -> frozenset[str]:
    return LIFE if source == "failsafe" else ALL_TIERS


@dataclass
class Verdict:
    claim_id: str
    source: str
    actuator: str
    value: int
    outcome: str
    rules: list[str] = field(default_factory=list)
    reason: str = ""
    by: str | None = None          # overridden: the winning claim's source
    soft: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Resolution:
    target: dict[str, int]
    verdicts: list[Verdict]
    winners: dict[str, Claim]       # actuator -> accepted claim
    degraded: bool = False

    def verdict_for(self, claim_id: str) -> Verdict | None:
        return next((v for v in self.verdicts if v.claim_id == claim_id), None)

    def changes(self, current: dict[str, int]) -> dict[str, int]:
        return {n: v for n, v in self.target.items() if current.get(n) != v}


def _summarise(violations: dict[str, str]) -> tuple[list[str], str]:
    rules = sorted({k.split(":")[-1] for k in violations})
    return rules, "; ".join(f"{k}: {v}" for k, v in violations.items())


def resolve(claims: list[Claim], belief: PlantBelief | None, current: dict[str, int], cfg: Config,
            now: float, repair: bool = True) -> Resolution:
    target = dict(current)
    verdicts: list[Verdict] = []
    winners: dict[str, Claim] = {}
    age = belief.age(now) if belief is not None else float("inf")
    blind = belief is None or age > cfg.max_snapshot_age_s
    ev = Evaluator(belief, current, cfg) if belief is not None else None

    for c in sorted(claims, key=lambda c: (-c.priority, c.created, c.id)):
        def verdict(outcome: str, rules: list[str] | None = None, reason: str = "", by: str | None = None) -> None:
            verdicts.append(Verdict(c.id, c.source, c.actuator, c.value, outcome, rules or [], reason, by, c.soft))

        parsed = parse(c.actuator)
        if parsed is None or c.value not in (0, 1) or (belief is not None and parsed[0] not in belief.racks):
            verdict(BLOCKED, ["L99"], "unknown actuator, unknown rack or a value other than 0 or 1")
            continue
        kind = parsed[1]
        if c.actuator in winners:
            w = winners[c.actuator]
            if w.value == c.value:   # asks for what a higher claim already holds: nothing to decide
                verdict(ACCEPTED, reason=f"already held by the {w.source}", by=w.source)
            else:
                who = f"{w.source} ({w.owner})" if w.owner else w.source
                verdict(OVERRIDDEN, ["ARB-01"], f"held by the {who}: {w.reason}", by=w.source)
            continue
        safe_direction = (kind, c.value) in SAFE_DIRECTION
        if blind and not safe_direction:
            verdict(BLOCKED, ["L00"], "no fresh plant observation; only safe-direction commands pass")
            continue
        if (kind, c.value) in CRITICAL_VALUES and age > cfg.critical_max_age_s:
            verdict(BLOCKED, ["L00"], f"{kind}={c.value} needs a snapshot younger than {cfg.critical_max_age_s} s")
            continue
        if blind:  # safe direction while blind: accept without rule checks
            target[c.actuator] = c.value
            winners[c.actuator] = c
            verdict(ACCEPTED, reason="safe direction while blind")
            continue
        try:
            candidate = {**target, c.actuator: c.value}
            tiers = tiers_for(c.source)
            own = ev.violations_of(c.actuator, candidate, tiers)
            side = ev.new_violations(candidate, target, parsed[0], c.actuator, tiers)
        except Exception as exc:  # noqa: BLE001 - fail closed
            if safe_direction:
                target[c.actuator] = c.value
                winners[c.actuator] = c
                verdict(ACCEPTED, reason=f"safe direction despite policy error {exc.__class__.__name__}")
            else:
                verdict(BLOCKED, ["L99"], f"policy error {exc.__class__.__name__}: {exc}; failing closed")
            continue
        if own or side:
            rules, reason = _summarise({**own, **side})
            verdict(BLOCKED, rules, reason)
            continue
        target, winners[c.actuator] = candidate, c
        verdict(ACCEPTED, reason="no rule objects")

    if repair and not blind and ev is not None:
        for name in sorted(target):
            if name in winners or parse(name) is None:
                continue
            try:
                bad = ev.violations_of(name, target, LIFE, types={"state"})
                if not bad:
                    continue
                flipped = {**target, name: 1 - target[name]}
                if ev.violations_of(name, flipped, LIFE):
                    continue
                if ev.new_violations(flipped, target, parse(name)[0], name, LIFE):
                    continue
            except Exception:  # noqa: BLE001 - repair is best effort; the rules still guard every claim
                continue
            target = flipped
            rules, reason = _summarise(bad)
            verdicts.append(Verdict(f"repair-{name}", "repair", name, flipped[name], REPAIRED, rules, reason))

    return Resolution(target, verdicts, winners, blind)


def would_accept(source: str, actuator: str, value: int, resolution: Resolution, belief: PlantBelief | None,
                 current: dict[str, int], cfg: Config, now: float) -> tuple[bool, list[str]]:
    """Would a one-shot claim be accepted against an existing resolution? (for the agent view)"""
    if actuator in resolution.winners and resolution.winners[actuator].value != value:
        return False, ["ARB-01"]
    if resolution.target.get(actuator) == value:
        return True, []
    if belief is None or resolution.degraded:
        parsed = parse(actuator)
        ok = parsed is not None and (parsed[1], value) in SAFE_DIRECTION
        return ok, [] if ok else ["L00"]
    ev = Evaluator(belief, current, cfg)
    candidate = {**resolution.target, actuator: value}
    tiers = tiers_for(source)
    own = ev.violations_of(actuator, candidate, tiers)
    side = ev.new_violations(candidate, resolution.target, parse(actuator)[0], actuator, tiers)
    rules, _ = _summarise({**own, **side})
    return not rules, rules
