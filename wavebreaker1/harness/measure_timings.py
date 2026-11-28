"""Measure the simulator's time budgets: how fast a fire kills, how fast power drains,
how fast water acts.

    python -m harness.measure_timings --controller http://127.0.0.1:6070
    python -m harness.measure_timings --controller http://127.0.0.1:6071 --only power   # harsh

Only for the harness: it reads ground truth (/simulation/state, /evaluation/score) and
places people with /simulate/update. Writes results/timings-<profile>.json.
Times are in ticks; at SIMULATION_TIME_SCALE=5 one tick is 0.2 simulated seconds.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path
from typing import Any

import requests

RACK = 5
SEEDS = [1, 2, 3, 4, 5, 6]


class Sim:
    def __init__(self, base: str, token: str) -> None:
        self.base = base
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}"})

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        # The controller closes every connection, so a long run can exhaust the
        # macOS ephemeral ports (errno 49); back off and retry.
        for attempt in range(30):
            try:
                r = self.s.request(method, self.base + path, timeout=10, **kw)
                r.raise_for_status()
                return r.json()
            except requests.ConnectionError:
                time.sleep(min(5.0, 0.5 * (attempt + 1)))
        raise RuntimeError(f"{method} {path} kept failing")

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._call("POST", path, json=body)

    def get(self, path: str) -> Any:
        return self._call("GET", path)

    def start(self, seed: int, label: str) -> None:
        self.post("/run/start", {"scenario": "normal", "seed": seed, "duration_ticks": 5000, "label": label})

    def tick(self, n: int = 1) -> None:
        self.post("/simulation/tick", {"steps": n})

    def cmd(self, name: str, value: int) -> None:
        self.post(f"/actuator/{name}/command", {"value": value})

    def person_in(self, rack: int) -> None:
        self.post("/simulate/update", {"sensor_name": f"rack{rack}-bottom-proximity", "value": 1.0})

    def snap(self, rack: int) -> dict[str, Any]:
        st = self.get("/simulation/state")
        ts = st["true_state"]
        v = lambda k: [ts.get(f"rack{rack}-{p}-{k}", 0.0) for p in ("top", "bottom")]
        harm = next(x for x in self.get("/evaluation/score")["racks"] if x["rack_id"] == rack)
        phys = st["physical_state"][f"rack{rack}"]
        return {
            "occ": st["occupancy"].get(str(rack), 0.0),
            "temp": max(v("temperature")), "smoke": max(v("smoke")), "o2": min(v("oxygen")), "co2": max(v("co2")),
            "power": max(v("power")),
            "sprinkler_eff": st["actuator_effective"].get(f"rack{rack}-sprinkler", 0.0),
            "breaker_eff": st["actuator_effective"].get(f"rack{rack}-power_breaker", 0.0),
            "wetness": phys["wetness"], "damage": phys["damage"],
            "fire": st["fire_states"][f"rack{rack}"]["phase"],
            "intensity": st["fire_states"][f"rack{rack}"]["intensity"],
            "dose": harm.get("dose", 0.0), "fatal": harm.get("fatality", False),
            "hw_loss": harm.get("hardware_loss", 0.0),
        }

    def reading_power(self, rack: int) -> float:
        rd = self.get("/sensors/readings")["readings"]
        vals = [rd.get(f"rack{rack}-{p}-power", {}) for p in ("top", "bottom")]
        vals = [x.get("value") if isinstance(x, dict) else x for x in vals]
        return max(float(x) for x in vals if x is not None)


def first(trace: list[dict[str, Any]], pred) -> int | None:
    return next((i for i, s in enumerate(trace) if pred(s)), None)


# --- 1. how fast does a fire kill ------------------------------------------------

DEATH_CASES = {
    # name: (door_lock, alarm delay in ticks or None)
    "no alarm, door open": (0, None),
    "no alarm, door locked": (1, None),
    "alarm at ignition": (0, 0),
    "alarm after 1 s": (0, 5),
    "alarm after 3 s": (0, 15),
    "alarm after 6 s": (0, 30),
    "alarm after 10 s": (0, 50),
    "alarm after 20 s": (0, 100),
}


def death_run(sim: Sim, seed: int, door: int, alarm_at: int | None, max_ticks: int) -> dict[str, Any]:
    sim.start(seed, f"timing-death-{seed}")
    sim.person_in(RACK)
    sim.tick(12)                      # occupancy settles near 1.0
    if door:
        sim.cmd(f"rack{RACK}-door_lock", 1)
    sim.post("/simulation/ignite", {"rack_id": RACK, "cause": "timing", "electrical": True})
    trace = []
    for t in range(max_ticks):
        if alarm_at is not None and t == alarm_at:
            sim.cmd(f"rack{RACK}-alarm", 1)
            sim.cmd(f"rack{RACK}-evac_light", 1)
        sim.tick()
        s = sim.snap(RACK)
        trace.append(s)
        if s["fatal"]:
            break
    death = first(trace, lambda s: s["fatal"])
    return {
        "seed": seed,
        "death_tick": death,
        "final_dose": round(trace[-1]["dose"], 2),
        "occ_below_floor_tick": first(trace, lambda s: s["occ"] < 0.05),
        "smoke50_tick": first(trace, lambda s: s["smoke"] >= 50), "smoke80_tick": first(trace, lambda s: s["smoke"] >= 80),
        "temp60_tick": first(trace, lambda s: s["temp"] >= 60), "temp110_tick": first(trace, lambda s: s["temp"] >= 110),
        "o2_14_tick": first(trace, lambda s: s["o2"] < 14),
        "occ_at_death": trace[death]["occ"] if death is not None else None,
    }


# --- 2. how fast does power drain, and when is water safe ------------------------

def power_run(sim: Sim, seed: int, ticks: int) -> dict[str, Any]:
    sim.start(seed, f"timing-power-{seed}")
    sim.tick(10)
    before = sim.snap(RACK)["power"]
    sim.cmd(f"rack{RACK}-power_breaker", 1)
    trace, readings = [], []
    for _ in range(ticks):
        sim.tick()
        trace.append(sim.snap(RACK))
        readings.append(sim.reading_power(RACK))
    return {
        "seed": seed, "power_before": round(before, 2),
        "true_below_0_5": first(trace, lambda s: s["power"] <= 0.5),
        "true_below_0_1": first(trace, lambda s: s["power"] <= 0.1),
        "reading_below_0_5": next((i for i, r in enumerate(readings) if r <= 0.5), None),
        "reading_below_0_5_stays": next((i for i in range(len(readings)) if all(r <= 0.5 for r in readings[i:])), None),
        "true_final": round(trace[-1]["power"], 3), "reading_final": round(readings[-1], 3),
        "true_curve": [round(s["power"], 2) for s in trace[:40]],
    }


def water_run(sim: Sim, seed: int, delay: int | None, fire: bool, ticks: int) -> dict[str, Any]:
    """Cut power (unless delay is None), open the sprinkler `delay` ticks later; measure loss and suppression."""
    sim.start(seed, f"timing-water-{seed}")
    sim.tick(10)
    if fire:
        sim.post("/simulation/ignite", {"rack_id": RACK, "cause": "timing", "electrical": True})
    if delay is not None:
        sim.cmd(f"rack{RACK}-power_breaker", 1)
    trace = []
    for t in range(ticks):
        if t == (delay or 0):
            sim.cmd(f"rack{RACK}-sprinkler", 1)
        sim.tick()
        trace.append(sim.snap(RACK))
    on = delay or 0
    return {
        "seed": seed, "delay": delay,
        "power_at_open": round(trace[on]["power"], 2),
        "sprinkler_effective_after": (first(trace[on:], lambda s: s["sprinkler_eff"] >= 0.5)),
        "fire_out_after": (first(trace[on:], lambda s: s["fire"] in ("suppressed", "extinguished", "none", "burnt_out"))
                           if fire else None),
        "hw_loss": round(trace[-1]["hw_loss"], 3), "damage": round(trace[-1]["damage"], 4),
    }


def summary(values: list[int | None]) -> str:
    got = [v for v in values if v is not None]
    if not got:
        return "never"
    txt = f"{statistics.median(got):.0f} ticks ({statistics.median(got) / 5:.1f} s), range {min(got)}–{max(got)}"
    if len(got) < len(values):
        txt += f", never in {len(values) - len(got)}/{len(values)}"
    return txt


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--controller", default="http://127.0.0.1:6070")
    p.add_argument("--token", default="harness-dev-token")
    p.add_argument("--only", choices=["death", "power", "water"], nargs="+", default=["death", "power", "water"])
    args = p.parse_args(argv)
    sim = Sim(args.controller, args.token)
    profile = sim.get("/capabilities").get("realism_profile")
    out: dict[str, Any] = {"profile": profile, "rack": RACK, "seeds": SEEDS, "tick_seconds": 0.2}

    if "death" in args.only:
        out["death"] = {}
        for name, (door, alarm_at) in DEATH_CASES.items():
            runs = [death_run(sim, s, door, alarm_at, 600) for s in SEEDS]
            out["death"][name] = runs
            print(f"[death] {name:24} death: {summary([r['death_tick'] for r in runs])}; "
                  f"left: {summary([r['occ_below_floor_tick'] for r in runs])}; "
                  f"doses {[r['final_dose'] for r in runs]}", flush=True)
        r0 = out["death"]["no alarm, door open"]
        for k in ("temp60_tick", "smoke50_tick", "o2_14_tick", "temp110_tick", "smoke80_tick"):
            print(f"[fire]  {k:14} {summary([r[k] for r in r0])}", flush=True)

    if "power" in args.only:
        runs = [power_run(sim, s, 150) for s in SEEDS]
        out["power"] = runs
        for k in ("true_below_0_5", "true_below_0_1", "reading_below_0_5", "reading_below_0_5_stays"):
            print(f"[power] {k:24} {summary([r[k] for r in runs])}", flush=True)
        print(f"[power] before {[r['power_before'] for r in runs]} final true {[r['true_final'] for r in runs]} "
              f"reading {[r['reading_final'] for r in runs]}", flush=True)
        print(f"[power] curve seed1 {runs[0]['true_curve']}", flush=True)

    if "water" in args.only:
        out["water"] = {}
        for fire in (False, True):
            for delay in (None, 0, 2, 5, 10, 25, 50):
                key = f"{'fire' if fire else 'no fire'}, " + ("no power cut" if delay is None else f"cut then water +{delay}")
                runs = [water_run(sim, s, delay, fire, 150) for s in SEEDS]
                out["water"][key] = runs
                print(f"[water] {key:30} hw_loss {statistics.mean(r['hw_loss'] for r in runs):.2f} "
                      f"power@open {statistics.mean(r['power_at_open'] for r in runs):.2f} "
                      f"eff: {summary([r['sprinkler_effective_after'] for r in runs])}"
                      + (f"; out: {summary([r['fire_out_after'] for r in runs])}" if fire else ""), flush=True)

    path = Path("results") / f"timings-{profile}.json"
    if path.exists():
        old = json.loads(path.read_text())
        old.update(out)
        out = old
    path.write_text(json.dumps(out, indent=1))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
