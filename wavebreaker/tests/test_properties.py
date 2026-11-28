"""Randomised properties (ROADMAP.md section 7), without extra dependencies.

Each case builds a random plant (occupants, fires, bad air, stale sensors,
actuator states set behind our back), lets the model observe it, then
resolves random claims from every source.
"""

import random

from conftest import make, run

from wavebreaker.claims import new_claim
from wavebreaker.config import ACTUATOR_KINDS
from wavebreaker.failsafe import desired
from wavebreaker.model.belief import EMPTY_CONFIRMED
from wavebreaker.resolver import BLOCKED, resolve
from wavebreaker.rules import LIFE, Evaluator

CASES = 150


def random_plant(rng):
    core, plant = make()
    run(core, plant, rng.choice([2, 10]))     # some racks confirmed empty, some not yet
    for rack in plant.racks:
        roll = rng.random()
        if roll < 0.2:
            plant.enter(rack)
        if rng.random() < 0.2:
            plant.ignite(rack, rng.choice(["smouldering", "flaming", "suppressed"]))
        if rng.random() < 0.2:
            plant.set(rack, temperature=rng.choice([30, 50, 70, 120]), smoke=rng.choice([0, 10, 30, 70]),
                      gas_agent=rng.choice([0, 1, 9]), oxygen=rng.choice([20.9, 18, 13]))
        if rng.random() < 0.1:
            plant.status[f"rack{rack}-{rng.choice(['top', 'bottom'])}-{rng.choice(['proximity', 'oxygen', 'smoke'])}"] = "stale"
        for kind in ACTUATOR_KINDS:
            if rng.random() < 0.15:
                plant.force(f"rack{rack}-{kind}", rng.randint(0, 1))
    plant.advance()
    snap = core.observer.poll()
    core.snapshot = snap
    core.belief = core.tracker.update(snap)
    return core, plant


def random_claims(rng, core, n):
    sources = ["agent", "human", "failsafe"]
    out = []
    for _ in range(n):
        rack = rng.randint(1, 10)
        out.append(new_claim(rng.choice(sources), f"rack{rack}-{rng.choice(ACTUATOR_KINDS)}", rng.randint(0, 1), "random",
                             created=rng.random()))
    return out


def life_state_violations(ev, state):
    out = set()
    for name in state:
        for rule in ev.violations_of(name, state, LIFE, types={"state"}):
            out.add((name, rule))
    return out


def test_target_never_adds_a_life_violation():
    rng = random.Random(7)
    for _ in range(CASES):
        core, _ = random_plant(rng)
        current = core.current()
        res = resolve(random_claims(rng, core, 25), core.belief, current, core.cfg, core.now())
        ev = Evaluator(core.belief, current, core.cfg)
        assert life_state_violations(ev, res.target) <= life_state_violations(ev, current)


def test_no_new_gas_on_a_rack_that_is_not_confirmed_empty():
    rng = random.Random(11)
    for _ in range(CASES):
        core, _ = random_plant(rng)
        current = core.current()
        res = resolve(random_claims(rng, core, 25), core.belief, current, core.cfg, core.now())
        for name, value in res.changes(current).items():
            if name.endswith("-gas_pump") and value == 1:
                assert core.belief.racks[int(name[4:].split("-")[0])].occupancy == EMPTY_CONFIRMED


def test_failsafe_claims_are_never_blocked():
    rng = random.Random(13)
    for _ in range(CASES):
        core, _ = random_plant(rng)
        current = core.current()
        want = desired(core.belief, current, core.cfg)
        claims = [new_claim("failsafe", n, w["value"], w["reason"], rack=w["rack"]) for n, w in want.items()]
        claims += random_claims(rng, core, 10)
        res = resolve(claims, core.belief, current, core.cfg, core.now())
        bad = [v for v in res.verdicts if v.source == "failsafe" and v.outcome == BLOCKED
               and v.claim_id in {c.id for c in claims[:len(want)]}]
        assert not bad, bad


def test_resolve_is_deterministic():
    rng = random.Random(17)
    for _ in range(40):
        core, _ = random_plant(rng)
        claims, current, now = random_claims(rng, core, 25), core.current(), core.now()
        a = resolve(claims, core.belief, current, core.cfg, now)
        b = resolve(list(reversed(claims)), core.belief, current, core.cfg, now)
        assert a.target == b.target
