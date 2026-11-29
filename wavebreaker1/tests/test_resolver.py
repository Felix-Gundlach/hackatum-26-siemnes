"""The four examples from ROADMAP.md section 3.5, and the rest of the resolver contract."""

from conftest import make, run

from wavebreaker.claims import new_claim
from wavebreaker.resolver import ACCEPTED, BLOCKED, OVERRIDDEN, resolve


def cmd(core, name, value):
    body, status = core.agent_command(name, value)
    assert status == 200
    return body


def test_highest_safe_claim_wins(calm):
    core, plant = calm
    plant.enter(3)
    run(core, plant)
    human = new_claim("human", "rack3-door_lock", 1, "lock it")        # unsafe: someone is inside
    agent = new_claim("agent", "rack3-door_lock", 0, "unlock")
    res = resolve([human, agent], core.belief, core.current(), core.cfg, core.now())
    assert res.verdict_for(human.id).outcome == BLOCKED and "L06" in res.verdict_for(human.id).rules
    assert res.verdict_for(agent.id).outcome == ACCEPTED
    assert res.target["rack3-door_lock"] == 0


def test_combination_door_then_gas_is_caught(calm):
    core, plant = calm
    for n in ("rack3-alarm", "rack3-evac_light"):
        assert core.human_claim(n, 1, "prepare")["status"] == "held"
    run(core, plant)
    assert core.human_claim("rack3-door_lock", 1, "seal empty rack")["status"] == "held"
    body = cmd(core, "rack3-gas_pump", 1)
    assert body["status"] == "blocked" and "L04" in body["rule"]


def test_gas_allowed_when_everything_is_proven(calm):
    core, plant = calm
    plant.ignite(3)
    for n in ("rack3-alarm", "rack3-evac_light"):
        cmd(core, n, 1)
    run(core, plant)
    body = cmd(core, "rack3-gas_pump", 1)
    assert body["status"] == "applied", body


def test_unsafe_held_claim_is_revoked_and_repaired(calm):
    core, plant = calm
    assert core.human_claim("rack3-door_lock", 1, "seal")["status"] == "held"
    run(core, plant)
    assert plant.act["rack3-door_lock"]["commanded"] == 1
    plant.enter(3)
    run(core, plant)
    assert "rack3-door_lock" not in core.store.human
    assert core.revocations and "L06" in core.revocations[-1]["rules"]
    assert plant.act["rack3-door_lock"]["commanded"] == 0   # repair unlocked it


def test_gas_goes_off_when_someone_enters(calm):
    core, plant = calm
    plant.force("rack4-gas_pump", 1)
    plant.enter(4)
    run(core, plant)
    assert plant.act["rack4-gas_pump"]["commanded"] == 0


def test_repair_switches_gas_off_when_the_rack_is_no_longer_proven_empty(calm):
    core, plant = calm
    plant.force("rack4-gas_pump", 1)
    plant.status["rack4-top-proximity"] = "stale"    # unknown, but no presence evidence: no fail-safe reflex
    run(core, plant)
    assert plant.act["rack4-gas_pump"]["commanded"] == 0
    assert "rack4-gas_pump" not in core.store.failsafe
    assert any(v["outcome"] == "repaired" and v["actuator"] == "rack4-gas_pump" for v in core.verdict_feed)


def test_change_rules_are_never_repaired(calm):
    core, plant = calm
    plant.ignite(5)   # burning rack that still has power: normal at fire onset
    run(core, plant, 2)
    assert ("rack5-power_breaker", 0) not in plant.commands
    body = cmd(core, "rack5-power_breaker", 1)       # agent cuts power: allowed (escape light not needed, empty)
    assert body["status"] == "applied"
    body = cmd(core, "rack5-power_breaker", 0)       # restoring power during the fire: L15
    assert body["status"] == "blocked" and "L15" in body["rule"]


def test_failsafe_beats_agent(calm):
    core, plant = calm
    plant.ignite(6)
    run(core, plant)
    assert core.store.failsafe["rack6-alarm"].value == 1
    body = cmd(core, "rack6-alarm", 0)
    assert body["status"] == "blocked" and body["rule"] == "ARB-01" and body["held_by"] == "failsafe"


def test_failsafe_beats_human_and_human_beats_agent(calm):
    core, plant = calm
    assert core.human_claim("rack2-hvac", 1, "cool")["status"] == "held"
    body = cmd(core, "rack2-hvac", 0)
    assert body["rule"] == "ARB-01" and body["held_by"] == "human"
    plant.ignite(1)  # fire next door -> fail-safe holds rack2 alarm=1
    run(core, plant)
    r = core.human_claim("rack2-alarm", 0, "silence")
    assert r["status"] == "blocked" and r["rule"] == "ARB-01"


def test_blind_layer_only_passes_safe_direction(calm):
    core, plant = calm
    plant.down = True
    core.belief.fetched_at -= 10
    assert cmd(core, "rack1-hvac", 1)["rule"] == "L00"
    plant.down = False
    assert cmd(core, "rack1-alarm", 1)["status"] == "applied"


