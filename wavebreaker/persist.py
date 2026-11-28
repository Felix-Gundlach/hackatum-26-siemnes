"""Persist kill switches and operator holds across restarts (wavebreaker.md §7.4)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .types import Claim, Source


class Persist:
    def __init__(self, state_dir: str | os.PathLike[str]):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "claims.json"

    def save(self, killswitches: dict[str, dict[str, Any]], claims: list[Claim]) -> None:
        now_mono, now_wall = time.monotonic(), time.time()
        data = {
            "saved_at": now_wall,
            "killswitches": killswitches,
            "claims": [{
                "actuator": c.actuator, "value": c.value, "source": c.source.name, "kind": c.source.kind,
                "origin": c.origin, "reason": c.reason, "ack_rules": sorted(c.ack_rules),
                "expires_wall": None if c.expires is None else now_wall + (c.expires - now_mono),
            } for c in claims if c.source.kind in ("killswitch", "operator")],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def load(self) -> tuple[dict[str, dict[str, Any]], list[Claim]]:
        if not self.path.exists():
            return {}, []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, []
        now_mono, now_wall = time.monotonic(), time.time()
        claims = []
        for d in data.get("claims", []):
            exp = d.get("expires_wall")
            if exp is not None and exp <= now_wall:
                continue
            claims.append(Claim(
                actuator=d["actuator"], value=int(d["value"]), source=Source(d["source"], d["kind"]),
                created=now_mono, expires=None if exp is None else now_mono + (exp - now_wall),
                reason=d.get("reason", "restored after restart"), origin=d.get("origin", "hold"),
                ack_rules=frozenset(d.get("ack_rules", []))))
        return dict(data.get("killswitches", {})), claims
