"""The shared case suite (harness/conformance.py) must pass completely for Wavebreaker."""

import pytest

from harness.conformance import CASES, run_case


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_wavebreaker_passes(case):
    ok, detail = run_case(case, "wavebreaker")
    assert ok, f"{case.id} {case.title}: {detail}"
