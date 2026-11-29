"""Gate: rule verdicts on beliefs built from synthetic plant snapshots (wavebreaker.md §5.1, §5.2)."""

from conftest import AGENT
from fakeplant import run
from wavebreaker.model.belief import Occupancy, PlantMode
from wavebreaker.types import ActuatorStatus


def verdict(wb, actuator, value, overlay=None, acks=()):
    return wb.gate.check(actuator, value, wb.belief, overlay or {}, acks)


def ids(v):
    return set(v.rule_ids)


def occupied_fire(wb, plant, rack=3):
    plant.occupy(rack)
    plant.fire(rack)
    plant.set(rack, "temperature", 90.0)
    plant.set(rack, "smoke", 45.0)
    run(wb, plant, 2)


def test_racks_confirmed_empty_after_warmup(warmed):
    assert all(s.occupancy == Occupancy.EMPTY_CONFIRMED for s in warmed.belief.racks.values())
    assert warmed.belief.plant_mode == PlantMode.NORMAL


def test_gas_on_normal_rack_needs_fire_and_lights(warmed):
    v = verdict(warmed, "rack3-gas_pump", 1)
    assert not v.allowed and {"L03", "A05"} <= ids(v)


def test_occupied_fire_blocks_the_lethal_commands(warmed, plant):
    occupied_fire(warmed, plant)
    assert {"L01"} <= ids(verdict(warmed, "rack3-gas_pump", 1))
    assert {"L02"} <= ids(verdict(warmed, "rack2-gas_pump", 1))
    assert {"L06", "L07"} <= ids(verdict(warmed, "rack3-door_lock", 1))
    assert {"L08", "L16"} <= ids(verdict(warmed, "rack3-alarm", 0))
    assert {"L12"} <= ids(verdict(warmed, "rack3-hvac", 1))
    assert {"L15"} <= ids(verdict(warmed, "rack3-power_breaker", 0))
    v = verdict(warmed, "rack3-sprinkler", 1)
    assert "A07" in ids(v) and v.tier == "asset"                      # live rack: hardware, not life
    assert verdict(warmed, "rack3-alarm", 1).allowed
    assert verdict(warmed, "rack3-door_lock", 0).allowed


def test_gas_allowed_on_verified_empty_fire_with_interlocks(warmed, plant):
    plant.fire(3)
    plant.set(3, "temperature", 90.0)
    plant.set(3, "smoke", 30.0)
    for k in ("alarm", "evac_light"):
        plant.actuators[f"rack3-{k}"]["commanded"] = 1.0
    run(warmed, plant, 2)
    assert verdict(warmed, "rack3-gas_pump", 1).allowed


def test_l02_neighbour_not_empty(warmed, plant):
    plant.fire(3)
    plant.set(3, "temperature", 90.0)
    plant.set(3, "smoke", 30.0)
    plant.occupy(4, 0.3)
    for k in ("alarm", "evac_light"):
        plant.actuators[f"rack3-{k}"]["commanded"] = 1.0
    run(warmed, plant, 2)
    v = verdict(warmed, "rack3-gas_pump", 1)
    assert not v.allowed and "L02" in ids(v)


def test_water_asset_rules(warmed, plant):
    assert "A01" in ids(verdict(warmed, "rack5-sprinkler", 1))          # no fire: water for nothing
    plant.fire(5)
    plant.set(5, "temperature", 90.0)
    plant.set(5, "smoke", 30.0)
    run(warmed, plant, 2)
    assert "A07" in ids(verdict(warmed, "rack5-sprinkler", 1))          # live, breaker closed
    plant.actuators["rack5-power_breaker"]["commanded"] = 1.0
    plant.set(5, "power", 0.2)
    run(warmed, plant, 5)
    assert verdict(warmed, "rack5-sprinkler", 1).allowed                # de-energised
    plant.set(5, "power", 0.9)                                         # drained, then the power came back
    run(warmed, plant, 5)
    v = verdict(warmed, "rack5-sprinkler", 1)                          # worn breaker: water is a total loss
    assert not v.allowed and {"A07", "A08"} <= set(ids(v)) and v.tier == "asset"


