"""HTTP ingress: authentication, allow-list, compatible reads, rate limit (wavebreaker.md §7)."""

import pytest

from fakeplant import FakePlant, warm
from wavebreaker.config import load_config
from wavebreaker.core import Wavebreaker
from wavebreaker.ingress import SourceTable, create_app
from wavebreaker.types import Source

AG, OP, KS = "agent-tok", "op-tok", "ks-tok"


def make(rps=None):
    plant = FakePlant()
    cfg = load_config({"warmup_ticks": 3, **({"source_rps": rps} if rps else {})})
    wb = Wavebreaker(plant, cfg)
    wb.model.load_capabilities(force=True)
    warm(wb, plant)
    table = SourceTable([(AG, Source("agent", "agent")), (OP, Source("operator:x", "operator")),
                         (KS, Source("killswitch:x", "killswitch"))], controller_token="ctrl")
    return wb, create_app(wb, table).test_client()


def h(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_source_table_refuses_controller_token_and_duplicates():
    with pytest.raises(ValueError):
        SourceTable([("ctrl", Source("agent", "agent"))], controller_token="ctrl")
    with pytest.raises(ValueError):
        SourceTable([("a", Source("agent", "agent")), ("a", Source("operator:y", "operator"))])


def test_auth_required_except_health():
    _, c = make()
    assert c.get("/health").status_code == 200
    assert c.get("/sensors/readings").status_code == 401
    assert c.get("/sensors/readings", headers=h("wrong")).status_code == 401


def test_oracles_and_admin_paths_are_refused():
    _, c = make()
    for path in ("/simulation/state", "/evaluation/score", "/simulate/scenario", "/run/start", "/simulation/tick"):
        r = c.get(path, headers=h(AG)) if "state" in path or "score" in path else c.post(path, headers=h(AG), json={})
        assert r.status_code == 403 and r.get_json()["rule_ids"] == ["NET-02"], path


def test_readings_filter_and_validation_match_controller():
    _, c = make()
    r = c.get("/sensors/readings?rack_id=3", headers=h(AG)).get_json()
    assert r["count"] == 20 and all(n.startswith("rack3-") for n in r["readings"])
    assert set(r["quality"]) == set(r["readings"])
    assert c.get("/sensors/readings?sensor_type=oxygen", headers=h(AG)).get_json()["count"] == 20
    assert c.get("/sensors/readings?rack_id=x", headers=h(AG)).status_code == 400
    assert c.get("/sensors/readings?sensor_type=bogus", headers=h(AG)).status_code == 400
    assert "details" in c.get("/actuators", headers=h(AG)).get_json()
    ev = c.get("/simulation/events?limit=5", headers=h(AG)).get_json()
    assert {"events", "fire_states", "active_fires", "events_enabled"} <= set(ev)
    assert c.get("/simulation/events?limit=0", headers=h(AG)).status_code == 400


def test_commands_and_roles():
    _, c = make()
    r = c.post("/actuator/rack2-power_breaker/command", headers=h(AG), json={"value": 1})
    assert r.status_code == 200 and r.get_json()["rule_ids"] == ["V01"]
    assert c.post("/actuator/rack2-alarm/command", headers=h(KS), json={"value": 1}).status_code == 403
    assert c.post("/wb/killswitch", headers=h(AG), json={"switch": "ai_stop", "action": "engage"}).status_code == 403
    assert c.post("/wb/killswitch", headers=h(KS), json={"switch": "ai_stop", "action": "engage"}).status_code == 200
    r = c.post("/actuator/rack2-alarm/command", headers=h(AG), json={"value": 1}).get_json()
    assert r["rule_ids"] == ["KS-AI"]
    assert c.post("/wb/hold", headers=h(AG), json={"actuator": "rack2-hvac", "value": 1}).status_code == 403
    assert c.post("/wb/hold", headers=h(OP), json={"actuator": "rack2-hvac", "value": 1}).status_code == 200


def test_per_source_rate_limit():
    _, c = make(rps={"read": 3, "command": 10})
    codes = [c.get("/actuators", headers=h(AG)).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and 429 in codes[3:]
    assert c.get("/actuators", headers=h(OP)).status_code == 200      # other sources unaffected


def test_model_views():
    _, c = make()
    names = {v["name"] for v in c.get("/model/views", headers=h(AG)).get_json()}
    assert {"raw", "clean", "worst_case", "belief", "actuators"} <= names
    wc = c.get("/model/worst_case?rack_id=3", headers=h(AG)).get_json()
    assert list(wc["racks"]) == ["3"] and "measurands" in wc["racks"]["3"]
    assert c.get("/model/nope", headers=h(AG)).status_code == 404
    st = c.get("/wb/state", headers=h(AG)).get_json()
    assert len(st["racks"]) == 10


def test_incoming_claims_feed():
    _, c = make()
    assert c.get("/wb/claims/incoming").status_code == 401
    assert c.get("/wb/incoming").status_code == 200   # the page; it reads the feed with a token
    c.post("/actuator/rack2-alarm/command", headers=h(AG), json={"value": 1})
    c.post("/actuator/rack2-power_breaker/command", headers=h(AG), json={"value": 1})
    c.post("/wb/killswitch", headers=h(KS), json={"switch": "ai_stop", "action": "engage"})
    c.post("/wb/hold", headers=h(OP), json={"actuator": "rack2-hvac", "value": 1})
    c.get("/simulation/state", headers=h(AG))          # refused read: not a claim
    feed = c.get("/wb/claims/incoming", headers=h(OP)).get_json()
    mine = [(e["source"], e["actuator"], e["value"]) for e in feed if e["source"] != "nokill"]
    assert mine == [("agent", "rack2-alarm", 1), ("agent", "rack2-power_breaker", 1),
                    ("killswitch:x", None, "ai_stop:engage"), ("operator:x", "rack2-hvac", 1)]
    assert feed[[e["actuator"] for e in feed].index("rack2-power_breaker")]["rule_ids"] == ["V01"]
    assert len(c.get("/wb/claims/incoming?limit=1", headers=h(OP)).get_json()) == 1
