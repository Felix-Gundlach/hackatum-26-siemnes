import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakeplant import FakePlant, warm  # noqa: E402
from wavebreaker.config import load_config  # noqa: E402
from wavebreaker.core import Wavebreaker  # noqa: E402
from wavebreaker.types import Source  # noqa: E402

AGENT = Source("agent", "agent")
OPERATOR = Source("operator:test", "operator")
KILL = Source("killswitch:test", "killswitch")


@pytest.fixture
def plant():
    return FakePlant()


@pytest.fixture
def wb(plant):
    w = Wavebreaker(plant, load_config({"warmup_ticks": 3}))
    w.model.load_capabilities(force=True)
    return w


@pytest.fixture
def warmed(wb, plant):
    warm(wb, plant)
    return wb
