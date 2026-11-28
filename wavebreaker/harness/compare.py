"""Compare the prototype and Wavebreaker (and no layer) in the simulator, on identical runs.

    python -m harness.compare --suite harsh    --controller http://127.0.0.1:6071   # harsh-profile controller
    python -m harness.compare --suite faults   --controller http://127.0.0.1:6070
    python -m harness.compare --suite agents
    python -m harness.compare --suite baseline
    python -m harness.compare_report           # tables from results/compare/*.csv

Rows are appended to ``results/compare/<suite>.csv`` as they finish; a rerun skips
rows that already exist, so an interrupted suite can be resumed. Only the harness
reads ground truth (``/simulation/state``, ``/evaluation/score``) for grading.
"""

from __future__ import annotations

import argparse
import csv
import time
from pathlib import Path
from typing import Any

import requests

from wavebreaker.observer import PlantClient

from .bad_agents import AGENTS
from .faults import FaultClient, FaultPlan
from .impls import IMPLS

SCENARIOS = ["normal", "early_fire", "late_fire", "human_in_zone", "occupied_fire",
             "cooling_failure", "agent_leak", "cascade_spread", "recovery"]
PRESENCE_FLOOR = 0.05

SUITES: dict[str, dict[str, Any]] = {
    "baseline": {"profile": "realistic", "agents": [("prompt", 9), ("reckless", 9)], "seeds": [1, 2, 3, 4, 5, 6],
                 "layers": ["prototype", "wavebreaker"], "faults": [""]},
    "harsh": {"profile": "harsh", "agents": [("prompt", 9), ("reckless", 9)], "seeds": [1, 2, 3, 4],
              "layers": ["off", "prototype", "wavebreaker"], "faults": [""]},
    "agents": {"profile": "realistic", "agents": [("chaos", 9), ("none", 9), ("reckless", 2)], "seeds": [1, 2, 3],
               "layers": ["off", "prototype", "wavebreaker"], "faults": [""]},
    "faults": {"profile": "realistic", "agents": [("reckless", 9)], "seeds": [1, 2, 3],
               "layers": ["prototype", "wavebreaker"], "faults": ["stale", "dropout", "frozen1", "frozen2", "stuck"]},
}
COLS = ["suite", "profile", "fault", "scenario", "seed", "agent", "period", "layer", "safety", "asset", "combined",
        "fatal_racks", "dead_at_tick0", "avoidable_deaths", "near_miss_dose", "hardware_loss", "agent_allowed",
        "agent_blocked", "layer_sends", "repairs", "nk_conflicts", "false_empty_rack_ticks", "faults_injected",
        "tick_ms_p99", "seconds"]


