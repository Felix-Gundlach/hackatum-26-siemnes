"""End-to-end behaviour of the Wavebreaker facade on an in-memory plant."""

from conftest import AGENT, KILL, OPERATOR
from fakeplant import FakePlant, run, warm
from wavebreaker.config import load_config
from wavebreaker.core import Wavebreaker
from wavebreaker.model.belief import PlantMode


def fire(plant, rack, temp=90.0, smoke=45.0, occupied=False):
    plant.fire(rack)
    plant.set(rack, "temperature", temp)
    plant.set(rack, "smoke", smoke)
    if occupied:
        plant.occupy(rack)


def order(plant, *actuators):
    first = {}
    for i, (a, v, _) in enumerate(plant.commands):
        if a in actuators and v == 1 and a not in first:
            first[a] = i
    return [a for a in sorted(first, key=first.get)]


def alerts(wb, name):
    return [a for a in wb.audit.alerts(200) if a.get("alert") == name]


def test_no_blind_protocol_at_start_but_fail_closed(wb, plant):
    run(wb, plant, 1)
    assert wb.belief.plant_mode == PlantMode.STARTING
    assert all(plant.commanded(f"rack{r}-alarm") == 0 for r in range(1, 11))   # lights stay as they are
    body, _ = wb.submit(AGENT, "rack1-hvac", 1)
    assert body["rule_ids"] == ["L00"]
    warm(wb, plant, 6)
    assert wb.belief.plant_mode == PlantMode.NORMAL


def test_occupied_fire_blocks_gas_and_starts_egress(warmed, plant):
    fire(plant, 3, occupied=True)
    run(warmed, plant, 1)
    body, status = warmed.submit(AGENT, "rack3-gas_pump", 1)
    assert status == 200 and body["status"] == "blocked" and "L01" in body["rule_ids"]
    for r in (2, 3, 4):
        assert plant.commanded(f"rack{r}-alarm") == 1 and plant.commanded(f"rack{r}-evac_light") == 1


def test_rescue_sequence_evac_then_cut_then_water(warmed, plant):
    plant.set(3, "temperature", 70.0)                        # pre-heat, so the trend projection settles
    run(warmed, plant, 5)
    fire(plant, 3, temp=70.0, occupied=True)                 # lethal band, not immediate
    run(warmed, plant, 3)
    assert plant.commanded("rack3-power_breaker") == 1
    assert plant.commanded("rack3-sprinkler") == 0          # hardware: wait for the drain
    plant.set(3, "power", 0.2)
    run(warmed, plant, 5)                                    # power is smoothed over 4 ticks
    assert plant.commanded("rack3-sprinkler") == 1
    assert order(plant, "rack3-evac_light", "rack3-power_breaker", "rack3-sprinkler") == \
        ["rack3-evac_light", "rack3-power_breaker", "rack3-sprinkler"]


def test_immediate_heat_gets_water_at_once_even_on_a_live_rack(warmed, plant):
    fire(plant, 3, temp=100.0, occupied=True)                # IMMEDIATE band: people before hardware
    run(warmed, plant, 1)
    assert plant.commanded("rack3-sprinkler") == 1


def test_water_continues_when_the_breaker_faults(warmed, plant):
    test_rescue_sequence_evac_then_cut_then_water(warmed, plant)
    plant.effective("rack3-power_breaker", 0.0, faulted=True)   # power comes back under water
    plant.set(3, "power", 3.0)
    run(warmed, plant, 1)
    assert plant.commanded("rack3-sprinkler") == 1             # water is human-safe: no repair stops it
    body, _ = warmed.submit(AGENT, "rack3-sprinkler", 0)
    assert "L14" in body["rule_ids"]                           # and nobody may withdraw it near people


def test_no_rearming_of_gas_after_someone_walks_in(warmed, plant):
    fire(plant, 3, smoke=30.0)
    run(warmed, plant, 3)                                    # O1 lights on, O3 isolates
    body, _ = warmed.submit(AGENT, "rack3-gas_pump", 1)
    assert body["status"] == "applied", body
    plant.advance()
    plant.occupy(3)
    run(warmed, plant, 1)
    assert plant.commanded("rack3-gas_pump") == 0            # R-L01 at once
    plant.occupy(3, 0.0)
    run(warmed, plant, 10)
    assert warmed.verified_empty(3)
    assert plant.commanded("rack3-gas_pump") == 0            # no re-arming


def test_ai_stop(warmed, plant):
    warmed.killswitch(KILL, "ai_stop", "engage")
    body, _ = warmed.submit(AGENT, "rack3-hvac", 1)
    assert body["rule_ids"] == ["KS-AI"]
    warmed.killswitch(KILL, "ai_stop", "reset")
    body, _ = warmed.submit(AGENT, "rack3-hvac", 1)
    assert body["status"] == "applied"


def test_rack_safe_acknowledges_v01_and_restores_lights(warmed, plant):
    body, _ = warmed.killswitch(KILL, "rack_safe", "engage", rack=2)
    assert body["status"] == "engaged"
    assert plant.commanded("rack2-power_breaker") == 1       # V01 acknowledged by the kill switch
    assert plant.commanded("rack2-alarm") == 1
    body, _ = warmed.submit(AGENT, "rack2-power_breaker", 0)
    assert body["rule_ids"] == ["HOLD"] and body["held_by"] == KILL.name
    warmed.killswitch(KILL, "rack_safe", "reset", rack=2)
    run(warmed, plant, 4)
    assert plant.commanded("rack2-alarm") == 0               # restored
    assert plant.commanded("rack2-power_breaker") == 1       # re-energising stays a user decision


