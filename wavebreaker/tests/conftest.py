import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness.fakeplant import FakePlant  # noqa: E402
from wavebreaker.audit import AuditLog  # noqa: E402
from wavebreaker.config import load_config  # noqa: E402
from wavebreaker.core import Wavebreaker  # noqa: E402


def make(plant: FakePlant | None = None, audit_path=None, **cfg) -> tuple[Wavebreaker, FakePlant]:
    plant = plant or FakePlant()
    core = Wavebreaker(plant, load_config(belief_log=audit_path is not None, **cfg),
                       AuditLog(str(audit_path) if audit_path else None))
    return core, plant


def run(core: Wavebreaker, plant: FakePlant, ticks: int = 1) -> None:
    for _ in range(ticks):
        plant.advance()
        assert core.step()


@pytest.fixture
def calm():
    """A calm plant where every rack has been confirmed empty."""
    core, plant = make()
    run(core, plant, 10)
    return core, plant
