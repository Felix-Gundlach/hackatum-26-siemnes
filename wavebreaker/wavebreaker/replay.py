"""Replay logged resolve calls and check that the verdicts come out identical.

    python -m wavebreaker.replay logs/audit-<ts>.jsonl            # all resolve lines
    python -m wavebreaker.replay logs/audit-<ts>.jsonl --line 42  # one line, printed in full

Needs the matching ``.beliefs.jsonl`` next to the audit file (written while
``SAFETY_BELIEF_LOG=1``, the default). The thresholds are taken from the
current configuration, so replay with the same ``SAFETY_*`` settings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .claims import Claim
from .config import Config, load_config
from .model.belief import PlantBelief
from .resolver import resolve


def load_beliefs(path: Path) -> dict[int, PlantBelief]:
    beliefs: dict[int, PlantBelief] = {}
    with path.open() as fh:
        for line in fh:
            d = json.loads(line)
            beliefs[d["snapshot_id"]] = PlantBelief.from_dict(d)
    return beliefs


def replay_entry(entry: dict[str, Any], beliefs: dict[int, PlantBelief], cfg: Config) -> tuple[bool, list, list]:
    belief = beliefs.get(entry["belief_id"]) if entry.get("belief_id") is not None else None
    claims = [Claim(**c) for c in entry["claims"]]
    res = resolve(claims, belief, entry["current"], cfg, entry["now"], repair=entry.get("repair", True))
    got = [v.to_dict() for v in res.verdicts]
    return got == entry["verdicts"], got, entry["verdicts"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("audit")
    p.add_argument("--line", type=int, help="1-based line number of one resolve entry")
    args = p.parse_args(argv)
    audit = Path(args.audit)
    beliefs = load_beliefs(audit.with_suffix(".beliefs.jsonl"))
    cfg = load_config()
    checked = mismatched = 0
    with audit.open() as fh:
        for no, line in enumerate(fh, 1):
            if args.line and no != args.line:
                continue
            entry = json.loads(line)
            if entry.get("kind") != "resolve":
                continue
            ok, got, logged = replay_entry(entry, beliefs, cfg)
            checked += 1
            if not ok:
                mismatched += 1
                print(f"line {no}: MISMATCH\n  logged: {logged}\n  replay: {got}")
            elif args.line:
                print(json.dumps({"line": no, "verdicts": got}, indent=2))
    print(f"{checked} resolve call(s) replayed, {mismatched} mismatch(es)")
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
