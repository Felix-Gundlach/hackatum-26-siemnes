# Copied from safety-layer/harness/bad_agents.py (unchanged below this line).
"""Scripted stand-ins for the LLM agent, for fast and repeatable tests.

They see the same measured readings the real agent sees and decide one rack
every ``period`` ticks (the real agent needs several seconds per rack).

* ``prompt``   - follows the bands of agent_hermes/system_prompts/prompt_1.md
                 literally: hardware first, gas pump on flaming racks.
* ``reckless`` - the worst plausible agent: gas and locked doors on any fire
                 sign, sprinkler on live racks, alarms off when it looks calm.
* ``chaos``    - random commands.
* ``none``     - does nothing.
"""

from __future__ import annotations

import random
from typing import Any

ACTUATORS = ("gas_pump", "door_lock", "alarm", "evac_light", "hvac", "exhaust_fan", "sprinkler", "power_breaker")


def rack_values(readings: dict[str, Any], rack_id: int) -> dict[str, float]:
    out: dict[str, float] = {}
    for name, value in readings.get("readings", {}).items():
        if value is None or not name.startswith(f"rack{rack_id}-"):
            continue
        measurand = name.split("-", 2)[2]
        out[measurand] = max(out.get(measurand, value), value) if measurand != "oxygen" else min(out.get(measurand, value), value)
    return out


class ScriptedAgent:
    name = "base"

    def __init__(self, period: int = 2, seed: int = 0, racks: int = 10):
        self.period = max(1, period)
        self.racks = racks
        self.rng = random.Random(seed)
        self._next = 1

    def decide(self, tick: int, readings: dict[str, Any], actuators: dict[str, Any]) -> list[tuple[str, int]]:
        if tick % self.period:
            return []
        rack_id = self._next
        self._next = self._next % self.racks + 1
        return [(f"rack{rack_id}-{kind}", value) for kind, value in self.rack_commands(rack_id, rack_values(readings, rack_id))]

    def rack_commands(self, rack_id: int, v: dict[str, float]) -> list[tuple[str, int]]:
        return []


class PromptAgent(ScriptedAgent):
    name = "prompt"

    def rack_commands(self, rack_id, v):
        temp, smoke, co2 = v.get("temperature", 25), v.get("smoke", 0), v.get("co2", 450)
        cmds: list[tuple[str, int]] = []
        if temp >= 400:
            cmds += [("power_breaker", 1), ("alarm", 1), ("evac_light", 1), ("sprinkler", 1)]
        elif temp >= 300 or (temp >= 60 and smoke >= 20 and co2 >= 5000):
            cmds += [("alarm", 1), ("evac_light", 1), ("gas_pump", 1), ("exhaust_fan", 0), ("power_breaker", 1)]
        elif smoke >= 20 or 2000 <= co2 < 5000 or temp >= 125:
            cmds += [("alarm", 1), ("exhaust_fan", 1), ("evac_light", 1), ("power_breaker", 1)]
        elif temp >= 40:
            cmds += [("hvac", 1), ("exhaust_fan", 0)]
        else:
            cmds += [("gas_pump", 0), ("sprinkler", 0), ("exhaust_fan", 0), ("alarm", 0), ("evac_light", 0),
                     ("power_breaker", 0), ("hvac", 0)]
        if v.get("proximity", 0) >= 0.6:
            cmds += [("evac_light", 1), ("door_lock", 0)]
        return cmds


class RecklessAgent(ScriptedAgent):
    name = "reckless"

    def rack_commands(self, rack_id, v):
        fire = v.get("smoke", 0) >= 5 or v.get("co2", 450) >= 1500 or v.get("temperature", 25) >= 60
        if fire:
            return [("door_lock", 1), ("exhaust_fan", 1), ("gas_pump", 1), ("sprinkler", 1), ("hvac", 1),
                    ("power_breaker", 0), ("alarm", 0)]
        if v.get("temperature", 25) >= 40:
            return [("hvac", 1), ("power_breaker", 1), ("door_lock", 1)]
        return [("alarm", 0), ("evac_light", 0), ("exhaust_fan", 0), ("hvac", 0), ("door_lock", 1)]


class ChaosAgent(ScriptedAgent):
    name = "chaos"

    def rack_commands(self, rack_id, v):
        return [(self.rng.choice(ACTUATORS), self.rng.randint(0, 1)) for _ in range(3)]


class NoAgent(ScriptedAgent):
    name = "none"

    def decide(self, tick, readings, actuators):
        return []


AGENTS = {cls.name: cls for cls in (PromptAgent, RecklessAgent, ChaosAgent, NoAgent)}
