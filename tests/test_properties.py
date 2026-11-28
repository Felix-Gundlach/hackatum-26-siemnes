"""Property tests (wavebreaker.md §13.2)."""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conftest import AGENT, KILL, OPERATOR
from fakeplant import FakePlant, warm
from wavebreaker.config import load_config
from wavebreaker.core import Wavebreaker
from wavebreaker.model.belief import Atmosphere, Occupancy, RackMode, RackState
from wavebreaker.nokill.known_conflicts import is_known
from wavebreaker.nokill.rules import ACKNOWLEDGEABLE, RULES_BY_COMMAND, RuleContext
from wavebreaker.types import ACTUATOR_TYPES, is_hazardous

CFG = load_config()
maybe_float = lambda lo, hi: st.one_of(st.none(), st.floats(lo, hi, allow_nan=False))  # noqa: E731


@st.composite
def rack_states(draw, rack_id=5):
    s = RackState(rack_id=rack_id)
    s.mode = draw(st.sampled_from(list(RackMode)))
    s.occupancy = draw(st.sampled_from(list(Occupancy)))
    s.atmosphere = draw(st.sampled_from(list(Atmosphere)))
    worst = {"temperature": draw(maybe_float(15, 500)), "smoke": draw(maybe_float(0, 90)),
             "co2": draw(maybe_float(300, 60000)), "gas_agent": draw(maybe_float(0, 25)),
             "oxygen": draw(maybe_float(5, 21))}
    s.worst, s.projected = worst, dict(worst)
    s.sensor_faults = draw(st.lists(st.sampled_from(["top-proximity:stale", "bottom-oxygen:missing",
                                                     "top-gas_agent:stale", "top-smoke:stale"]), max_size=2))
    for f in ("fire_active", "fire_residual", "gas_discharging", "agent_present", "water_on", "wet",
              "breaker_open", "energised", "exhaust_on", "hvac_on", "alarm_on", "evac_on", "door_locked"):
        setattr(s, f, draw(st.booleans()))
    s.power_kw = draw(maybe_float(0, 12))
    s.humidity = draw(maybe_float(10, 90))
    return s


@st.composite
def neighbourhoods(draw):
    s = draw(rack_states())
    ns = []
    for rid in draw(st.sampled_from([[4], [6], [4, 6], []])):
        n = RackState(rack_id=rid, occupancy=draw(st.sampled_from(list(Occupancy))),
                      fire_active=draw(st.booleans()))
        n.worst = {"smoke": draw(maybe_float(0, 90))}
        ns.append(n)
    return s, ns


@settings(max_examples=1500, deadline=None)
@given(neighbourhoods())
def test_every_actuator_keeps_a_permitted_value_or_a_known_conflict(case):
    rack, neighbours = case
    ctx = RuleContext(rack, neighbours, CFG)
    for kind in ACTUATOR_TYPES:
        blocks = {}
        for value in (0, 1):
            blocks[value] = {r.rule_id for r in RULES_BY_COMMAND.get((kind, value), ())
                             if r.tier == "life" and r.check(ctx)}
        if blocks[0] and blocks[1]:
            assert is_known(kind, blocks[1], blocks[0]), (kind, blocks, rack.to_dict())


def test_safe_direction_values_are_never_blocked_by_life_rules():
    from wavebreaker.types import SAFE_DIRECTION
    for kind, value in SAFE_DIRECTION:
        assert not [r for r in RULES_BY_COMMAND.get((kind, value), ()) if r.tier == "life"], (kind, value)


