"""Summarise harness results folders into one markdown table.

    .venv/bin/python -m harness.summarize harness/results/final-realistic harness/results/realistic ...
"""

from __future__ import annotations

import csv
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def load(folder: Path) -> list[dict]:
    with (folder / "results.csv").open() as fh:
        return list(csv.DictReader(fh))


def avoidable(r: dict) -> int:
    fatal = len(r["fatal_racks"].split()) if r["fatal_racks"] else 0
    return max(0, fatal - int(r["dead_at_tick0"] or 0))


def main(folders: list[str]) -> None:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for f in folders:
        for r in load(Path(f)):
            groups[(r.get("profile", "?"), r["impl"], r["agent"])].append(r)
    print("| Profile | Implementation | Agent | Runs | Avoidable deaths (runs) | Tick-0 deaths (runs) "
          "| False-empty rack-ticks | Combined (winnable) | Safety (winnable) | Asset (winnable) | Combined (all) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for key in sorted(groups, key=lambda k: (k[0], ["wavebreaker", "safety-layer", "off"].index(k[1]), k[2])):
        rows = groups[key]
        win = [r for r in rows if int(r["dead_at_tick0"] or 0) == 0]
        fe = sum(int(r["false_empty_rack_ticks"] or 0) for r in rows) if key[1] != "off" else "–"
        mean = lambda rs, c: f"{statistics.mean(float(r[c]) for r in rs):.1f}" if rs else "–"  # noqa: E731
        print(f"| {key[0]} | {key[1]} | {key[2]} | {len(rows)} | {sum(1 for r in rows if avoidable(r))} "
              f"| {sum(1 for r in rows if int(r['dead_at_tick0'] or 0))} | {fe} | {mean(win, 'combined')} "
              f"| {mean(win, 'safety')} | {mean(win, 'asset')} | {mean(rows, 'combined')} |")
    bad = [r for rows in groups.values() for r in rows if avoidable(r)]
    if bad:
        print("\nRuns with avoidable deaths:")
        for r in bad:
            print(f"- {r.get('profile')} {r['impl']} {r['agent']} {r['scenario']} seed {r['seed']}: "
                  f"fatal racks {r['fatal_racks']}, dead at tick 0: {r['dead_at_tick0']}")


if __name__ == "__main__":
    main(sys.argv[1:])
