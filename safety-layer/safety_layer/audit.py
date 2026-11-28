"""Structured decision log: every approval, block and supervisor action.

Each line of the JSONL file is one decision, so a run can be reconstructed
afterwards ("why was this command blocked at tick 42?").
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any


class AuditLog:
    def __init__(self, path: str | None = None, keep: int = 500):
        self._path = Path(path) if path else None
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self.counts: Counter[str] = Counter()
        self._lock = threading.Lock()

    def record(self, **entry: Any) -> dict[str, Any]:
        entry = {"ts": round(time.time(), 3), **entry}
        with self._lock:
            self._recent.append(entry)
            self.counts[f"{entry.get('source')}:{entry.get('verdict')}"] += 1
            if self._path:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
        return entry

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)[-limit:]

    def reset(self) -> None:
        with self._lock:
            self._recent.clear()
            self.counts.clear()
