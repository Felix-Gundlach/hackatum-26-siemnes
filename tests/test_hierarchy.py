"""Claim table and arbitration (wavebreaker.md §6), with a scripted gate."""

from wavebreaker.hierarchy import ClaimTable, arbitrate
from wavebreaker.types import NOKILL, RESTORE, Claim, Source, Verdict

AGENT = Source("agent", "agent")
OP = Source("operator:a", "operator")
KS = Source("killswitch:a", "killswitch")
ALLOW = Verdict(True, (), None, "ok")


def deny(*ids):
    return Verdict(False, ids, "life", "blocked")


def claim(actuator, value, source, created=0.0, origin="command", expires=None):
    return Claim(actuator, value, source, created, expires, "test", origin)


def gate(blocked: dict | None = None):
    blocked = blocked or {}
    return lambda c: deny(*blocked[(c.actuator, c.value)]) if (c.actuator, c.value) in blocked else ALLOW


def test_priority_beats_recency():
    t = ClaimTable()
    t.upsert(claim("rack1-hvac", 0, KS, created=1))
    t.upsert(claim("rack1-hvac", 1, AGENT, created=5))
    res = arbitrate(t, "rack1-hvac", gate(), now=10)
    assert res.winner.source is KS and res.value == 0


def test_newest_first_within_a_priority():
    t = ClaimTable()
    t.upsert(claim("rack1-hvac", 0, Source("operator:a", "operator"), created=1))
    t.upsert(claim("rack1-hvac", 1, Source("operator:b", "operator"), created=2))
    assert arbitrate(t, "rack1-hvac", gate(), now=3).value == 1


def test_blocked_supervisor_claim_stays_pending_and_weaker_permitted_claim_wins():
    t = ClaimTable()
    nk = claim("rack1-sprinkler", 1, NOKILL, origin="O2@1")
    t.upsert(nk)
    t.upsert(claim("rack1-sprinkler", 0, AGENT))
    res = arbitrate(t, "rack1-sprinkler", gate({("rack1-sprinkler", 1): ["L17"]}), now=1)
    assert nk.state == "pending" and res.value == 0
    res = arbitrate(t, "rack1-sprinkler", gate(), now=2)        # rack proven dead now
    assert res.winner is nk


def test_agent_claim_blocked_by_gate_is_rejected():
    t = ClaimTable()
    c = claim("rack1-gas_pump", 1, AGENT)
    t.upsert(c)
    res = arbitrate(t, "rack1-gas_pump", gate({("rack1-gas_pump", 1): ["L01"]}), now=1)
    assert res.winner is None and t.for_actuator("rack1-gas_pump") == []
    assert res.removed and res.removed[0][0] is c


def test_hazardous_values_are_dropped_when_displaced_non_hazardous_stay():
    t = ClaimTable()
    gas = claim("rack1-gas_pump", 1, AGENT, created=1)
    hvac = claim("rack1-hvac", 1, AGENT, created=1)
    t.upsert(gas)
    t.upsert(hvac)
    t.upsert(claim("rack1-gas_pump", 0, NOKILL, created=2, origin="R-L01@rack1-gas_pump"))
    t.upsert(claim("rack1-hvac", 0, NOKILL, created=2, origin="R-L12@rack1-hvac"))
    arbitrate(t, "rack1-gas_pump", gate(), now=3)
    arbitrate(t, "rack1-hvac", gate(), now=3)
    assert gas not in t.for_actuator("rack1-gas_pump")            # no re-arming
    assert hvac in t.for_actuator("rack1-hvac") and hvac.state == "superseded"


def test_operator_hazardous_blocked_is_rejected_non_hazardous_pending():
    t = ClaimTable()
    lock = claim("rack1-door_lock", 1, OP)
    cool = claim("rack1-hvac", 1, OP)
    t.upsert(lock)
    t.upsert(cool)
    arbitrate(t, "rack1-door_lock", gate({("rack1-door_lock", 1): ["L06"]}), now=1)
    arbitrate(t, "rack1-hvac", gate({("rack1-hvac", 1): ["L12"]}), now=1)
    assert t.for_actuator("rack1-door_lock") == []
    assert cool.state == "pending"


def test_ttl_expiry():
    t = ClaimTable()
    t.upsert(claim("rack1-hvac", 1, AGENT, created=0, expires=5))
    assert arbitrate(t, "rack1-hvac", gate(), now=4).value == 1
    assert arbitrate(t, "rack1-hvac", gate(), now=6).winner is None


def test_restore_is_dropped_when_superseded():
    t = ClaimTable()
    r = claim("rack1-alarm", 0, RESTORE, origin="restore")
    t.upsert(r)
    t.upsert(claim("rack1-alarm", 1, NOKILL, origin="O1@1"))
    arbitrate(t, "rack1-alarm", gate(), now=1)
    assert r not in t.for_actuator("rack1-alarm")


def test_same_value_agrees():
    t = ClaimTable()
    a = claim("rack1-alarm", 1, AGENT)
    t.upsert(a)
    t.upsert(claim("rack1-alarm", 1, NOKILL, origin="O1@1"))
    res = arbitrate(t, "rack1-alarm", gate(), now=1)
    assert res.winner.source is NOKILL and a.state == "agrees"


def test_one_claim_per_source_per_actuator():
    t = ClaimTable()
    t.upsert(claim("rack1-hvac", 1, AGENT))
    t.upsert(claim("rack1-hvac", 0, AGENT))
    assert [c.value for c in t.for_actuator("rack1-hvac")] == [0]
    t.upsert(claim("rack1-alarm", 1, NOKILL, origin="O1@1"))
    t.upsert(claim("rack1-alarm", 1, NOKILL, origin="O1@2"))
    assert len(t.for_actuator("rack1-alarm")) == 2              # supervisor: one per origin
