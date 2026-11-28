"""States in which the life rules forbid *both* values of an actuator (wavebreaker.md §5.5).

The gate then keeps the current value and the supervisor's repairs work on
the cause. Every entry here was found by tests/test_properties.py and was
reviewed by the team; the property test fails on any new combination.

Format: actuator kind -> rules that can block value 1, rules that can block value 0, resolution.
"""

KNOWN_CONFLICTS: dict[str, dict] = {
    "hvac": {
        "1": {"L12"},           # smoke/fire or unknown smoke: recirculation spreads smoke
        "0": {"L13"},           # someone (possibly) inside a hot or unknown-temperature rack
        "resolution": "Keep the current value. Typical cause: rack UNKNOWN (smoke unknown, temperature "
                      "unknown or hot); O4 sounds alarm and evac light so people leave, which lifts L13.",
        "decision": "Decided by the team (2026-11-28): keep the current value",
    },
    "power_breaker": {
        "1": {"L10"},           # cutting power on occupants without an effective evac light
        "0": {"L15"},           # restoring power to a burning rack
        "resolution": "Keep the current value. R-L10 / O1 / O2 switch the evac light on, which lifts "
                      "L10 so the cut can follow.",
        "decision": "Decided by the team (2026-11-28): keep the current value",
    },
}


def is_known(kind: str, blocks_on: set[str], blocks_off: set[str]) -> bool:
    entry = KNOWN_CONFLICTS.get(kind)
    return bool(entry) and blocks_on <= entry["1"] and blocks_off <= entry["0"]