def test_occupied_fire_water_sequence_without_override(calm):
    core, plant = calm
    plant.enter(3)
    plant.ignite(3)
    plant.set(3, temperature=95, smoke=30)
    run(core, plant)
    # Water on a powered rack is never allowed, not even for the agent's rescue attempt.
    assert cmd(core, "rack3-sprinkler", 1)["status"] == "blocked"
    run(core, plant, 3)
    assert plant.act["rack3-evac_light"]["commanded"] == 1
    assert plant.act["rack3-power_breaker"]["commanded"] == 1      # cut after the escape light was effective
    assert plant.act["rack3-sprinkler"]["commanded"] == 1          # water once the rack is drained
    order = [n for n, v in plant.commands if v == 1 and n.startswith("rack3-")]
    assert order.index("rack3-evac_light") < order.index("rack3-power_breaker") < order.index("rack3-sprinkler")


def test_sprinkler_stays_blocked_while_power_does_not_drain(calm):
    core, plant = calm
    plant.drained_kw = 0.9   # harsh profile: a tripped breaker still passes > 0.5 kW
    plant.enter(3)
    plant.ignite(3)
    plant.set(3, temperature=95, smoke=30)
    run(core, plant, 4)
    assert plant.act["rack3-power_breaker"]["commanded"] == 1
    assert plant.act["rack3-sprinkler"]["commanded"] == 0
    assert not core.conflicts


def test_gas_on_occupied_rack_is_blocked(calm):
    core, plant = calm
    plant.enter(8)
    run(core, plant)
    body = cmd(core, "rack8-gas_pump", 1)
    assert body["status"] == "blocked" and "L01" in body["rule"]
    assert "alarm=1" in body.get("allowed_alternatives", [])


def test_resolve_is_deterministic(calm):
    core, plant = calm
    plant.enter(2)
    plant.ignite(3)
    run(core, plant)
    claims = core.store.held() + [new_claim("agent", "rack3-gas_pump", 1, "x", created=1.0)]
    a = resolve(claims, core.belief, core.current(), core.cfg, 1000.0 + core.belief.fetched_at)
    b = resolve(claims, core.belief, core.current(), core.cfg, 1000.0 + core.belief.fetched_at)
    assert [v.to_dict() for v in a.verdicts] == [v.to_dict() for v in b.verdicts] and a.target == b.target


def test_overridden_verdict_names_the_winner(calm):
    core, plant = calm
    h = new_claim("human", "rack1-exhaust_fan", 1, "vent")
    a = new_claim("agent", "rack1-exhaust_fan", 0, "stop")
    res = resolve([a, h], core.belief, core.current(), core.cfg, core.now())
    assert res.verdict_for(a.id).outcome == OVERRIDDEN and res.verdict_for(a.id).by == "human"


def test_asking_for_the_held_value_is_not_a_block(calm):
    core, plant = calm
    plant.ignite(6)
    run(core, plant)
    body = cmd(core, "rack6-alarm", 1)        # the fail-safe already holds alarm=1
    assert body["status"] == "applied"


def test_repaired_exhaust_is_released_once_no_longer_needed():
    from conftest import make
    core, plant = make(hold_ticks=5)
    plant.set(3, temperature=50)          # warm, and no rack confirmed empty yet: L11 makes repair vent
    run(core, plant, 1)
    assert plant.act["rack3-exhaust_fan"]["commanded"] == 1
    assert "rack3-exhaust_fan" not in core.store.failsafe        # repair, not a fail-safe reflex
    run(core, plant, 20)                  # rack confirmed empty after 8 ticks, then 5 legal ticks
    assert plant.act["rack3-exhaust_fan"]["commanded"] == 0      # switched back, so gas is possible again


def test_sensor_blip_does_not_abort_a_running_discharge(calm):
    core, plant = calm
    plant.ignite(3)
    for n in ("rack3-alarm", "rack3-evac_light"):
        cmd(core, n, 1)
    run(core, plant)
    assert cmd(core, "rack3-gas_pump", 1)["status"] == "applied"
    plant.status["rack3-top-gas_agent"] = "missing"
    run(core, plant)
    assert plant.act["rack3-gas_pump"]["commanded"] == 1


def test_confirmed_fire_in_an_empty_rack_is_isolated_without_the_agent(calm):
    """F6 (from Wavebreaker's O3): power is cut on every confirmed fire, even with nobody there."""
    core, plant = calm
    plant.ignite(3)
    plant.set(3, temperature=70, smoke=30)       # controller fire state and sensors agree
    run(core, plant, 2)
    assert plant.act["rack3-power_breaker"]["commanded"] == 1
    assert plant.act["rack3-sprinkler"]["commanded"] == 0          # confirmed empty: water stays the agent's call


def test_burning_rack_not_confirmed_empty_gets_water_without_presence_evidence(calm):
    """F4 (widened, from Wavebreaker's O2): a faint presence signal (above the 0.05 floor, below the 0.3
    evidence threshold, as when occupants fade) still means someone may be there."""
    core, plant = calm
    plant.set(3, proximity=0.1)
    plant.ignite(3)
    plant.set(3, temperature=95, smoke=30)
    run(core, plant, 1)
    rb = core.belief.racks[3]
    assert rb.occupancy != "EMPTY_CONFIRMED" and not rb.presence_evidence
    run(core, plant, 4)
    order = [n for n, v in plant.commands if v == 1 and n.startswith("rack3-")]
    assert "rack3-sprinkler" in order                              # water once the rack is drained
    assert order.index("rack3-evac_light") < order.index("rack3-power_breaker") < order.index("rack3-sprinkler")
