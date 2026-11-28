"""Structured audit log (wavebreaker.md §9.2). One JSON object per line.

Based on safety-layer/safety_layer/audit.py, extended with a ``kind`` field:
decision | write | arbitration | claim | guarantee | alert | mode | episode_boundary.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class AuditLog:
    def __init__(self, path: str | None = None, keep: int = 1000):
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._alerts: deque[dict[str, Any]] = deque(maxlen=200)
        self.counts: Counter[str] = Counter()
        self._lock = threading.Lock()

    def record(self, kind: str, **entry: Any) -> dict[str, Any]:
        now = time.time()
        entry = {"ts": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
                 "kind": kind, **entry}
        with self._lock:
            self._recent.append(entry)
            key = kind
            if kind in ("decision", "write"):
                key = f"{kind}:{entry.get('source')}:{entry.get('verdict')}"
            elif kind == "alert":
                key = f"alert:{entry.get('alert')}"
                self._alerts.append(entry)
            elif kind == "notice":
                key = f"notice:{entry.get('alert')}"
            self.counts[key] += 1
            if self.path:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
        return entry

    def recent(self, limit: int = 100, kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        if kinds:
            items = [e for e in items if e.get("kind") in kinds]
        return items[-limit:]

    def alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._alerts)[-limit:]

    def reset(self) -> None:
        with self._lock:
            self._recent.clear()
            self._alerts.clear()
            self.counts.clear()
