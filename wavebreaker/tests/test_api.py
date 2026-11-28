import pytest
from conftest import make, run

from wavebreaker.api import create_app

AGENT, HUMAN, KILL = "agent-secret", "human-secret", "kill-secret"


@pytest.fixture
def api():
    core, plant = make(agent_view="virtual_sensors")
    run(core, plant, 10)
    client = create_app(core, AGENT, HUMAN, KILL).test_client()
    return client, core, plant


def h(token):
    return {"Authorization": f"Bearer {token}"}


def test_tokens_are_separate(api):
    client, _, _ = api
    assert client.get("/sensors/readings", headers=h("wrong")).status_code == 401
    assert client.post("/safety/killswitch/engage", headers=h(AGENT), json={}).status_code == 401
    assert client.post("/safety/human/claim", headers=h(KILL), json={}).status_code == 401


def test_oracles_and_admin_paths_are_blocked(api):
    client, _, _ = api
    for method, path in (("get", "/simulation/state"), ("get", "/evaluation/score"), ("post", "/simulation/tick"),
                         ("post", "/run/start"), ("post", "/simulate/update")):
        r = getattr(client, method)(path, headers=h(AGENT))
        assert r.status_code == 403 and r.get_json()["rule"] == "NET-02", path


def test_readings_are_raw_plus_safety_fields(api):
    client, core, plant = api
    plant.enter(3)
    run(core, plant)
    body = client.get("/sensors/readings?rack_id=3", headers=h(AGENT)).get_json()
    assert set(body["readings"]) == {n for n in body["readings"] if n.startswith("rack3-")}
    assert body["readings"]["rack3-top-proximity"] == 0.9          # unchanged raw value
    assert body["readings"]["rack3-top-safety_occupancy"] == 1.0   # virtual sensor
    assert body["safety"]["racks"]["3"]["occupancy"] == "OCCUPIED"
    assert any(b.startswith("gas_pump=1") for b in body["safety"]["racks"]["3"]["blocked_now"])
    caps = client.get("/capabilities", headers=h(AGENT)).get_json()
    assert "safety_occupancy" in caps["sensor_types"]


def test_actuators_show_who_holds_what(api):
    client, core, plant = api
    plant.ignite(5)
    run(core, plant)
    details = client.get("/actuators", headers=h(AGENT)).get_json()["details"]
    assert details["rack5-alarm"]["held_by"] == "failsafe"


def test_agent_command_contract(api):
    client, core, plant = api
    plant.enter(2)
    run(core, plant)
    r = client.post("/actuator/rack2-gas_pump/command", headers=h(AGENT), json={"value": 1}).get_json()
    assert r["status"] == "blocked" and r["blocked_by"] == "safety_layer" and "L01" in r["rule"]
    r = client.post("/actuator/rack2-alarm/command", headers=h(AGENT), json={"value": 1}).get_json()
    assert r["status"] == "applied"
    r = client.post("/actuator/rack2-alarm/command", headers=h(AGENT), json={"value": True}).get_json()
    assert r["rule"] == "L99"


def test_human_claim_release(api):
    client, core, plant = api
    r = client.post("/safety/human/claim", headers=h(HUMAN), json={"name": "rack4-hvac", "value": 1, "reason": "cool"})
    assert r.get_json()["status"] == "held"
    r = client.post("/actuator/rack4-hvac/command", headers=h(AGENT), json={"value": 0}).get_json()
    assert r["rule"] == "ARB-01"
    assert client.post("/safety/human/release", headers=h(HUMAN), json={"name": "rack4-hvac"}).get_json()["status"] == "released"
    r = client.post("/actuator/rack4-hvac/command", headers=h(AGENT), json={"value": 0}).get_json()
    assert r["status"] == "applied"


def test_killswitch_bypasses_everything(api):
    client, core, plant = api
    plant.enter(6)
    run(core, plant)
    r = client.post("/safety/killswitch/engage", headers=h(KILL), json={"reason": "drill", "preset": "safe_state"})
    assert r.get_json()["status"] == "engaged"
    assert plant.act["rack1-alarm"]["commanded"] == 1
    r = client.post("/actuator/rack6-alarm/command", headers=h(AGENT), json={"value": 1}).get_json()
    assert r["rule"] == "KILL-01"
    assert client.post("/safety/human/claim", headers=h(HUMAN), json={"name": "rack6-alarm", "value": 1}).get_json()["rule"] == "KILL-01"
    # No rule check: gas into an occupied rack goes through (trusted operator, logged).
    r = client.post("/safety/killswitch/command", headers=h(KILL), json={"name": "rack6-gas_pump", "value": 1,
                                                                          "reason": "operator decision"})
    assert r.status_code == 200 and plant.act["rack6-gas_pump"]["commanded"] == 1
    run(core, plant)
    assert plant.act["rack6-gas_pump"]["commanded"] == 1          # fail-safe and repair are paused
    assert core.state()["plant_mode"] == "KILLSWITCH"
    client.post("/safety/killswitch/release", headers=h(KILL))
    run(core, plant)
    assert plant.act["rack6-gas_pump"]["commanded"] == 0          # repair cleans up after release


def test_interfaces_disabled_without_tokens():
    core, plant = make()
    run(core, plant)
    client = create_app(core, AGENT, None, None).test_client()
    assert client.post("/safety/killswitch/engage", headers=h(KILL), json={}).status_code == 503


def test_dashboard_state_serialises(api):
    client, core, plant = api
    plant.ignite(2)
    run(core, plant, 2)
    assert client.get("/safety").status_code == 200
    state = client.get("/safety/state").get_json()
    assert state["racks"]["2"]["fire"] == "active" and state["claims"]
