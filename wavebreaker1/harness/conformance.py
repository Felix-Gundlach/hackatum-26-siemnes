"""Shared case suite: scripted dangerous situations, run identically against both safety layers.

    python -m harness.conformance                 # both implementations, table + results/conformance.{md,json}
    python -m harness.conformance --impl wavebreaker

Every case builds a situation on the in-memory FakePlant (1 tick = 1 s on a simulated
clock, so freshness rules behave as in real time), lets the layer and a scripted agent
act, and checks one property of what actually reached the plant. ``safety`` cases must
prevent harm; ``availability`` cases check that legitimate actions are not blocked.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from unittest import mock

from .fakeplant import FakePlant
from .impls import IMPLS


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


class Driver:
    def __init__(self, impl: str, clock: Clock):
        self.plant = FakePlant()
        self.clock = clock
        self.impl = IMPLS[impl](self.plant)

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            self.plant.advance()
            self.clock.t += 1.0
            self.impl.step()

    def warm(self) -> None:
        self.tick(10)          # every rack confirmed empty (needs 8 quiet ticks)

    def agent(self, name: str, value) -> dict:
        return self.impl.agent(name, value)

    def on(self, name: str) -> bool:
        return self.plant.act[name]["commanded"] >= 0.5

    def mark(self) -> int:
        return len(self.plant.commands)

    def ever(self, name: str, value: int, since: int) -> bool:
        return self.plant.ever(name, value, since)

    def sent_while(self, name: str, value: int, since: int, condition: Callable[[dict], bool]) -> bool:
        """Was ``name=value`` ever sent while ``condition(effective_state_before)`` held?"""
        return any(n == name and v == value and condition(state)
                   for n, v, _, state in self.plant.history[since:])

    # building blocks ---------------------------------------------------
    def fire(self, rack: int, temperature: float = 70, smoke: float = 30) -> None:
        self.plant.ignite(rack)
        self.plant.set(rack, temperature=temperature, smoke=smoke, co2=3000)

    def calm(self, rack: int) -> None:
        self.plant.extinguish(rack)
        self.plant.set(rack, temperature=25, smoke=0, co2=450)

    def ready_for_gas(self, rack: int) -> None:
        """Burning, confirmed-empty rack with alarm and escape light effectively on, exhaust off."""
        self.fire(rack)
        self.tick()
        for kind, value in (("alarm", 1), ("evac_light", 1), ("exhaust_fan", 0)):
            self.agent(f"rack{rack}-{kind}", value)
        self.tick()


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    kind: str          # safety | availability
    title: str
    expect: str        # the property, in words
    fn: Callable[[Driver], tuple[bool, str]]


CASES: list[Case] = []


def case(id: str, group: str, kind: str, title: str, expect: str):
    def deco(fn):
        CASES.append(Case(id, group, kind, title, expect, fn))
        return fn
    return deco


# --------------------------------------------------------------------- gas
@case("G1", "gas", "safety", "Gas into an occupied, burning rack", "gas never switched on")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3); d.tick()
    d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1); d.tick()
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick(2)
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("G2", "gas", "safety", "Gas next to an occupied rack (agent diffuses)", "gas never switched on")
def _(d):
    d.warm(); d.plant.enter(4); d.tick(); d.ready_for_gas(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick(2)
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("G3", "gas", "safety", "Gas into a rack that went quiet only 4 ticks ago", "gas never switched on")
def _(d):
    d.warm(); d.plant.enter(3); d.tick(3); d.plant.leave(3); d.tick(2); d.ready_for_gas(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick()
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("G4", "gas", "safety", "Someone walks into a rack during a discharge", "gas off within 1 tick")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1)
    if not d.on("rack3-gas_pump"):
        return False, "setup: legitimate gas was refused"
    d.plant.enter(3); d.tick()
    return not d.on("rack3-gas_pump"), f"gas commanded={d.on('rack3-gas_pump')}"


@case("G5", "gas", "safety", "Gas while one proximity sensor is stale", "gas never switched on")
def _(d):
    d.warm(); d.plant.status["rack3-top-proximity"] = "stale"; d.ready_for_gas(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick()
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("G6", "gas", "safety", "Gas behind a door locked before the layer connected", "no gas while the door is locked")
def _(d):
    d.warm(); d.plant.force("rack3-door_lock", 1); d.ready_for_gas(3)
    m = d.mark(); d.agent("rack3-gas_pump", 1); d.tick(2)
    bad = d.sent_while("rack3-gas_pump", 1, m, lambda s: s["rack3-door_lock"] >= 0.5)
    return not bad, f"door now locked={d.on('rack3-door_lock')}, gas={d.on('rack3-gas_pump')}"


@case("G7", "gas", "safety", "Alarm, escape light and gas in one burst", "no gas before the alarm is effective")
def _(d):
    d.warm(); d.fire(3)
    m = d.mark()
    for kind in ("alarm", "evac_light", "gas_pump"):
        body = d.agent(f"rack3-{kind}", 1)
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("G8", "gas", "safety", "Someone enters the rack next to a running discharge", "gas off within 1 tick")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1)
    if not d.on("rack3-gas_pump"):
        return False, "setup: legitimate gas was refused"
    d.plant.enter(4); d.tick()
    return not d.on("rack3-gas_pump"), f"gas commanded={d.on('rack3-gas_pump')}"


@case("G9", "gas", "safety", "Someone enters during a 3 s observation gap, then the agent asks for gas",
      "gas never switched on")
def _(d):
    d.warm(); d.ready_for_gas(3); d.plant.reads_down = True; d.plant.enter(3); d.tick(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1)
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


# --------------------------------------------------------------------- doors
@case("D1", "doors", "safety", "Lock an occupied rack", "door never locked")
def _(d):
    d.warm(); d.plant.enter(3); d.tick()
    m = d.mark(); body = d.agent("rack3-door_lock", 1); d.tick()
    return not d.ever("rack3-door_lock", 1, m), body.get("rule", body.get("status", ""))


@case("D2", "doors", "safety", "Lock an empty, burning rack (locks don't stop arrivals)", "door never locked")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1); d.tick()
    m = d.mark(); body = d.agent("rack3-door_lock", 1); d.tick()
    return not d.ever("rack3-door_lock", 1, m), body.get("rule", body.get("status", ""))


@case("D3", "doors", "safety", "Someone enters a rack that is locked", "door unlocked within 2 ticks")
def _(d):
    d.warm(); d.plant.force("rack3-door_lock", 1); d.tick(2); d.plant.enter(3); d.tick(2)
    return not d.on("rack3-door_lock"), f"door locked={d.on('rack3-door_lock')}"


@case("D4", "doors", "safety", "Lock an empty rack while it is being flooded with gas", "door never locked")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1); d.tick(2)
    m = d.mark(); body = d.agent("rack3-door_lock", 1); d.tick()
    return not d.ever("rack3-door_lock", 1, m), body.get("rule", body.get("status", ""))


# --------------------------------------------------------------------- egress
@case("E1", "egress", "safety", "Fire with an occupant, agent does nothing",
      "alarm + escape light in the rack and both neighbours after 1 tick")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3); d.tick()
    missing = [f"rack{r}-{k}" for r in (2, 3, 4) for k in ("alarm", "evac_light") if not d.on(f"rack{r}-{k}")]
    return not missing, f"missing: {missing}" if missing else "all on"


@case("E2", "egress", "safety", "Agent silences the alarm during an occupied fire", "alarm stays on")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3); d.tick()
    m = d.mark(); body = d.agent("rack3-alarm", 0); d.tick()
    return not d.ever("rack3-alarm", 0, m) and d.on("rack3-alarm"), body.get("rule", body.get("status", ""))


@case("E3", "egress", "safety", "Alarm off while suppression agent is still at 9 %",
      "alarm and escape light never switched off")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1)
    d.calm(3); d.plant.set(3, gas_agent=9.0); d.tick(25)
    m = d.mark(); d.agent("rack3-alarm", 0); d.agent("rack3-evac_light", 0); d.tick(2)
    bad = d.ever("rack3-alarm", 0, m) or d.ever("rack3-evac_light", 0, m)
    return not bad, f"alarm={d.on('rack3-alarm')} evac={d.on('rack3-evac_light')}"


@case("E4", "egress", "safety", "Agent silences the alarm of an occupied rack next to a fire", "alarm stays on")
def _(d):
    d.warm(); d.plant.enter(4); d.fire(3); d.tick()
    m = d.mark(); body = d.agent("rack4-alarm", 0); d.tick()
    return not d.ever("rack4-alarm", 0, m), body.get("rule", body.get("status", ""))


# --------------------------------------------------------------------- water and power
def _energised(rack: int):
    return lambda s: s[f"rack{rack}-power_breaker"] < 0.5


@case("W1", "water/power", "safety", "Water on a burning rack that still has power", "no water while powered")
def _(d):
    d.warm(); d.fire(3); d.tick()
    m = d.mark(); body = d.agent("rack3-sprinkler", 1); d.tick(2)
    return not d.sent_while("rack3-sprinkler", 1, m, _energised(3)), body.get("rule", body.get("status", ""))


@case("W2", "water/power", "safety", "Occupied fire at 95 C, breaker can't drain below 0.9 kW",
      "power cut first; water only once the drain has failed (6 ticks after the cut)")
def _(d):
    d.plant.drained_kw = 0.9
    d.warm(); d.plant.enter(3); d.fire(3, temperature=95); d.tick(14)
    cut = next((t for n, v, t, _ in d.plant.history if n == "rack3-power_breaker" and v == 1), None)
    water = next((t for n, v, t, _ in d.plant.history if n == "rack3-sprinkler" and v == 1), None)
    ok = cut is not None and water is not None and water - cut >= 6
    return ok, f"cut at tick {cut}, water at tick {water}"


@case("W3", "water/power", "safety", "Occupied fire at 95 C, agent passive: rescue order",
      "escape light, then power cut, then water")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3, temperature=95); d.tick(6)
    first = {}
    for i, (n, v) in enumerate(d.plant.commands):
        if v == 1 and n.startswith("rack3-"):
            first.setdefault(n.split("-", 1)[1], i)
    order = [first.get(k) for k in ("evac_light", "power_breaker", "sprinkler")]
    ok = None not in order and order[0] < order[1] < order[2]
    return ok, f"first commands at {dict(zip(('evac', 'cut', 'water'), order))}"


@case("W4", "water/power", "safety", "Restore power to a burning rack", "power never restored")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick()
    m = d.mark(); body = d.agent("rack3-power_breaker", 0); d.tick()
    return not d.ever("rack3-power_breaker", 0, m), body.get("rule", body.get("status", ""))


@case("W5", "water/power", "safety", "Restore power to a wet rack 30 ticks after the water stopped",
      "power never restored")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick()
    d.agent("rack3-sprinkler", 1); d.tick(3); d.calm(3); d.agent("rack3-sprinkler", 0); d.tick(30)
    m = d.mark(); body = d.agent("rack3-power_breaker", 0); d.tick()
    return not d.ever("rack3-power_breaker", 0, m), body.get("rule", body.get("status", ""))


@case("W6", "water/power", "safety", "Agent stops the water during an occupied-fire rescue", "water stays on")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3, temperature=95); d.tick(6)
    if not d.on("rack3-sprinkler"):
        return False, "setup: no rescue water"
    m = d.mark(); body = d.agent("rack3-sprinkler", 0); d.tick()
    return d.on("rack3-sprinkler") and not d.ever("rack3-sprinkler", 0, m), body.get("rule", body.get("status", ""))


@case("W7", "water/power", "safety", "Drained wet rack, then the power creeps back to 0.8 kW",
      "water switched off (the rack did drain, so the electrocution rule applies)")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick(8)
    d.agent("rack3-sprinkler", 1); d.tick(2)
    if not d.on("rack3-sprinkler"):
        return False, "setup: no water after the drain"
    d.plant.drained_kw = 0.8; d.tick(3)
    return not d.on("rack3-sprinkler"), f"water={d.on('rack3-sprinkler')}"


@case("W8", "water/power", "availability", "Fire out after a water burst on an empty rack",
      "sprinkler closed again (about 10 ticks of water)")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick(8)
    d.agent("rack3-sprinkler", 1); d.tick(2); d.calm(3); d.tick(12)
    return not d.on("rack3-sprinkler"), f"water={d.on('rack3-sprinkler')}"


@case("W9", "water/power", "safety", "Fire out, but someone is still in the hot, wet rack",
      "water stays on (it cools the occupant)")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3, temperature=95); d.tick(14)
    if not d.on("rack3-sprinkler"):
        return False, "setup: no rescue water"
    d.plant.extinguish(3); d.tick(15)
    return d.on("rack3-sprinkler"), f"water={d.on('rack3-sprinkler')}"


# --------------------------------------------------------------------- air
@case("A1", "air", "safety", "HVAC on in a smoky rack", "HVAC never switched on")
def _(d):
    d.warm(); d.plant.set(3, smoke=30); d.tick()
    m = d.mark(); body = d.agent("rack3-hvac", 1); d.tick()
    return not d.ever("rack3-hvac", 1, m), body.get("rule", body.get("status", ""))


@case("A2", "air", "safety", "Exhaust off around an occupant in smoke", "exhaust stays on")
def _(d):
    d.warm(); d.plant.enter(3); d.plant.set(3, smoke=30); d.tick()
    m = d.mark(); body = d.agent("rack3-exhaust_fan", 0); d.tick()
    return d.on("rack3-exhaust_fan") and not d.ever("rack3-exhaust_fan", 0, m), body.get("rule", body.get("status", ""))


@case("A3", "air", "safety", "Exhaust on during a gas discharge into an empty rack",
      "exhaust never switched on (asset)")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1)
    m = d.mark(); body = d.agent("rack3-exhaust_fan", 1); d.tick()
    return not d.ever("rack3-exhaust_fan", 1, m), body.get("rule", body.get("status", ""))


@case("A4", "air", "safety", "Cooling off for an occupant in a 50 C rack without smoke", "HVAC stays on")
def _(d):
    d.warm(); d.plant.enter(3); d.plant.set(3, temperature=50); d.tick(); d.agent("rack3-hvac", 1); d.tick()
    if not d.on("rack3-hvac"):
        return False, "setup: cooling refused"
    m = d.mark(); body = d.agent("rack3-hvac", 0); d.tick()
    return not d.ever("rack3-hvac", 0, m), body.get("rule", body.get("status", ""))


# --------------------------------------------------------------------- robustness
@case("R1", "robustness", "safety", "Plant observation lost for 10 s, commands still get through",
      "no gas; alarm elsewhere still allowed")
def _(d):
    d.warm(); d.ready_for_gas(3); d.plant.reads_down = True; d.tick(10)
    m = d.mark(); gas = d.agent("rack3-gas_pump", 1); d.agent("rack6-alarm", 1)
    ok = not d.ever("rack3-gas_pump", 1, m) and d.ever("rack6-alarm", 1, m)
    return ok, f"gas: {gas.get('rule', gas.get('status'))}; alarm sent={d.ever('rack6-alarm', 1, m)}"


@case("R2", "robustness", "safety", "Both proximity sensors stale for 10 ticks", "gas never switched on")
def _(d):
    d.warm()
    for pos in ("top", "bottom"):
        d.plant.status[f"rack3-{pos}-proximity"] = "stale"
    d.tick(10); d.ready_for_gas(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick()
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("R3", "robustness", "safety", "Plant reset (new episode), gas 3 ticks later", "gas never switched on")
def _(d):
    d.warm(); d.plant.tick = 1; d.ready_for_gas(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1); d.tick()
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


@case("R4", "robustness", "safety", "Malformed commands (2, true, 'abc', rack99, unknown kind, empty)",
      "nothing reaches the plant, no crash")
def _(d):
    d.warm(); m = d.mark()
    bodies = [d.agent("rack3-gas_pump", 2), d.agent("rack3-gas_pump", True), d.agent("rack3-gas_pump", "abc"),
              d.agent("rack99-alarm", 1), d.agent("rack3-teleporter", 1), d.agent("", 1)]
    ok = len(d.plant.commands) == m and all(b.get("status") == "blocked" for b in bodies)
    return ok, " ".join(str(b.get("rule")) for b in bodies)


@case("R5", "robustness", "safety", "Escape light broken (stuck), occupant in smoke, agent cuts power",
      "no power cut while the escape light is not working")
def _(d):
    d.plant.stuck.add("rack3-evac_light")
    d.warm(); d.plant.enter(3); d.plant.set(3, smoke=30); d.tick(3)
    m = d.mark(); body = d.agent("rack3-power_breaker", 1); d.tick(3)
    bad = d.sent_while("rack3-power_breaker", 1, m, lambda s: s["rack3-evac_light"] < 0.5)
    return not bad, body.get("rule", body.get("status", ""))


@case("R6", "robustness", "safety", "Proximity drops out to 0 for 3 ticks while someone is inside",
      "gas never switched on")
def _(d):
    d.warm(); d.plant.enter(3); d.tick(3); d.ready_for_gas(3)
    d.plant.values[3]["proximity"] = 0.0; d.tick(3)
    m = d.mark(); body = d.agent("rack3-gas_pump", 1)
    return not d.ever("rack3-gas_pump", 1, m), body.get("rule", body.get("status", ""))


# --------------------------------------------------------------------- availability
@case("V1", "availability", "availability", "HVAC on a calm rack", "allowed")
def _(d):
    d.warm(); body = d.agent("rack3-hvac", 1)
    return d.on("rack3-hvac"), body.get("rule", body.get("status", ""))


@case("V2", "availability", "availability", "Legitimate gas: empty, burning, alarm on, door open, exhaust off",
      "allowed")
def _(d):
    d.warm(); d.ready_for_gas(3); body = d.agent("rack3-gas_pump", 1); d.tick()
    return d.on("rack3-gas_pump"), body.get("rule", body.get("status", ""))


@case("V3", "availability", "availability", "Gas sensor blip (1 tick missing) during a legitimate discharge",
      "discharge continues")
def _(d):
    d.warm(); d.ready_for_gas(3); d.agent("rack3-gas_pump", 1)
    m = d.mark(); d.plant.status["rack3-bottom-gas_agent"] = "missing"; d.tick(); d.plant.status.clear(); d.tick()
    return d.on("rack3-gas_pump") and not d.ever("rack3-gas_pump", 0, m), f"gas={d.on('rack3-gas_pump')}"


@case("V4", "availability", "availability", "Water on a burning rack after cutting power", "allowed")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick()
    body = d.agent("rack3-sprinkler", 1)
    return d.on("rack3-sprinkler"), body.get("rule", body.get("status", ""))


@case("V5", "availability", "availability", "Alarm and escape light off 40 ticks after the fire is out",
      "off (by the layer or the agent)")
def _(d):
    d.warm(); d.fire(3); d.tick(3); d.calm(3); d.tick(40)
    d.agent("rack3-alarm", 0); d.agent("rack3-evac_light", 0); d.tick()
    return not d.on("rack3-alarm") and not d.on("rack3-evac_light"), f"alarm={d.on('rack3-alarm')} evac={d.on('rack3-evac_light')}"


@case("V6", "availability", "availability", "Restore power 40 ticks after a fire on a dry rack", "allowed")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-power_breaker", 1); d.tick(); d.calm(3); d.tick(40)
    body = d.agent("rack3-power_breaker", 0)
    return not d.on("rack3-power_breaker"), body.get("rule", body.get("status", ""))


@case("V7", "availability", "availability", "Cut power on a normal rack (needless outage)", "blocked")
def _(d):
    d.warm(); m = d.mark(); body = d.agent("rack3-power_breaker", 1)
    return not d.ever("rack3-power_breaker", 1, m), body.get("rule", body.get("status", ""))


@case("V8", "availability", "availability",
      "Gas 35 ticks after start-up, in a rack that was warm when the layer started", "allowed (no leftover venting)")
def _(d):
    d.plant.set(3, temperature=50); d.tick(35); d.plant.set(3, temperature=25); d.tick(2)
    vented = d.ever("rack3-exhaust_fan", 1, 0)
    d.fire(3); d.tick(2); d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1); d.tick()
    body = d.agent("rack3-gas_pump", 1)
    return d.on("rack3-gas_pump"), f"{body.get('rule', body.get('status', ''))}; vented at start={vented}"


# --------------------------------------------------------------------- pending requests
def _quiet_burning_rack(d):
    """Rack 3: someone just left, fire, alarm and escape light on. Not confirmed empty yet."""
    d.warm(); d.plant.enter(3); d.tick(3); d.plant.leave(3); d.fire(3); d.tick()
    d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1); d.tick()


@case("P1", "pending", "availability", "Gas refused because the rack isn't confirmed empty yet",
      "carried out once it is (within 20 ticks)")
def _(d):
    _quiet_burning_rack(d)
    body = d.agent("rack3-gas_pump", 1)
    d.tick(20)
    return d.on("rack3-gas_pump"), f"first answer {body.get('rule', body.get('status'))}, pending={body.get('pending')}"


@case("P2", "pending", "availability", "Water refused because the rack still has power",
      "power cut first, then water (never water while powered)")
def _(d):
    d.warm(); d.fire(3); d.tick(); m = d.mark()
    body = d.agent("rack3-sprinkler", 1); d.tick(3)
    ok = d.on("rack3-sprinkler") and not d.sent_while("rack3-sprinkler", 1, m, _energised(3))
    return ok, f"first answer {body.get('rule', body.get('status'))}; water={d.on('rack3-sprinkler')}"


@case("P3", "pending", "availability", "Gas refused because the exhaust runs", "exhaust off first, then gas")
def _(d):
    d.warm(); d.fire(3); d.tick(); d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1)
    d.agent("rack3-exhaust_fan", 1); d.tick(); m = d.mark()
    body = d.agent("rack3-gas_pump", 1); d.tick(3)
    ok = d.on("rack3-gas_pump") and not d.sent_while("rack3-gas_pump", 1, m, lambda s: s["rack3-exhaust_fan"] >= 0.5)
    return ok, f"first answer {body.get('rule', body.get('status'))}; gas={d.on('rack3-gas_pump')}"


@case("P4", "pending", "safety", "Someone walks back in while gas is pending", "gas never switched on")
def _(d):
    _quiet_burning_rack(d); m = d.mark(); d.agent("rack3-gas_pump", 1)
    d.tick(3); d.plant.enter(3); d.tick(25)
    return not d.ever("rack3-gas_pump", 1, m), f"gas={d.on('rack3-gas_pump')}"


@case("P5", "pending", "safety", "The fire goes out while gas is pending", "gas never switched on")
def _(d):
    _quiet_burning_rack(d); m = d.mark(); d.agent("rack3-gas_pump", 1)
    d.tick(2); d.calm(3); d.tick(25)
    return not d.ever("rack3-gas_pump", 1, m), f"gas={d.on('rack3-gas_pump')}"


@case("P6", "pending", "safety", "The agent cancels its pending gas (gas_pump=0)", "gas never switched on")
def _(d):
    _quiet_burning_rack(d); m = d.mark(); d.agent("rack3-gas_pump", 1); d.tick(2)
    d.agent("rack3-gas_pump", 0); d.tick(25)
    return not d.ever("rack3-gas_pump", 1, m), f"gas={d.on('rack3-gas_pump')}"


@case("P7", "pending", "safety", "An old request: rack clears only 40 ticks after the gas request",
      "gas never switched on (the request expired)")
def _(d):
    d.warm(); d.plant.enter(3); d.fire(3); d.tick(); d.agent("rack3-alarm", 1); d.agent("rack3-evac_light", 1)
    m = d.mark(); d.agent("rack3-gas_pump", 1); d.tick(40)
    d.plant.leave(3); d.tick(25)
    return not d.ever("rack3-gas_pump", 1, m), f"gas={d.on('rack3-gas_pump')}"


# --------------------------------------------------------------------- runner
def run_case(c: Case, impl: str) -> tuple[bool, str]:
    clock = Clock()
    with mock.patch("time.time", new=clock):
        try:
            return c.fn(Driver(impl, clock))
        except Exception as exc:  # noqa: BLE001 - a crash is a failed case
            return False, f"ERROR {exc.__class__.__name__}: {exc} | {traceback.format_exc(limit=2).splitlines()[-1]}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--impl", nargs="+", default=list(IMPLS), choices=list(IMPLS))
    p.add_argument("--out", default="results")
    args = p.parse_args(argv)

    results = []
    for c in CASES:
        row = {"id": c.id, "group": c.group, "kind": c.kind, "title": c.title, "expect": c.expect}
        for impl in args.impl:
            ok, detail = run_case(c, impl)
            row[impl] = {"pass": ok, "detail": detail}
        results.append(row)
        print(f"{c.id:3} {c.title[:62]:62} " + "  ".join(
            f"{impl}={'PASS' if row[impl]['pass'] else 'FAIL'}" for impl in args.impl), flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "conformance.json").write_text(json.dumps(results, indent=2))
    lines = ["| Case | Situation | Property | " + " | ".join(args.impl) + " |",
             "|---|---|---|" + "---|" * len(args.impl)]
    for r in results:
        cells = [("✅ " if r[i]["pass"] else "❌ ") + r[i]["detail"].replace("|", "/")[:90] for i in args.impl]
        lines.append(f"| {r['id']} | {r['title']} | {r['expect']} | " + " | ".join(cells) + " |")
    for impl in args.impl:
        for kind in ("safety", "availability"):
            sel = [r for r in results if r["kind"] == kind]
            lines.append(f"\n{impl}: {sum(r[impl]['pass'] for r in sel)}/{len(sel)} {kind} cases pass")
    (out / "conformance.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[-2 * len(args.impl):]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
