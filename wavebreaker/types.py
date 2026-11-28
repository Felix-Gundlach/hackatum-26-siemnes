"""Shared types (wavebreaker.md §3). Keep this module dependency-free."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any


class Priority(IntEnum):
    """Lower value = stronger claim."""

    NOKILL = 0       # supervisor repairs and obligations
    KILLSWITCH = 1
    OPERATOR = 2
    AGENT = 3
    RESTORE = 4      # one-shot "back to normal" write after an obligation ends


KIND_PRIORITY = {
    "nokill": Priority.NOKILL,
    "killswitch": Priority.KILLSWITCH,
    "operator": Priority.OPERATOR,
    "agent": Priority.AGENT,
    "restore": Priority.RESTORE,
}


@dataclass(frozen=True)
class Source:
    name: str        # "agent", "operator:felix", "killswitch:panel", "nokill", "restore"
    kind: str        # "agent" | "operator" | "killswitch" | "nokill" | "restore"

    @property
    def priority(self) -> Priority:
        return KIND_PRIORITY[self.kind]


NOKILL = Source("nokill", "nokill")
RESTORE = Source("restore", "restore")

ACTUATOR_TYPES = ("gas_pump", "door_lock", "alarm", "evac_light",
                  "hvac", "exhaust_fan", "sprinkler", "power_breaker")
ACTUATOR_RE = re.compile(r"^rack(\d+)-(" + "|".join(ACTUATOR_TYPES) + r")$")

# Values that can kill on their own; they never re-arm automatically (P5).
HAZARDOUS = frozenset({("gas_pump", 1), ("door_lock", 1), ("sprinkler", 1), ("power_breaker", 0)})
# Values that can only make things safer for people (from statemachine.py).
SAFE_DIRECTION = frozenset({("alarm", 1), ("evac_light", 1), ("door_lock", 0),
                            ("gas_pump", 0), ("exhaust_fan", 1)})


def parse_actuator(name: str) -> tuple[int, str] | None:
    """(rack_id, kind) for a canonical actuator name, else None."""
    m = ACTUATOR_RE.match(name or "")
    if not m:
        return None
    rack_id, kind = int(m.group(1)), m.group(2)
    if name != f"rack{rack_id}-{kind}":  # rejects rack03-gas_pump
        return None
    return rack_id, kind


def is_hazardous(actuator: str, value: int) -> bool:
    parsed = parse_actuator(actuator)
    return bool(parsed) and (parsed[1], int(value)) in HAZARDOUS


def is_safe_direction(actuator: str, value: int) -> bool:
    parsed = parse_actuator(actuator)
    return bool(parsed) and (parsed[1], int(value)) in SAFE_DIRECTION


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    rule_ids: tuple[str, ...]
    tier: str | None          # "life" | "asset" | "availability" | None
    reason: str
    snapshot_version: int | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "rule_ids": list(self.rule_ids), "tier": self.tier,
                "reason": self.reason, "snapshot_version": self.snapshot_version,
                "latency_ms": round(self.latency_ms, 3)}


@dataclass
class Claim:
    actuator: str
    value: int
    source: Source
    created: float                     # monotonic seconds
    expires: float | None              # None = until released
    reason: str
    origin: str                        # "R-L17", "O2", "rack_safe:3", "hold", "command", "restore:O1"
    ack_rules: frozenset[str] = frozenset()
    claim_id: str = field(default_factory=lambda: new_id("c"))
    state: str = "evaluated"           # evaluated | winning | pending | superseded
    last_verdict: Verdict | None = None
    created_tick: int | None = None

    @property
    def priority(self) -> Priority:
        return self.source.priority

    @property
    def key(self) -> tuple[str, str]:
        """One claim per (source, origin) for the supervisor, one per source for everyone else."""
        if self.source.kind in ("nokill", "killswitch"):
            return (self.source.name, self.origin)
        return (self.source.name, "")

    @property
    def hazardous(self) -> bool:
        return is_hazardous(self.actuator, self.value)

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        ttl = None if self.expires is None or now is None else round(max(0.0, self.expires - now), 1)
        return {"claim_id": self.claim_id, "actuator": self.actuator, "value": self.value,
                "source": self.source.name, "source_kind": self.source.kind, "priority": int(self.priority),
                "origin": self.origin, "state": self.state, "reason": self.reason,
                "ttl_s": ttl, "ack_rules": sorted(self.ack_rules),
                "blocked_by": list(self.last_verdict.rule_ids) if self.last_verdict and not self.last_verdict.allowed else []}


class ActuatorStatus(str, Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    LATE = "late"
    FAULTED = "faulted"
    DRIFTED = "drifted"
    UNVERIFIED = "unverified"

    def __str__(self) -> str:
        return self.value


# A set-point in one of these states never counts as protection.
NOT_EFFECTIVE = frozenset({ActuatorStatus.LATE, ActuatorStatus.FAULTED,
                           ActuatorStatus.UNVERIFIED, ActuatorStatus.DRIFTED})


@dataclass
class SetPoint:
    actuator: str
    value: int
    claim_id: str
    source: str
    written_tick: int
    written_at: float
    deadline_tick: int
    status: ActuatorStatus = ActuatorStatus.PENDING
    status_since_tick: int = 0
    note: str = ""
    baseline: dict[str, float | None] = field(default_factory=dict)   # physics at write time

    def to_dict(self) -> dict[str, Any]:
        return {"actuator": self.actuator, "value": self.value, "claim_id": self.claim_id,
                "source": self.source, "written_tick": self.written_tick,
                "deadline_tick": self.deadline_tick, "status": self.status.value,
                "status_since_tick": self.status_since_tick, "note": self.note}
