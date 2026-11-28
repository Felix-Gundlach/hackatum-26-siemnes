from conftest import make, run

from wavebreaker.model.belief import CLEARING, EMPTY_CONFIRMED, OCCUPIED, UNKNOWN


def test_empty_only_after_n_fresh_samples():
    core, plant = make(empty_confirm_samples=8)
    run(core, plant, 7)
    assert core.belief.racks[3].occupancy == CLEARING
    run(core, plant, 1)
    assert core.belief.racks[3].occupancy == EMPTY_CONFIRMED


def test_polling_faster_than_the_plant_does_not_count_twice():
    core, plant = make(empty_confirm_samples=8)
    for _ in range(20):          # same plant tick every time
        core.step()
    assert core.belief.racks[3].occupancy != EMPTY_CONFIRMED


def test_stale_proximity_is_unknown_and_restarts_the_streak(calm):
    core, plant = calm
    plant.status["rack3-top-proximity"] = "stale"
    run(core, plant)
    assert core.belief.racks[3].occupancy == UNKNOWN
    plant.status.clear()
    run(core, plant, 3)
    assert core.belief.racks[3].occupancy == CLEARING


def test_missing_proximity_counts_as_presence():
    core, plant = make()
    plant.status["rack2-top-proximity"] = plant.status["rack2-bottom-proximity"] = "missing"
    run(core, plant)
    rb = core.belief.racks[2]
    assert rb.occupancy == UNKNOWN and rb.presence_evidence


def test_entry_event_latches_occupancy(calm):
    core, plant = calm
    plant.enter(4)
    run(core, plant)
    assert core.belief.racks[4].occupancy == OCCUPIED and core.belief.racks[4].presence_evidence


def test_fire_inferred_from_sensors_without_events(calm):
    core, plant = calm
    plant.set(5, temperature=80, smoke=30)
    run(core, plant)
    assert core.belief.racks[5].fire_active and core.belief.racks[5].fire_inferred


def test_worst_of_top_and_bottom_with_stale_fallback(calm):
    core, plant = calm
    plant.set(6, temperature=70)
    run(core, plant)
    plant.set(6, temperature=30)
    plant.status["rack6-top-temperature"] = plant.status["rack6-bottom-temperature"] = "missing"
    run(core, plant)
    rb = core.belief.racks[6]
    assert rb.worst["temperature"] == 70  # last good value, not the missing one
    assert any("temperature:missing" in f for f in rb.sensor_faults)


def test_wet_latch_outlives_the_sprinkler(calm):
    core, plant = calm
    plant.force("rack7-sprinkler", 1)
    run(core, plant)
    plant.force("rack7-sprinkler", 0)
    run(core, plant, 5)
    assert core.belief.racks[7].wet_recent


def test_plant_reset_clears_held_claims(calm):
    core, plant = calm
    plant.ignite(2)
    run(core, plant)
    assert core.store.failsafe
    plant.fire.clear()
    plant.tick = 1  # new episode
    assert core.step()
    assert core.belief.tick == 1
    assert not core.guarantee.pending
