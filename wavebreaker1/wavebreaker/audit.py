"""Structured audit log: one JSON line per request, resolve, send, verify and killswitch event.

Beliefs are written to a separate ``<audit>.beliefs.jsonl`` (one per snapshot)
so that every ``resolve`` line can be replayed exactly (see ``replay.py``).
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any


class AuditLog:
    def __init__(self, path: str | None = None, keep: int = 400, beliefs: bool = True):
        self.path = Path(path) if path else None
        self.belief_path = self.path.with_suffix(".beliefs.jsonl") if (self.path and beliefs) else None
        self.recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self.counts: Counter[str] = Counter()
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, **entry: Any) -> dict[str, Any]:
        entry = {"ts": round(time.time(), 3), **entry}
        with self._lock:
            self.recent.append(entry)
            key = entry.get("kind", "?")
            if key == "resolve":
                for v in entry.get("verdicts", []):
                    self.counts[f"{v['source']}:{v['outcome']}"] += 1
            else:
                self.counts[key] += 1
            if self.path:
                with self.path.open("a") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
        return entry

    def belief(self, belief_dict: dict[str, Any]) -> None:
        if not self.belief_path:
            return
        with self._lock, self.belief_path.open("a") as fh:
            fh.write(json.dumps(belief_dict, default=str) + "\n")

    def tail(self, limit: int = 100, kinds: set[str] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [e for e in self.recent if not kinds or e.get("kind") in kinds]
        return items[-limit:]

    def reset_counts(self) -> None:
        with self._lock:
            self.counts.clear()
