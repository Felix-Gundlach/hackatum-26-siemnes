"""Command hierarchy: per-actuator claim table and arbitration (wavebreaker.md §6)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

from .types import Claim, Verdict


@dataclass
class Resolution:
    actuator: str
    winner: Claim | None
    removed: list[tuple[Claim, str]] = field(default_factory=list)   # (claim, why) dropped/rejected
    blocked: list[Claim] = field(default_factory=list)                 # gate-blocked claims above the winner

    @property
    def value(self) -> int | None:
        return self.winner.value if self.winner else None


class ClaimTable:
    def __init__(self) -> None:
        self._by_actuator: dict[str, dict[tuple[str, str], Claim]] = {}

    # -- access -----------------------------------------------------------
    def get(self, actuator: str, key: tuple[str, str]) -> Claim | None:
        return self._by_actuator.get(actuator, {}).get(key)

    def for_actuator(self, actuator: str) -> list[Claim]:
        return list(self._by_actuator.get(actuator, {}).values())

    def actuators(self) -> list[str]:
        return [a for a, claims in self._by_actuator.items() if claims]

    def all(self) -> Iterator[Claim]:
        for claims in list(self._by_actuator.values()):
            yield from list(claims.values())

    def by_source_kind(self, kind: str) -> list[Claim]:
        return [c for c in self.all() if c.source.kind == kind]

    # -- mutation -----------------------------------------------------------
    def upsert(self, claim: Claim) -> Claim | None:
        """Insert, replacing the claim with the same key. Returns the replaced claim."""
        slot = self._by_actuator.setdefault(claim.actuator, {})
        old = slot.get(claim.key)
        slot[claim.key] = claim
        return old

    def remove(self, claim: Claim) -> bool:
        slot = self._by_actuator.get(claim.actuator, {})
        if slot.get(claim.key) is claim:
            del slot[claim.key]
            if not slot:
                self._by_actuator.pop(claim.actuator, None)
            return True
        return False

    def remove_where(self, pred: Callable[[Claim], bool]) -> list[Claim]:
        gone = [c for c in self.all() if pred(c)]
        for c in gone:
            self.remove(c)
        return gone

    def expire(self, now: float | None = None) -> list[Claim]:
        now = time.monotonic() if now is None else now
        return self.remove_where(lambda c: c.expires is not None and c.expires <= now)

    def clear(self) -> None:
        self._by_actuator.clear()

    def stack(self, actuator: str, now: float | None = None) -> list[dict]:
        now = time.monotonic() if now is None else now
        return [c.to_dict(now) for c in sort_claims(self.for_actuator(actuator))]


def sort_claims(claims: Iterable[Claim]) -> list[Claim]:
    """Strongest first: priority, then newest first."""
    return sorted(claims, key=lambda c: (int(c.priority), -c.created))


def _on_blocked(c: Claim) -> str | None:
    """What happens to a claim the gate blocks. Returns a removal reason or None (kept pending)."""
    kind = c.source.kind
    if kind in ("nokill", "killswitch"):
        return None
    if kind == "operator":
        return "rejected: hazardous value blocked by the gate" if c.hazardous else None
    return "rejected: blocked by the gate"           # agent, restore


def _on_superseded(c: Claim) -> str | None:
    """What happens to a claim a stronger claim overrides with another value."""
    kind = c.source.kind
    if kind == "restore":
        return "dropped: restore superseded"
    if kind in ("agent", "operator") and c.hazardous:
        return "dropped: hazardous value displaced (no re-arming)"
    return None


def arbitrate(table: ClaimTable, actuator: str, check: Callable[[Claim], Verdict],
              now: float | None = None) -> Resolution:
    """Pick the strongest claim the gate permits (wavebreaker.md §6.3).

    Claims above the winner that the gate blocks stay pending or are
    rejected (§6.1); claims below it with another value are superseded or
    dropped; claims below it with the same value agree.
    """
    now = time.monotonic() if now is None else now
    res = Resolution(actuator, None)
    for c in sort_claims(table.for_actuator(actuator)):
        if c.expires is not None and c.expires <= now:
            table.remove(c)
            res.removed.append((c, "expired"))
            continue
        if res.winner is None:
            verdict = check(c)
            c.last_verdict = verdict
            if verdict.allowed:
                c.state = "winning"
                res.winner = c
                continue
            res.blocked.append(c)
            why = _on_blocked(c)
            if why:
                table.remove(c)
                res.removed.append((c, why))
            else:
                c.state = "pending"
            continue
        if c.value == res.winner.value:
            c.state = "agrees"
            continue
        why = _on_superseded(c)
        if why:
            table.remove(c)
            res.removed.append((c, why))
        else:
            c.state = "superseded"
    return res