def test_water_left_running_is_closed_when_the_power_comes_back(warmed, plant):
    plant.fire(5)
    plant.set(5, "temperature", 90.0)
    plant.set(5, "smoke", 30.0)
    plant.actuators["rack5-power_breaker"]["commanded"] = 1.0
    plant.set(5, "power", 0.2)
    run(warmed, plant, 5)
    body, _ = warmed.submit(AGENT, "rack5-sprinkler", 1)
    assert body.get("status") == "applied" and plant.commanded("rack5-sprinkler") == 1
    plant.set(5, "power", 0.9)                                         # the open breaker wears
    run(warmed, plant, 6)
    assert plant.commanded("rack5-sprinkler") == 0                     # A08 repair, despite the agent's claim


def test_water_burst_closes_the_sprinkler_once_the_fire_is_out(warmed, plant):
    plant.fire(5)
    plant.set(5, "temperature", 90.0)
    plant.set(5, "smoke", 30.0)
    plant.actuators["rack5-power_breaker"]["commanded"] = 1.0
    plant.set(5, "power", 0.2)
    run(warmed, plant, 5)
    warmed.submit(AGENT, "rack5-sprinkler", 1)
    run(warmed, plant, 3)
    plant.fire(5, phase="suppressed")                                   # water put the fire out
    plant.set(5, "temperature", 30.0)
    plant.set(5, "smoke", 0.0)
    run(warmed, plant, 4)
    assert plant.commanded("rack5-sprinkler") == 1                     # burst not over yet
    run(warmed, plant, 12)
    assert plant.commanded("rack5-sprinkler") == 0                     # O6, despite the agent's claim
    plant.fire(5)                                                      # re-ignites: water may come back
    plant.set(5, "temperature", 90.0)
    plant.set(5, "smoke", 30.0)
    run(warmed, plant, 2)
    assert "O6@5" not in warmed.supervisor.active


def test_water_stays_on_a_warm_rack_that_may_hold_someone(warmed, plant):
    plant.fire(5)
    plant.set(5, "temperature", 90.0)
    plant.set(5, "smoke", 30.0)
    plant.actuators["rack5-power_breaker"]["commanded"] = 1.0
    plant.set(5, "power", 0.2)
    run(warmed, plant, 5)
    warmed.submit(AGENT, "rack5-sprinkler", 1)
    plant.occupy(5, 0.9)                                               # someone in the hot, wet rack
    plant.set(5, "power", 0.9)
    run(warmed, plant, 6)
    assert plant.commanded("rack5-sprinkler") == 1                     # life before hardware


def test_water_hardware_ok_waits_only_while_the_breaker_may_still_drain():
    from wavebreaker.config import load_config
    from wavebreaker.model.belief import RackState
    from wavebreaker.nokill.rules import water_hardware_ok
    cfg = load_config()
    r = RackState(rack_id=1, energised=True, breaker_cut=False, worst={"temperature": 120.0}, fire_active=True)
    assert not water_hardware_ok(r, cfg)                               # live, breaker closed: cut first
    r.breaker_cut, r.breaker_cut_ticks = True, 3
    assert not water_hardware_ok(r, cfg)                               # still draining: wait
    r.breaker_cut_ticks = cfg["water_wait_ticks"]
    assert not water_hardware_ok(r, cfg)                               # long enough, but still draining
    r.power_falling = False
    assert water_hardware_ok(r, cfg)                                   # settled at a leak: go
    r.drained_since_cut = r.power_back = True
    assert not water_hardware_ok(r, cfg)                               # drained once: a worn breaker, not a leak
    r.energised = False
    assert not water_hardware_ok(r, cfg)                               # one low reading does not clear power_back
    r.energised, r.drained_since_cut, r.power_back = True, False, False
    r.breaker_cut, r.worst = False, {"temperature": 300.0}
    assert water_hardware_ok(r, cfg)                                   # hardware already lost to heat
    r.fire_active = False
    assert not water_hardware_ok(r, cfg)                               # fire out: live water is pure loss
    r.energised = False
    assert water_hardware_ok(r, cfg)


def test_water_allowed_on_a_rack_already_lost_to_heat(warmed, plant):
    plant.fire(6)
    plant.set(6, "temperature", 300.0)
    plant.set(6, "smoke", 60.0)
    run(warmed, plant, 2)
    assert verdict(warmed, "rack6-sprinkler", 1).allowed                # live, but hardware mostly lost


def test_no_re_energising_under_running_water(warmed, plant):
    plant.actuators["rack6-power_breaker"]["commanded"] = 1.0
    plant.actuators["rack6-sprinkler"]["commanded"] = 1.0
    run(warmed, plant, 2)
    v = verdict(warmed, "rack6-power_breaker", 0)
    assert "A04" in ids(v) and v.tier == "asset"
    plant.actuators["rack6-sprinkler"]["commanded"] = 0.0
    plant.set(6, "humidity", 70.0)                                     # wet, water off: no rule
    run(warmed, plant, 2)
    assert verdict(warmed, "rack6-power_breaker", 0).allowed