def test_operator_hold_beats_agent_and_release(warmed, plant):
    body, _ = warmed.hold(OPERATOR, "rack4-hvac", 1)
    assert body["status"] == "applied" and body["claim_state"] == "winning"
    body, _ = warmed.submit(AGENT, "rack4-hvac", 0)
    assert body["rule_ids"] == ["HOLD"]
    warmed.release_hold(OPERATOR, "rack4-hvac")
    body, _ = warmed.submit(AGENT, "rack4-hvac", 0)
    assert body["status"] == "applied"


def test_operator_cannot_acknowledge_life_rules(warmed):
    body, status = warmed.hold(OPERATOR, "rack4-gas_pump", 1, ack_rules=["L01"])
    assert status == 400


def test_bypass_detected_and_tracked_setpoint_reasserted(warmed, plant):
    warmed.submit(AGENT, "rack5-hvac", 1)
    plant.advance()
    run(warmed, plant, 2)
    plant.actuators["rack5-hvac"]["commanded"] = 0.0          # someone writes around Wavebreaker
    plant.actuators["rack6-door_lock"]["commanded"] = 1.0
    run(warmed, plant, 1)
    assert alerts(warmed, "BYPASS")
    assert plant.commanded("rack5-hvac") == 1                 # standing claim re-asserted


def test_plant_reset_keeps_only_kill_switches(warmed, plant):
    warmed.killswitch(KILL, "rack_safe", "engage", rack=2)
    warmed.submit(AGENT, "rack7-hvac", 1)
    plant.tick = 0
    run(warmed, plant, 1)
    kinds = {c.source.kind for c in warmed.claims.all()}
    assert "agent" not in kinds and "killswitch" in kinds


def test_degraded_fails_closed(plant):
    wb = Wavebreaker(plant, load_config({"warmup_ticks": 3, "max_snapshot_age_s": 0.0}))
    warm(wb, plant)
    plant.down = True
    run(wb, plant, 1)
    assert wb.belief.plant_mode == PlantMode.DEGRADED
    assert wb.gate.check("rack1-hvac", 1, wb.belief).rule_ids == ("L00",)
    body, _ = wb.submit(AGENT, "rack1-hvac", 1)
    assert body["status"] == "blocked"
    plant.down = False
    run(wb, plant, 2)
    assert wb.belief.plant_mode == PlantMode.NORMAL


def test_kill_switch_persists_across_restart(plant, tmp_path):
    wb = Wavebreaker(plant, load_config({"warmup_ticks": 3}), state_dir=str(tmp_path))
    warm(wb, plant)
    wb.killswitch(KILL, "ai_stop", "engage")
    wb2 = Wavebreaker(plant, load_config({"warmup_ticks": 3}), state_dir=str(tmp_path))
    assert "ai_stop" in wb2.killswitches
    body, _ = wb2.submit(AGENT, "rack1-alarm", 1)
    assert body["rule_ids"] == ["KS-AI"]


def test_invalid_commands_mirror_the_controller(warmed):
    assert warmed.submit(AGENT, "rack3-alarm", 2)[1] == 400
    assert warmed.submit(AGENT, "rack3-nonsense", 1)[1] == 400
    assert warmed.submit(AGENT, "rack42-alarm", 1)[1] == 404


def test_decision_latency_budget(warmed):
    for i in range(50):
        warmed.submit(AGENT, f"rack{i % 10 + 1}-hvac", i % 2)
    lat = sorted(warmed.latencies_ms)
    assert lat[int(len(lat) * 0.99)] < 5.0


def test_purge_repair_does_not_oscillate(warmed, plant):
    plant.occupy(4)
    plant.set(4, "smoke", 30.0)                 # WARNING atmosphere around an occupant: L11
    run(warmed, plant, 2)
    assert plant.commanded("rack4-exhaust_fan") == 1
    plant.set(4, "smoke", 0.0)                  # purge works
    run(warmed, plant, 5)
    assert plant.commanded("rack4-exhaust_fan") == 1        # still held (hysteresis)
    flips = [v for a, v, _ in plant.writes("rack4-exhaust_fan")]
    assert flips.count(0) == 0


def test_no_immediate_live_water_without_presence_evidence(wb, plant):
    fire(plant, 3, temp=100.0)                               # hot fire right after a reset, nobody detected
    run(wb, plant, 4)
    assert not wb.verified_empty(3)
    assert plant.commanded("rack3-sprinkler") == 0           # waits for the drain: hardware


def test_a_proximity_blip_at_the_floor_does_not_trigger_live_water(warmed, plant):
    plant.set(3, "temperature", 100.0)
    run(warmed, plant, 5)
    fire(plant, 3, temp=100.0)
    plant.occupy(3, 0.05)                                    # noise-level blip, not a person
    run(warmed, plant, 1)
    assert plant.commanded("rack3-sprinkler") == 0
    plant.occupy(3, 0.8)                                     # a real occupant
    run(warmed, plant, 1)
    assert plant.commanded("rack3-sprinkler") == 1



def test_rescue_water_stops_when_the_rack_re_energises_after_the_fire(warmed, plant):
    test_rescue_sequence_evac_then_cut_then_water(warmed, plant)
    plant.fire_states.pop("rack3")                           # fire out
    plant.set(3, "temperature", 60.0)
    plant.set(3, "smoke", 0.0)
    plant.set(3, "power", 0.9)                               # breaker health decayed: live again
    run(warmed, plant, 6)
    assert plant.commanded("rack3-sprinkler") == 0           # water off before more hardware is lost
