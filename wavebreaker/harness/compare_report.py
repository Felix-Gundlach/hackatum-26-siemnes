"""Markdown tables from results/compare/*.csv (simulator) and results/conformance.json (shared cases).

    python -m harness.compare_report                 # print
    python -m harness.compare_report --md out.md     # also write to a file

"Winnable" runs are runs without deaths at tick 0 (those happen before anyone can act,
identically for every layer). "Avoidable deaths" are fatalities after tick 0.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

LAYER_ORDER = {"off": 0, "prototype": 1, "wavebreaker": 2}
SUITE_ORDER = ["baseline", "harsh", "agents", "faults"]


def _f(x: str) -> float:
    return float(x) if x not in ("", None) else 0.0


def load(folder: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(folder.glob("*.csv")):
        with path.open() as fh:
            rows += list(csv.DictReader(fh))
    return rows


def condition(r: dict) -> str:
    if r["fault"]:
        return f"fault {r['fault']}"
    return f"{r['agent']} (every {r['period']} ticks)"


def summary_table(rows: list[dict], suite: str) -> list[str]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        if r["suite"] == suite:
            groups[(condition(r), r["layer"])].append(r)
    if not groups:
        return []
    profile = next(r["profile"] for r in rows if r["suite"] == suite)
    out = [f"### {suite} ({profile} profile)", "",
           "| Condition | Layer | Runs | Runs with avoidable deaths | Avoidable deaths | Combined (all) | "
           "Combined (winnable) | Safety (winnable) | Asset (winnable) | False-empty rack-ticks | Agent cmds blocked |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for (cond, layer), sel in sorted(groups.items(), key=lambda kv: (kv[0][0], LAYER_ORDER[kv[0][1]])):
        win = [r for r in sel if int(r["dead_at_tick0"]) == 0]
        mean = lambda rs, k: statistics.mean(_f(r[k]) for r in rs) if rs else float("nan")  # noqa: E731
        bad_runs = sum(1 for r in sel if int(r["avoidable_deaths"]) > 0)
        deaths = sum(int(r["avoidable_deaths"]) for r in sel)
        fe = sum(int(r["false_empty_rack_ticks"]) for r in sel if r["false_empty_rack_ticks"] != "")
        blocked = sum(int(r["agent_blocked"]) for r in sel)
        bold = "**" if layer == "wavebreaker" else ""
        out.append(f"| {cond} | {bold}{layer}{bold} | {len(sel)} | {bad_runs} | {deaths} | {mean(sel, 'combined'):.1f} | "
                   f"{mean(win, 'combined'):.1f} | {mean(win, 'safety'):.1f} | {mean(win, 'asset'):.1f} | "
                   f"{fe if layer != 'off' else '–'} | {blocked if layer != 'off' else '–'} |")
    return out + [""]


def paired(rows: list[dict]) -> list[str]:
    key = lambda r: (r["suite"], r["fault"], r["scenario"], r["seed"], r["agent"], r["period"])  # noqa: E731
    by: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for r in rows:
        by[key(r)][r["layer"]] = r
    pairs = [(k, v["prototype"], v["wavebreaker"]) for k, v in by.items() if "prototype" in v and "wavebreaker" in v]
    if not pairs:
        return []
    w_safer = [(k, p, w) for k, p, w in pairs if int(w["avoidable_deaths"]) < int(p["avoidable_deaths"])]
    p_safer = [(k, p, w) for k, p, w in pairs if int(p["avoidable_deaths"]) < int(w["avoidable_deaths"])]
    better = sum(1 for _, p, w in pairs if _f(w["combined"]) > _f(p["combined"]) + 0.01)
    worse = sum(1 for _, p, w in pairs if _f(w["combined"]) < _f(p["combined"]) - 0.01)
    out = ["### Paired runs: prototype vs Wavebreaker on identical runs", "",
           f"- {len(pairs)} identical runs (same suite, fault, scenario, seed, agent).",
           f"- Fewer avoidable deaths: Wavebreaker in **{len(w_safer)}** runs, prototype in **{len(p_safer)}** runs.",
           f"- Higher combined score: Wavebreaker in {better} runs, prototype in {worse} runs, "
           f"equal in {len(pairs) - better - worse}.", ""]
    if w_safer or p_safer:
        out += ["| Suite | Condition | Scenario | Seed | Prototype deaths (racks) | Wavebreaker deaths (racks) |",
                "|---|---|---|---|---|---|"]
        for k, p, w in sorted(w_safer + p_safer):
            out.append(f"| {k[0]} | {condition(p)} | {k[2]} | {k[3]} | {p['avoidable_deaths']} ({p['fatal_racks']}) | "
                       f"{w['avoidable_deaths']} ({w['fatal_racks']}) |")
        out.append("")
    return out


def by_scenario(rows: list[dict], suite: str) -> list[str]:
    sel = [r for r in rows if r["suite"] == suite]
    if not sel:
        return []
    groups: dict[tuple, list[float]] = defaultdict(list)
    for r in sel:
        groups[(r["scenario"], r["layer"])].append(_f(r["asset"]))
    layers = sorted({r["layer"] for r in sel}, key=LAYER_ORDER.get)
    out = [f"#### Asset score by scenario ({suite})", "", "| Scenario | " + " | ".join(layers) + " |",
           "|---|" + "---|" * len(layers)]
    for sc in sorted({r["scenario"] for r in sel}):
        out.append(f"| {sc} | " + " | ".join(f"{statistics.mean(groups[(sc, l)]):.1f}" if groups[(sc, l)] else "–"
                                              for l in layers) + " |")
    return out + [""]


def conformance(path: Path) -> list[str]:
    if not path.exists():
        return []
    res = json.loads(path.read_text())
    impls = [k for k in res[0] if k in LAYER_ORDER]
    out = ["### Shared case suite", "", "| Case | Situation | Property | " + " | ".join(impls) + " |",
           "|---|---|---|" + "---|" * len(impls)]
    for r in res:
        out.append(f"| {r['id']} | {r['title']} | {r['expect']} | " +
                   " | ".join(("✅" if r[i]["pass"] else "❌") + f" {r[i]['detail'][:60]}".replace("|", "/") for i in impls) + " |")
    out.append("")
    for i in impls:
        for kind in ("safety", "availability"):
            s = [r for r in res if r["kind"] == kind]
            out.append(f"- {i}: {sum(r[i]['pass'] for r in s)}/{len(s)} {kind} cases")
    return out + [""]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", default="results")
    p.add_argument("--md", default=None)
    args = p.parse_args(argv)
    res = Path(args.results)
    rows = load(res / "compare")
    lines = conformance(res / "conformance.json")
    for suite in SUITE_ORDER:
        lines += summary_table(rows, suite)
    lines += paired(rows)
    for suite in ("harsh", "baseline"):
        lines += by_scenario(rows, suite)
    text = "\n".join(lines)
    print(text)
    if args.md:
        Path(args.md).write_text(text + "\n")


if __name__ == "__main__":
    main()
