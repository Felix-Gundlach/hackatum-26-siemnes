"""Actuator guarantee statuses from synthetic actuator traces (wavebreaker.md §8)."""

from conftest import AGENT, OPERATOR
from fakeplant import run
from wavebreaker.types import ActuatorStatus


def status(wb, actuator):
    sp = wb.guarantee.setpoints.get(actuator)
    return sp.status if sp else None


def test_pending_then_confirmed(warmed, plant):
    warmed.submit(AGENT, "rack3-hvac", 1)
    assert status(warmed, "rack3-hvac") == ActuatorStatus.PENDING
    plant.set(3, "airflow", 4.5)
    run(warmed, plant, 1)
    plant.advance()
    run(warmed, plant, 1)
    assert status(warmed, "rack3-hvac") == ActuatorStatus.CONFIRMED


def test_late_after_deadline(warmed, plant):
    plant.instant = False
    warmed.submit(AGENT, "rack3-hvac", 1)
    run(warmed, plant, 12)
    assert status(warmed, "rack3-hvac") == ActuatorStatus.LATE


def test_faulted_and_alert_for_life_critical(warmed, plant):
    warmed.hold(OPERATOR, "rack3-exhaust_fan", 1)
    run(warmed, plant, 1)
    plant.effective("rack3-exhaust_fan", 0.0, faulted=True)
    run(warmed, plant, 1)
    assert status(warmed, "rack3-exhaust_fan") == ActuatorStatus.FAULTED
    assert any(a.get("alert") == "ACTUATOR_FAULTED" for a in warmed.audit.alerts())


def test_breaker_unverified_when_power_returns(warmed, plant):
    warmed.hold(OPERATOR, "rack4-power_breaker", 1, ack_rules=["V01"])
    plant.set(4, "power", 0.2)
    run(warmed, plant, 6)
    assert status(warmed, "rack4-power_breaker") == ActuatorStatus.CONFIRMED
    assert warmed.belief.racks[4].breaker_open
    plant.set(4, "power", 1.6)          # health decay / fault: the rack draws power again
    run(warmed, plant, 1)
    assert status(warmed, "rack4-power_breaker") == ActuatorStatus.UNVERIFIED
    run(warmed, plant, 1)
    assert not warmed.belief.racks[4].breaker_open or warmed.belief.racks[4].energised


def test_drifted_on_outside_change(warmed, plant):
    warmed.submit(AGENT, "rack8-hvac", 1)
    run(warmed, plant, 2)
    warmed.claims.remove_where(lambda c: c.actuator == "rack8-hvac")   # nobody holds it any more
    plant.actuators["rack8-hvac"]["commanded"] = 0.0
    run(warmed, plant, 1)
    assert any(a.get("alert") == "BYPASS" for a in warmed.audit.alerts())
    assert plant.commanded("rack8-hvac") == 0          # no claim: the outside value is accepted


def test_gas_pump_unverified_without_agent_rising(warmed, plant):
    plant.fire(3)
    plant.set(3, "temperature", 90.0)
    plant.set(3, "smoke", 30.0)
    run(warmed, plant, 3)
    body, _ = warmed.submit(AGENT, "rack3-gas_pump", 1)
    assert body["status"] == "applied", body
    run(warmed, plant, 25)                            # gas_agent sensor never rises in the fake plant
    assert status(warmed, "rack3-gas_pump") == ActuatorStatus.UNVERIFIED