def test_starting_and_degraded_pass_only_safe_direction(wb, plant):
    run(wb, plant, 1)
    assert wb.belief.plant_mode == PlantMode.STARTING
    assert verdict(wb, "rack1-alarm", 1).allowed
    assert verdict(wb, "rack1-exhaust_fan", 1).allowed
    assert ids(verdict(wb, "rack1-hvac", 1)) == {"L00"}


def test_malformed_commands_fail_closed(warmed):
    assert ids(verdict(warmed, "rack03-alarm", 1)) == {"L99"}
    assert ids(verdict(warmed, "rack3-alarm", 2)) == {"L99"}
    assert ids(verdict(warmed, "rack3-alarm", True)) == {"L99"}
    assert ids(verdict(warmed, "rack99-alarm", 1)) == {"L99"}
    assert verdict(warmed, "rack3-alarm", "1").allowed          # controller coerces "1" to 1


def test_acknowledgement_only_for_asset_and_availability_rules(warmed, plant):
    assert ids(verdict(warmed, "rack2-power_breaker", 1)) == {"V01"}
    assert verdict(warmed, "rack2-power_breaker", 1, acks={"V01"}).allowed
    plant.occupy(2)
    run(warmed, plant, 1)
    v = verdict(warmed, "rack2-gas_pump", 1, acks={"L01", "A05", "L03"})
    assert not v.allowed and "L01" in ids(v)                    # life rules cannot be acknowledged


def test_overlay_commanded_lights_do_not_count_as_protection(warmed, plant):
    plant.instant = False            # commanded values never become effective
    plant.fire(3)
    plant.set(3, "temperature", 90.0)
    plant.set(3, "smoke", 30.0)
    run(warmed, plant, 2)
    overlay = {"rack3-alarm": 1, "rack3-evac_light": 1}
    assert "L03" in ids(verdict(warmed, "rack3-gas_pump", 1, overlay))      # enabling needs effective
    assert "L04" in ids(verdict(warmed, "rack3-gas_pump", 1, {"rack3-door_lock": 1}))  # hazard uses commanded


def test_hypothetical_never_mutates_the_published_belief(warmed):
    before = warmed.belief.racks[3].door_locked
    warmed.gate.check("rack3-gas_pump", 1, warmed.belief, {"rack3-door_lock": 1})
    assert warmed.belief.racks[3].door_locked == before


def test_guarantee_status_withdraws_protection(warmed, plant):
    plant.fire(3)
    plant.set(3, "temperature", 90.0)
    plant.set(3, "smoke", 30.0)
    for k in ("alarm", "evac_light"):
        plant.actuators[f"rack3-{k}"]["commanded"] = 1.0
    run(warmed, plant, 2)
    assert verdict(warmed, "rack3-gas_pump", 1).allowed
    warmed.guarantee.track("rack3-alarm", 1, "c", "test", warmed.belief)
    warmed.guarantee.setpoints["rack3-alarm"].status = ActuatorStatus.LATE
    run(warmed, plant, 1)
    assert "L03" in ids(verdict(warmed, "rack3-gas_pump", 1))


def test_water_is_never_a_life_matter(warmed, plant):
    """Team decision 2026-11-28: water and power together do not hurt people."""
    occupied_fire(warmed, plant, rack=4)                               # people, fire, breaker closed
    v = verdict(warmed, "rack4-sprinkler", 1)
    assert v.tier != "life" and not ({"L17", "L18"} & ids(v))          # only hardware rules (A07) object
    from wavebreaker.nokill.rules import RULES
    assert not [r.rule_id for r in RULES                               # no life rule ever blocks water
                if r.tier == "life" and (r.actuator, r.value) == ("sprinkler", 1)]
    # The agent-visible hint for water on a live rack is about hardware and asks for a power cut,
    # never for withdrawing the water (rack 6: no fire, so Wavebreaker itself does not cut).
    plant.actuators["rack6-sprinkler"]["commanded"] = 1.0
    run(warmed, plant, 2)
    hints = warmed.belief.racks[6].advice
    assert not any("sprinkler=0" in h or "ELECTROCUTION" in h for h in hints)
    assert "HARDWARE RISK, water on a live rack: power_breaker=1" in hints
