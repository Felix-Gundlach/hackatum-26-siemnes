"""The gate: judges one actuator value against the belief (wavebreaker.md §5.1)."""

from __future__ import annotations

import logging
import time
from typing import Iterable, Mapping

from ..model.belief import Belief, PlantMode
from ..types import SAFE_DIRECTION, Verdict, parse_actuator
from .rules import ASSET_REPAIRS, RULES_BY_COMMAND, TIER_ORDER, Rule, RuleContext

log = logging.getLogger("wavebreaker.gate")

BLIND_MODES = (PlantMode.STARTING, PlantMode.DEGRADED)


def coerce_value(value) -> int | None:
    """The controller's own coercion: float(value) must be 0 or 1. Booleans are refused."""
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric not in (0.0, 1.0):
        return None
    return int(numeric)


class Gate:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def _enforced(self, rule: Rule, ack_rules: Iterable[str]) -> bool:
        if rule.tier == "asset" and not self.cfg["enforce_asset_rules"]:
            return False
        if rule.tier == "availability" and not self.cfg["enforce_availability_rules"]:
            return False
        if rule.tier != "life" and rule.rule_id in ack_rules:
            return False
        return True

    def check(self, actuator: str, value, belief: Belief, overlay: Mapping[str, int] | None = None,
              ack_rules: Iterable[str] = (), life_only: bool = False) -> Verdict:
        """Verdict for ``actuator=value``. ``overlay`` holds the arbitrated values of the
        other actuators (pending writes included). Never raises."""
        t0 = time.monotonic()
        version = belief.version
        try:
            return self._check(actuator, value, belief, overlay or {}, frozenset(ack_rules), life_only,
                               t0, version)
        except Exception as exc:  # noqa: BLE001 - fail closed on any policy error
            log.exception("gate error for %s=%r", actuator, value)
            return Verdict(False, ("L99",), "life", f"policy error ({exc.__class__.__name__}); failing closed",
                           version, (time.monotonic() - t0) * 1000)

    def _check(self, actuator, value, belief, overlay, ack_rules, life_only, t0, version) -> Verdict:
        def done(allowed: bool, ids: tuple[str, ...], tier: str | None, reason: str) -> Verdict:
            return Verdict(allowed, ids, tier, reason, version, (time.monotonic() - t0) * 1000)

        parsed = parse_actuator(actuator)
        if parsed is None:
            return done(False, ("L99",), "life", "invalid or non-canonical actuator name")
        rack_id, kind = parsed
        requested = coerce_value(value)
        if requested is None:
            return done(False, ("L99",), "life", "value must be 0 or 1")
        if belief.plant_mode in BLIND_MODES:
            if (kind, requested) in SAFE_DIRECTION:
                return done(True, (), None, f"plant {belief.plant_mode.value}: safe-direction value")
            return done(False, ("L00",), "life",
                        f"plant {belief.plant_mode.value}: only safe-direction values pass")
        if rack_id not in belief.racks:
            return done(False, ("L99",), "life", f"unknown rack {rack_id}")

        others = {a: v for a, v in overlay.items() if a != actuator}
        rack = belief.hypothetical_rack(rack_id, others)
        ctx = RuleContext(rack, belief.neighbours(rack_id), self.cfg)
        violations: list[tuple[Rule, str]] = []
        for rule in RULES_BY_COMMAND.get((kind, requested), ()):
            if life_only and rule.tier != "life":
                continue
            if not self._enforced(rule, ack_rules):
                continue
            why = rule.check(ctx)
            if why:
                violations.append((rule, why))
        if violations:
            ids = tuple(dict.fromkeys(r.rule_id for r, _ in violations))
            tier = min((r.tier for r, _ in violations), key=TIER_ORDER.__getitem__)
            reason = " | ".join(f"{r.rule_id}: {why}" for r, why in violations)
            return done(False, ids, tier, reason)
        return done(True, (), None, f"ok ({rack.mode.value})")

    def state_violations(self, belief: Belief, current: Mapping[str, int],
                         overlay: Mapping[str, int] | None = None) -> list[tuple[str, int, Rule, str]]:
        """Life rules with scope 'state' that the *current* values violate (wavebreaker.md §5.3),
        plus the state-scope asset rules in ASSET_REPAIRS (A08: water on a rack whose power came back)."""
        out: list[tuple[str, int, Rule, str]] = []
        if not belief.racks:
            return out
        overlay = overlay or {}
        cache: dict[int, RuleContext] = {}
        for actuator, value in sorted(current.items()):
            parsed = parse_actuator(actuator)
            if parsed is None or value is None:
                continue
            rack_id, kind = parsed
            if rack_id not in belief.racks:
                continue
            ctx = cache.get(rack_id)
            if ctx is None:
                try:
                    rack = belief.hypothetical_rack(rack_id, overlay)
                    ctx = RuleContext(rack, belief.neighbours(rack_id), self.cfg)
                except Exception:  # noqa: BLE001
                    log.exception("hypothetical rack %s failed", rack_id)
                    continue
                cache[rack_id] = ctx
            for rule in RULES_BY_COMMAND.get((kind, int(value)), ()):
                if rule.scope != "state":
                    continue
                if rule.tier != "life" and (rule.rule_id not in ASSET_REPAIRS or not self._enforced(rule, ())):
                    continue
                try:
                    why = rule.check(ctx)
                except Exception:  # noqa: BLE001
                    # Fail closed means *blocking* (check() returns L99). A repair is an action,
                    # so a broken rule must not trigger one; log it and move on.
                    log.exception("rule %s failed during the state re-check", rule.rule_id)
                    why = None
                if why:
                    out.append((actuator, int(value), rule, why))
        return out
