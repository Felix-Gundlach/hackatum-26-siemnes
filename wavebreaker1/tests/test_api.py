import pytest
from conftest import make, run

from wavebreaker.actors import Actor, ActorConfigError, ActorRegistry, actors_from_env, load_actors
from wavebreaker.api import create_app

AGENT, HUMAN, KILL = "agent-secret-0123456", "human-secret-0123456", "kill-secret-01234567"
LEAD = "lead-secret-01234567"


def registry(*extra: Actor) -> ActorRegistry:
    return ActorRegistry([Actor("hermes", "agent", 0, AGENT), Actor("operator", "supervisor", 10, HUMAN),
                          Actor("stop", "killswitch", None, KILL), *extra])


@pytest.fixture
def api():
    core, plant = make(agent_view="virtual_sensors")
    run(core, plant, 10)
    client = create_app(core, registry(Actor("shift-lead", "supervisor", 20, LEAD))).test_client()
    return client, core, plant


def h(token):
    return {"Authorization": f"Bearer {token}"}


def test_role_comes_from_the_token_not_the_request(api):
    client, core, _ = api
    assert client.get("/sensors/readings", headers=h("wrong")).status_code == 401
    assert client.post("/safety/command", headers=h("wrong"), json={"name": "rack1-alarm", "value": 1}).status_code == 401
    assert client.get("/safety/whoami", headers=h(AGENT)).get_json() == {"name": "hermes", "role": "agent", "priority": 0}
    assert client.post("/safety/killswitch", headers=h(AGENT), json={"action": "engage"}).status_code == 403
    assert client.post("/safety/killswitch", headers=h(HUMAN), json={"action": "engage"}).status_code == 403
    assert client.post("/safety/release", headers=h(AGENT), json={"name": "rack1-hvac"}).status_code == 403
    # A priority in the body is ignored: the agent's command stays one-shot at priority 0.
    r = client.post("/safety/command", headers=h(AGENT), json={"name": "rack1-hvac", "value": 1, "priority": 999})
    assert r.get_json()["status"] == "applied" and not core.store.human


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
    r = client.post("/safety/command", headers=h(HUMAN), json={"name": "rack4-hvac", "value": 1, "reason": "cool"})
    assert r.get_json()["status"] == "held" and r.get_json()["claim"]["owner"] == "operator"
    r = client.post("/actuator/rack4-hvac/command", headers=h(AGENT), json={"value": 0}).get_json()
    assert r["rule"] == "ARB-01"
    assert client.post("/safety/release", headers=h(HUMAN), json={"name": "rack4-hvac"}).get_json()["status"] == "released"
    r = client.post("/safety/command", headers=h(AGENT), json={"name": "rack4-hvac", "value": 0}).get_json()
    assert r["status"] == "applied"


def test_supervisor_ranks(api):
    client, core, plant = api
    lead = client.post("/safety/command", headers=h(LEAD), json={"name": "rack4-hvac", "value": 1, "reason": "lead"})
    assert lead.get_json()["status"] == "held"
    # The lower supervisor can neither take over nor release the lead's hold ...
    r = client.post("/safety/command", headers=h(HUMAN), json={"name": "rack4-hvac", "value": 0}).get_json()
    assert r["rule"] == "ARB-01" and r["held_by"] == "shift-lead"
    assert client.post("/safety/release", headers=h(HUMAN), json={"name": "rack4-hvac"}).get_json()["rule"] == "ARB-01"
    # ... but the lead can take over the lower supervisor's hold.
    client.post("/safety/release", headers=h(LEAD), json={"name": "rack4-hvac"})
    client.post("/safety/command", headers=h(HUMAN), json={"name": "rack4-hvac", "value": 1})
    r = client.post("/safety/command", headers=h(LEAD), json={"name": "rack4-hvac", "value": 0}).get_json()
    assert r["status"] == "held" and core.store.human["rack4-hvac"].owner == "shift-lead"


