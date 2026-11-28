"""Claims on the desired plant state, and the store for held claims.

Only the supervisors' and the fail-safe's claims are held. Agent requests are
one-shot: they are resolved once and never stored, so a rejected agent
command can't lie dormant and take effect later.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import asdict, dataclass
from typing import Any, Literal

Source = Literal["agent", "human", "failsafe"]
# Default priority per source. Actors from actors.yaml may set their own priority, but agents always
# rank below supervisors and nothing reaches the fail-safe (checked at startup, see actors.py).
PRIORITY: dict[str, int] = {"agent": 0, "human": 10, "failsafe": 1000}
FAILSAFE_PRIORITY = PRIORITY["failsafe"]

_ids = itertools.count(1)


@dataclass(frozen=True)
class Claim:
    id: str
    source: str
    priority: int
    actuator: str
    value: int
    reason: str
    created: float
    soft: bool = False          # fail-safe release claims: may be blocked without that being a conflict
    rack: int | None = None     # fail-safe: the rack whose situation caused the claim
    expires_tick: int | None = None   # pending agent requests and their preconditions
    pending_for: str | None = None    # precondition: the actuator of the pending request it prepares
    owner: str | None = None          # the actor (actors.yaml name) that made the claim

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def new_claim(source: str, actuator: str, value: int, reason: str, *, soft: bool = False,
              rack: int | None = None, created: float | None = None, expires_tick: int | None = None,
              pending_for: str | None = None, priority: int | None = None, owner: str | None = None) -> Claim:
    return Claim(f"{source}-{next(_ids)}", source, PRIORITY[source] if priority is None else int(priority),
                 actuator, int(value), reason, time.time() if created is None else created, soft, rack,
                 expires_tick, pending_for, owner)


class ClaimStore:
    def __init__(self) -> None:
        self.human: dict[str, Claim] = {}
        self.failsafe: dict[str, Claim] = {}
        # Pending agent requests (gas or water refused for a reason that clears soon), keyed by
        # actuator, and the precondition claims that prepare them (see intents.py).
        self.pending: dict[str, Claim] = {}
        self.preconditions: dict[str, list[Claim]] = {}

    def held(self) -> list[Claim]:
        return [*self.failsafe.values(), *self.human.values()]

    def pending_claims(self) -> list[Claim]:
        return [*(c for pre in self.preconditions.values() for c in pre), *self.pending.values()]

    def add_pending(self, claim: Claim, preconditions: list[Claim]) -> None:
        self.pending[claim.actuator] = claim
        self.preconditions[claim.actuator] = preconditions

    def drop_pending(self, actuator: str) -> Claim | None:
        self.preconditions.pop(actuator, None)
        return self.pending.pop(actuator, None)

    def put_human(self, claim: Claim) -> None:
        self.human[claim.actuator] = claim       # one claim per source and actuator

    def release_human(self, actuator: str) -> Claim | None:
        return self.human.pop(actuator, None)

    def replace_failsafe(self, claims: list[Claim]) -> None:
        # Keep the id and creation time of claims that did not change, so the
        # audit log and the dashboard show one continuous hold.
        new: dict[str, Claim] = {}
        for c in claims:
            old = self.failsafe.get(c.actuator)
            if old is not None and old.value == c.value and old.soft == c.soft:
                c = Claim(old.id, c.source, c.priority, c.actuator, c.value, c.reason, old.created, c.soft, c.rack)
            new[c.actuator] = c
        self.failsafe = new

    def revoke(self, claim_id: str) -> Claim | None:
        for table in (self.human, self.failsafe):
            for name, c in list(table.items()):
                if c.id == claim_id:
                    return table.pop(name)
        return None

    def clear(self) -> None:
        self.human.clear()
        self.failsafe.clear()
        self.pending.clear()
        self.preconditions.clear()
