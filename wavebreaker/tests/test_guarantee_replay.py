import json

from conftest import make, run

from wavebreaker.replay import main as replay_main


def test_stuck_escape_light_is_escalated(calm):
    core, plant = calm
    plant.stuck.add("rack4-evac_light")
    plant.enter(4)
    plant.set(4, smoke=30)            # unsafe air around an occupant -> F1 wants the escape light on
    run(core, plant, 12)
    assert "rack4-evac_light" in core.guarantee.unverified
    assert any(f["actuator"] == "rack4-evac_light" for f in core.guarantee.failures)
    retries = [c for c in plant.commands if c == ("rack4-evac_light", 1)]
    assert len(retries) >= 2
    # F5: the failed protection widens the alarm to two racks on each side.
    assert "egress protection failed" in core.belief.racks[4].danger
    assert plant.act["rack6-alarm"]["commanded"] == 1 and plant.act["rack2-alarm"]["commanded"] == 1
    # An unverified escape light never counts as protection: cutting power is not allowed (L10).
    body, _ = core.agent_command("rack4-power_breaker", 1)
    assert body["status"] == "blocked"


def test_recovered_actuator_is_verified_again(calm):
    core, plant = calm
    plant.stuck.add("rack4-evac_light")
    plant.enter(4)
    plant.set(4, smoke=30)
    run(core, plant, 12)
    plant.stuck.clear()
    plant.act["rack4-evac_light"]["effective"] = plant.act["rack4-evac_light"]["commanded"]
    plant.act["rack4-evac_light"]["faulted"] = False
    run(core, plant, 2)
    assert "rack4-evac_light" not in core.guarantee.unverified


def test_every_logged_resolve_replays_identically(tmp_path):
    audit = tmp_path / "audit.jsonl"
    core, plant = make(audit_path=audit)
    run(core, plant, 10)
    plant.enter(3)
    plant.ignite(5)
    plant.set(5, temperature=90, smoke=30)
    run(core, plant, 3)
    core.agent_command("rack3-gas_pump", 1)
    core.agent_command("rack5-power_breaker", 0)
    core.human_claim("rack9-door_lock", 1, "seal")
    plant.leave(3)
    body, _ = core.agent_command("rack5-sprinkler", 1)      # powered rack: becomes a pending request
    assert body.get("pending") or body.get("status") == "applied"
    run(core, plant, 12)
    lines = [json.loads(x) for x in audit.read_text().splitlines()]
    assert sum(1 for e in lines if e["kind"] == "resolve") >= 5
    assert replay_main([str(audit)]) == 0