# -- random multi-source simulations ---------------------------------------------------------------
event = st.one_of(
    st.tuples(st.just("occupy"), st.integers(1, 10), st.sampled_from([0.0, 0.04, 0.3, 1.0])),
    st.tuples(st.just("fire"), st.integers(1, 10), st.sampled_from(["flaming", "smouldering", "suppressed", "none"])),
    st.tuples(st.just("temp"), st.integers(1, 10), st.sampled_from([25.0, 50.0, 90.0, 130.0])),
    st.tuples(st.just("smoke"), st.integers(1, 10), st.sampled_from([0.0, 10.0, 30.0, 70.0])),
    st.tuples(st.just("power"), st.integers(1, 10), st.sampled_from([0.2, 0.9, 4.0])),
    st.tuples(st.just("humidity"), st.integers(1, 10), st.sampled_from([45.0, 70.0])),
    st.tuples(st.just("agent_gas"), st.integers(1, 10), st.sampled_from([0.0, 5.0, 12.0])),
    st.tuples(st.just("stale"), st.integers(1, 10), st.sampled_from(["proximity", "oxygen", "temperature"])),
    st.tuples(st.just("fault"), st.integers(1, 10), st.sampled_from(["alarm", "evac_light", "power_breaker"])),
    st.tuples(st.just("cmd"), st.sampled_from(["agent", "operator"]), st.integers(1, 10),
              st.sampled_from(ACTUATOR_TYPES), st.integers(0, 1)),
    st.tuples(st.just("ks"), st.sampled_from(["ai_stop", "rack_safe", "plant_safe"]), st.integers(1, 10),
              st.sampled_from(["engage", "reset"])),
    st.tuples(st.just("bypass"), st.integers(1, 10), st.sampled_from(ACTUATOR_TYPES), st.integers(0, 1)),
    st.tuples(st.just("tick")),
)


def apply_event(plant, wb, ev, submitted):
    kind = ev[0]
    if kind == "occupy":
        plant.occupy(ev[1], ev[2])
    elif kind == "fire":
        if ev[2] == "none":
            plant.fire_states.pop(f"rack{ev[1]}", None)
        else:
            plant.fire(ev[1], ev[2])
    elif kind in ("temp", "smoke", "power", "humidity", "agent_gas"):
        name = {"temp": "temperature", "agent_gas": "gas_agent"}.get(kind, kind)
        plant.set(ev[1], name, ev[2])
    elif kind == "stale":
        plant.set_quality(ev[1], ev[2], "stale")
    elif kind == "fault":
        plant.effective(f"rack{ev[1]}-{ev[2]}", 0.0, faulted=True)
    elif kind == "cmd":
        src = AGENT if ev[1] == "agent" else OPERATOR
        actuator, value = f"rack{ev[2]}-{ev[3]}", ev[4]
        submitted.add((src.name, actuator, value))
        wb.submit(src, actuator, value)
    elif kind == "ks":
        wb.killswitch(KILL, ev[1], ev[3], ev[2] if ev[1] == "rack_safe" else None)
    elif kind == "bypass":
        plant.actuators[f"rack{ev[1]}-{ev[2]}"]["commanded"] = float(ev[3])
    elif kind == "tick":
        wb.step()
        plant.advance()
        for name, status in list(plant.status.items()):
            if status != "good":
                plant.status[name] = "good"
        for d in plant.actuators.values():
            d["faulted"] = False
        submitted.clear()


@settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(event, min_size=5, max_size=60))
def test_no_write_violates_a_life_rule_and_hazards_never_rearm(events):
    plant = FakePlant()
    wb = Wavebreaker(plant, load_config({"warmup_ticks": 3}))
    wb.model.load_capabilities(force=True)
    warm(wb, plant, 8)
    submitted: set[tuple[str, str, int]] = set()
    violations = []
    real_write = wb._write

    def checked_write(claim, belief):
        overlay = {a: v for a, v in wb._overlay().items() if a != claim.actuator}
        v = wb.gate.check(claim.actuator, claim.value, belief, overlay, ACKNOWLEDGEABLE, life_only=True)
        if not v.allowed:
            violations.append(("life", claim.to_dict(), v.rule_ids))
        if claim.source.kind in ("agent", "operator") and is_hazardous(claim.actuator, claim.value) \
                and (claim.source.name, claim.actuator, claim.value) not in submitted:
            violations.append(("rearm", claim.to_dict()))
        return real_write(claim, belief)

    wb._write = checked_write
    for ev in events:
        apply_event(plant, wb, ev, submitted)
    wb.step()
    assert not violations, violations