def test_killswitch_bypasses_everything(api):
    client, core, plant = api
    plant.enter(6)
    run(core, plant)
    r = client.post("/safety/command", headers=h(KILL), json={"name": "rack6-gas_pump", "value": 1})
    assert r.status_code == 409                                     # engage first
    r = client.post("/safety/killswitch", headers=h(KILL), json={"action": "engage", "reason": "drill",
                                                                  "preset": "safe_state"})
    assert r.get_json()["status"] == "engaged"
    assert plant.act["rack1-alarm"]["commanded"] == 1
    r = client.post("/actuator/rack6-alarm/command", headers=h(AGENT), json={"value": 1}).get_json()
    assert r["rule"] == "KILL-01"
    assert client.post("/safety/command", headers=h(HUMAN), json={"name": "rack6-alarm", "value": 1}).get_json()["rule"] == "KILL-01"
    # No rule check: gas into an occupied rack goes through (trusted operator, logged).
    r = client.post("/safety/command", headers=h(KILL), json={"name": "rack6-gas_pump", "value": 1,
                                                               "reason": "operator decision"})
    assert r.status_code == 200 and plant.act["rack6-gas_pump"]["commanded"] == 1
    run(core, plant)
    assert plant.act["rack6-gas_pump"]["commanded"] == 1          # fail-safe and repair are paused
    assert core.state()["plant_mode"] == "KILLSWITCH"
    client.post("/safety/killswitch", headers=h(KILL), json={"action": "release"})
    run(core, plant)
    assert plant.act["rack6-gas_pump"]["commanded"] == 0          # repair cleans up after release


def test_actors_from_env_keep_the_old_setup():
    reg = actors_from_env({"AGENT_TOKEN": AGENT, "KILLSWITCH_TOKEN": KILL}, controller_token="controller-token-0123")
    assert [(a.name, a.role) for a in reg.actors] == [("agent", "agent"), ("killswitch", "killswitch")]
    core, plant = make()
    run(core, plant)
    client = create_app(core, reg).test_client()
    assert client.post("/safety/release", headers=h(HUMAN), json={}).status_code == 401   # no supervisor configured
    fallback = actors_from_env({}, controller_token="controller-token-0123")
    assert fallback.actors[0].token == "controller-token-0123" and fallback.warnings


def test_actor_file(tmp_path):
    f = tmp_path / "actors.yaml"
    f.write_text("actors:\n"
                 "  - {name: hermes, role: agent, priority: 0, token_env: A}\n"
                 "  - {name: lead, role: supervisor, priority: 20, token_env: S}\n"
                 "  - {name: stop, role: killswitch, token_env: K}\n")
    reg = load_actors(f, {"A": AGENT, "S": HUMAN, "K": KILL})
    assert reg.by_token(HUMAN).public() == {"name": "lead", "role": "supervisor", "priority": 20}
    assert reg.by_token("nope") is None


@pytest.mark.parametrize("actors, env, message", [
    ("- {name: a, role: agent, priority: 30, token_env: A}\n- {name: s, role: supervisor, priority: 20, token_env: S}",
     {"A": AGENT, "S": HUMAN}, "below every supervisor"),
    ("- {name: s, role: supervisor, priority: 1000, token_env: S}", {"S": HUMAN}, "fail-safe"),
    ("- {name: k, role: killswitch, priority: 5, token_env: K}", {"K": KILL}, "no priority"),
    ("- {name: a, role: agent, token_env: A}\n- {name: b, role: agent, token_env: B}", {"A": AGENT, "B": AGENT},
     "own token"),
    ("- {name: a, role: agent, token_env: A}", {"A": "short"}, "16 characters"),
    ("- {name: a, role: agent, token_env: A}", {}, "not set"),
    ("- {name: a, role: agent, token: inline-secret-0123456}", {}, "unknown keys"),
    ("- {name: a, role: robot, token_env: A}", {"A": AGENT}, "role must be"),
])
def test_actor_file_is_checked_at_startup(tmp_path, actors, env, message):
    f = tmp_path / "actors.yaml"
    f.write_text("actors:\n" + "\n".join("  " + line for line in actors.split("\n")) + "\n")
    with pytest.raises(ActorConfigError, match=message):
        load_actors(f, env)


def test_dashboard_state_serialises(api):
    client, core, plant = api
    plant.ignite(2)
    run(core, plant, 2)
    assert client.get("/safety").status_code == 200
    state = client.get("/safety/state").get_json()
    assert state["racks"]["2"]["fire"] == "active" and state["claims"]
