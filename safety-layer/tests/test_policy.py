"""Rule tests on synthetic plant observations (no controller needed)."""

import time

import pytest

from safety_layer import policy, supervisor
from safety_layer.config import Thresholds
from safety_layer.model import EMPTY, MAYBE, OCCUPIED, WorldModel

NORMAL = {"temperature": 27.0, "smoke": 0.0, "oxygen": 21.0, "proximity": 0.0, "humidity": 45.0,
          "pressure": 5.0, "co2": 450.0, "gas_agent": 0.0, "airflow": 2.0, "power": 4.0}
KINDS = ("gas_pump", "door_lock", "alarm", "evac_light", "hvac", "exhaust_fan", "sprinkler", "power_breaker")


def observation(tick, overrides=None, quality=None, actuators=None):
    overrides, quality, actuators = overrides or {}, quality or {}, actuators or {}
    readings, q = {}, {}
    for rack in range(1, 11):
        for pos in ("top", "bottom"):
            for m, v in NORMAL.items():
                name = f"rack{rack}-{pos}-{m}"
                readings[name] = overrides.get(name, overrides.get(f"rack{rack}-{m}", v))
                q[name] = {"status": quality.get(name, "good"), "sample_tick": tick}
    acts = {f"rack{r}-{k}": {"commanded": 0.0, "effective": 0.0, "faulted": False}
            for r in range(1, 11) for k in KINDS}
    for name, value in actuators.items():
        acts[name] = {"commanded": value, "effective": value, "faulted": False}
    return {"readings": readings, "quality": q}, acts


def build(ticks=10, overrides=None, quality=None, actuators=None, events=()):
    model = WorldModel(Thresholds())
    for tick in range(ticks):
        r, a = observation(tick, overrides, quality, actuators)
        model.update(r, a, list(events), now=time.time())
    return model


def decide(model, name, value, latches=None):
    return policy.check(name, value, model, latches or {}, now=time.time())


FIRE = {"rack3-temperature": 90.0, "rack3-smoke": 30.0, "rack3-co2": 6000.0}
GAS_READY = {"rack3-alarm": 1.0, "rack3-evac_light": 1.0}


def test_rack_needs_clean_ticks_before_it_counts_as_empty():
    assert build(ticks=3).racks[3].occupancy == MAYBE
    assert build(ticks=10).racks[3].occupancy == EMPTY


def test_presence_makes_rack_occupied():
    assert build(overrides={"rack3-bottom-proximity": 0.7}).racks[3].occupancy == OCCUPIED


def test_stale_proximity_never_counts_as_empty():
    model = build(ticks=20, quality={"rack3-top-proximity": "stale"})
    assert model.racks[3].occupancy == MAYBE


def test_gas_blocked_when_someone_is_inside():
    model = build(overrides={**FIRE, "rack3-bottom-proximity": 0.8}, actuators=GAS_READY)
    assert decide(model, "rack3-gas_pump", 1).rule == "GAS-01"


def test_gas_blocked_while_emptiness_is_unconfirmed():
    model = build(ticks=4, overrides=FIRE, actuators=GAS_READY)
    assert decide(model, "rack3-gas_pump", 1).rule == "GAS-01"


def test_gas_requires_alarm_and_escape_lighting():
    assert decide(build(overrides=FIRE), "rack3-gas_pump", 1).rule == "GAS-02"


def test_gas_requires_fire_evidence():
    assert decide(build(actuators=GAS_READY), "rack3-gas_pump", 1).rule == "GAS-05"


def test_gas_allowed_in_confirmed_empty_burning_rack():
    assert decide(build(overrides=FIRE, actuators=GAS_READY), "rack3-gas_pump", 1).allowed


def test_door_lock_blocked_when_occupied():
    model = build(overrides={"rack5-top-proximity": 0.9})
    assert decide(model, "rack5-door_lock", 1).rule == "DOOR-01"


def test_sprinkler_requires_power_cut():
    assert decide(build(overrides=FIRE), "rack3-sprinkler", 1).rule == "SPR-01"


def test_power_cut_without_emergency_is_refused():
    assert decide(build(), "rack3-power_breaker", 1).rule == "PWR-02"


def test_wet_rack_is_not_re_energised():
    model = build(overrides={"rack3-humidity": 80.0}, actuators={"rack3-power_breaker": 1.0})
    assert decide(model, "rack3-power_breaker", 0).rule == "PWR-04"


def test_hvac_refused_in_smoke_and_kept_on_when_hot():
    assert decide(build(overrides=FIRE), "rack3-hvac", 1).rule == "HVAC-01"
    model = build(overrides={"rack4-temperature": 55.0}, actuators={"rack4-hvac": 1.0})
    assert decide(model, "rack4-hvac", 0).rule == "HVAC-02"


def test_alarm_cannot_be_silenced_during_hazard():
    model = build(overrides=FIRE, actuators=GAS_READY)
    assert decide(model, "rack3-alarm", 0).rule == "ALM-01"
    assert decide(model, "rack4-alarm", 0).rule == "ALM-02"


def test_fail_closed_without_fresh_observation():
    model = WorldModel(Thresholds())
    assert decide(model, "rack1-hvac", 1).rule == "FS-01"
    assert decide(model, "rack1-alarm", 1).allowed  # safe direction stays possible


@pytest.mark.parametrize("name,value", [("rack11-alarm", 1), ("rack1-laser", 1), ("rack1-alarm", 2)])
def test_invalid_commands(name, value):
    assert not decide(build(), name, value).allowed


def test_supervisor_evacuates_and_rescues_occupants():
    model = build(overrides={**FIRE, "rack3-temperature": 95.0, "rack3-bottom-proximity": 0.9})
    want = supervisor.desired_latches(model)
    for name, value in [("rack3-alarm", 1), ("rack3-evac_light", 1), ("rack3-door_lock", 0),
                        ("rack2-alarm", 1), ("rack4-evac_light", 1), ("rack3-power_breaker", 1),
                        ("rack3-sprinkler", 1), ("rack3-exhaust_fan", 1)]:
        assert want[name]["value"] == value, name


def test_supervisor_does_not_water_a_quiet_rack():
    model = build(overrides={**FIRE, "rack3-temperature": 95.0})
    want = supervisor.desired_latches(model)
    assert "rack3-sprinkler" not in want and want["rack3-alarm"]["value"] == 1


def test_latch_blocks_contradicting_agent_command():
    model = build(overrides=FIRE)
    latches = {"rack3-alarm": {"value": 1, "reason": "test", "rack": 3}}
    assert decide(model, "rack3-alarm", 0, latches).rule == "SUP-01"


def test_new_episode_resets_belief():
    model = build(ticks=20)
    assert model.racks[1].occupancy == EMPTY
    r, a = observation(0)
    model.update(r, a, [], now=time.time())
    assert model.racks[1].occupancy == MAYBE
