"""Reconciler: send only the difference between the target and the commanded state.

It makes no decisions; the resolver already did.
"""

from __future__ import annotations

from typing import Any

from .guarantee import Guarantee
from .resolver import Resolution


def reconcile(res: Resolution, current: dict[str, int], guarantee: Guarantee, tick: int | None) -> dict[str, tuple[int, Any]]:
    """Send every changed actuator; returns {actuator: (HTTP status, body)}."""
    sent: dict[str, tuple[int, Any]] = {}
    for name, value in sorted(res.changes(current).items()):
        winner = res.winners.get(name)
        source = winner.source if winner else "repair"
        reason = winner.reason if winner else next(
            (v.reason for v in res.verdicts if v.actuator == name and v.outcome == "repaired"), "")
        sent[name] = guarantee.send(name, value, source, tick, reason)
    return sent