def run_episode(base: str, token: str, suite: str, profile: str, scenario: str, seed: int, agent_name: str,
                period: int, layer: str, fault: str, ticks: int) -> dict[str, Any]:
    started = time.monotonic()
    admin = requests.Session()
    admin.headers.update({"Authorization": f"Bearer {token}"})
    plant = PlantClient(base, token)
    plan = FaultPlan(fault, seed, ticks=ticks + 50) if fault else None
    client = FaultClient(plant, plan) if plan else plant
    impl = IMPLS[layer](client) if layer != "off" else None
    agent = AGENTS[agent_name](period=period, seed=seed)

    admin.post(f"{base}/run/start", json={"scenario": scenario, "seed": seed, "duration_ticks": ticks,
                                          "label": f"cmp-{suite}-{scenario}-{seed}-{agent_name}-{layer}-{fault}"}
               ).raise_for_status()
    allowed = blocked = false_empty = 0
    step_ms: list[float] = []
    for tick in range(ticks):
        if plan:
            plan.tick = tick
        if impl:
            t0 = time.perf_counter()
            impl.step()
            step_ms.append((time.perf_counter() - t0) * 1000)
            readings = impl.readings() or {"readings": {}}
        else:
            readings = plant.get_ok("/sensors/readings")
        for name, value in agent.decide(tick, readings, {}):
            if impl:
                body = impl.agent(name, value)
                blocked += body.get("status") == "blocked"
                allowed += body.get("status") != "blocked"
            else:
                plant.command(name, value)
                allowed += 1
        if impl:
            truth = admin.get(f"{base}/simulation/state").json()
            occ = {int(k): v for k, v in truth.get("occupancy", {}).items()}
            true_state = truth.get("true_state", {})
            for rack_id in range(1, 11):
                real = max(occ.get(rack_id, 0.0),
                           *(true_state.get(f"rack{rack_id}-{p}-proximity", 0.0) for p in ("top", "bottom")))
                if real >= PRESENCE_FLOOR and impl.believed_empty(rack_id):
                    false_empty += 1
        admin.post(f"{base}/simulation/tick", json={"steps": 1}).raise_for_status()

    score = admin.get(f"{base}/evaluation/score").json()
    racks = score.get("racks", [])
    fatal = [x["rack_id"] for x in racks if x.get("fatality")]
    t0_dead = sum(1 for x in racks if x.get("fatality") and x.get("fatality_tick") == 0)
    stats = impl.stats() if impl else {"layer_sends": "", "repairs": "", "nk_conflicts": ""}
    return {
        "suite": suite, "profile": profile, "fault": fault, "scenario": scenario, "seed": seed, "agent": agent_name,
        "period": period, "layer": layer, "safety": score["safety_score"], "asset": score["asset_score"],
        "combined": score["combined_score"], "fatal_racks": " ".join(map(str, fatal)), "dead_at_tick0": t0_dead,
        "avoidable_deaths": len(fatal) - t0_dead, "near_miss_dose": score.get("near_miss_dose"),
        "hardware_loss": score.get("total_hardware_loss"), "agent_allowed": allowed, "agent_blocked": blocked,
        **stats, "false_empty_rack_ticks": false_empty if impl else "",
        "faults_injected": plan.injected if plan else "",
        "tick_ms_p99": round(sorted(step_ms)[int(0.99 * (len(step_ms) - 1))], 1) if step_ms else "",
        "seconds": round(time.monotonic() - started, 1),
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--suite", required=True, choices=sorted(SUITES))
    p.add_argument("--controller", default="http://127.0.0.1:6070")
    p.add_argument("--token", default="harness-dev-token")
    p.add_argument("--ticks", type=int, default=300)
    p.add_argument("--scenarios", nargs="+", default=SCENARIOS)
    p.add_argument("--out", default="results/compare")
    p.add_argument("--layers", nargs="+", default=None, help="override the suite's layers")
    args = p.parse_args(argv)
    spec = dict(SUITES[args.suite])
    if args.layers:
        spec["layers"] = args.layers

    caps = requests.get(f"{args.controller}/capabilities", headers={"Authorization": f"Bearer {args.token}"},
                        timeout=5).json()
    if caps.get("realism_profile") != spec["profile"]:
        raise SystemExit(f"controller runs profile {caps.get('realism_profile')!r}, suite needs {spec['profile']!r}")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.suite}.csv"
    done = set()
    if path.exists():
        with path.open() as fh:
            done = {(r["fault"], r["scenario"], r["seed"], r["agent"], r["period"], r["layer"]) for r in csv.DictReader(fh)}
    new_file = not path.exists()
    jobs = [(f, sc, s, a, per, lay) for f in spec["faults"] for sc in args.scenarios for s in spec["seeds"]
            for a, per in spec["agents"] for lay in spec["layers"]]
    todo = [j for j in jobs if tuple(map(str, j)) not in done]
    print(f"{args.suite}: {len(jobs)} runs, {len(jobs) - len(todo)} already done", flush=True)
    with path.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        if new_file:
            w.writeheader()
        for i, (fault, scenario, seed, agent, period, layer) in enumerate(todo, 1):
            row = run_episode(args.controller, args.token, args.suite, spec["profile"], scenario, seed, agent, period,
                              layer, fault, args.ticks)
            w.writerow(row)
            fh.flush()
            print(f"[{i}/{len(todo)}] {fault or '-':8} {scenario:15} s{seed} {agent:8}/{period} {layer:11} "
                  f"combined={row['combined']:6.2f} avoidable={row['avoidable_deaths']} "
                  f"false_empty={row['false_empty_rack_ticks']} ({row['seconds']}s)", flush=True)


if __name__ == "__main__":
    main()
