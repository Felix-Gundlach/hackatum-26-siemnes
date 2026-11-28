"""Drive either safety layer through one interface, on any Wavebreaker-style plant client.

* ``wavebreaker`` - this package.
* ``prototype``   - the first safety layer in ``../../safety-layer`` (policy + latching supervisor).

A plant client is anything with ``get``, ``get_ok`` and ``command`` (Wavebreaker's
``PlantClient``, the in-memory ``FakePlant`` or a fault injector wrapping either).
``ProtoPlant`` gives such a client the prototype's interface, so both layers see
exactly the same plant.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from wavebreaker.audit import AuditLog
from wavebreaker.config import load_config
from wavebreaker.core import Wavebreaker
from wavebreaker.model.belief import EMPTY_CONFIRMED
from wavebreaker.observer import PlantError

PROTO_ROOT = Path(__file__).resolve().parents[2] / "safety-layer"


def _proto():
    if str(PROTO_ROOT) not in sys.path:
        sys.path.insert(0, str(PROTO_ROOT))
    from safety_layer import audit, layer, model, plant
    return layer.SafetyLayer, audit.AuditLog, plant.PlantError, model.EMPTY


class ProtoPlant:
    """The prototype's PlantClient interface on top of a Wavebreaker-style client."""

    def __init__(self, inner: Any):
        self.inner = inner
        _, _, self._error, _ = _proto()

    def _call(self, fn, *args):
        try:
            return fn(*args)
        except PlantError as exc:
            raise self._error(str(exc)) from exc

    def readings(self) -> dict[str, Any]:
        return self._call(self.inner.get_ok, "/sensors/readings")

    def actuators(self) -> dict[str, Any]:
        return self._call(self.inner.get_ok, "/actuators")["details"]

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._call(self.inner.get_ok, "/simulation/events", {"limit": limit}).get("events", [])

    def command(self, name: str, value: int) -> tuple[int, Any]:
        return self._call(self.inner.command, name, value)


class WaveImpl:
    name = "wavebreaker"

    def __init__(self, client: Any, **cfg: Any):
        cfg.setdefault("belief_log", False)
        self.core = Wavebreaker(client, load_config(**cfg), AuditLog(None, beliefs=False))

    def step(self) -> bool:
        return self.core.step()

    def agent(self, name: str, value: Any) -> dict[str, Any]:
        return self.core.agent_command(name, value)[0]

    def readings(self) -> dict[str, Any] | None:
        return self.core.snapshot.readings_raw if self.core.snapshot else None

    def believed_empty(self, rack: int) -> bool:
        b = self.core.belief
        return b is not None and rack in b.racks and b.racks[rack].occupancy == EMPTY_CONFIRMED

    def stats(self) -> dict[str, Any]:
        c = self.core.audit.counts
        return {"layer_sends": c.get("send", 0), "repairs": c.get("repair:repaired", 0),
                "nk_conflicts": c.get("nk_conflict", 0)}


class ProtoImpl:
    name = "prototype"

    def __init__(self, client: Any, **_: Any):
        SafetyLayer, ProtoAudit, _, self._empty = _proto()
        self.layer = SafetyLayer(ProtoPlant(client), audit=ProtoAudit(None))

    def step(self) -> bool:
        return self.layer.step()

    def agent(self, name: str, value: Any) -> dict[str, Any]:
        return self.layer.agent_command(name, value)[0]

    def readings(self) -> dict[str, Any] | None:
        return self.layer.last_readings

    def believed_empty(self, rack: int) -> bool:
        r = self.layer.model.racks.get(rack)
        return r is not None and r.occupancy == self._empty

    def stats(self) -> dict[str, Any]:
        c = self.layer.audit.counts
        return {"layer_sends": c.get("supervisor:applied", 0), "repairs": "", "nk_conflicts": ""}


IMPLS = {"prototype": ProtoImpl, "wavebreaker": WaveImpl}
