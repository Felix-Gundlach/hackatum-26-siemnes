"""Killswitch: a trusted override that bypasses the fail-safe, the resolver and the rules.

While engaged, agent and human commands are rejected (KILL-01) and the
fail-safe and repair pause. Killswitch commands go straight to the Actuator
Guarantee. The Observer, the model, the audit log and the dashboard keep running.
No watchdog: this is a prototype (ROADMAP.md section 10).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

PRESETS: dict[str, list[tuple[str, int]]] = {
    # Everything that can only help people, in every rack.
    "safe_state": [("gas_pump", 0), ("door_lock", 0), ("alarm", 1), ("evac_light", 1)],
}


@dataclass
class Killswitch:
    engaged: bool = False
    since: float | None = None
    reason: str = ""
    commands: list[dict[str, Any]] = field(default_factory=list)

    def engage(self, reason: str) -> None:
        self.engaged, self.since, self.reason, self.commands = True, time.time(), reason, []

    def release(self) -> None:
        self.engaged, self.since, self.reason = False, None, ""

    def to_dict(self) -> dict[str, Any]:
        return {"engaged": self.engaged, "since": self.since, "reason": self.reason, "commands": self.commands[-20:]}
