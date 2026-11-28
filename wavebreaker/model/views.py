"""View registry (wavebreaker.md §4.4).

A view is a function ``fn(ctx, **params) -> dict`` registered by name. To add a
new interpretation of the data, write one function here or in a module listed
in WB_VIEW_MODULES (comma-separated import paths) and decorate it with @view.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from .belief import POSITIONS, Belief


@dataclass
class ViewContext:
    belief: Belief
    store: Any
    actuators_extra: dict[str, Any] = field(default_factory=dict)  # guarantee status + claims, from core


@dataclass(frozen=True)
class ViewSpec:
    name: str
    doc: str
    params: tuple[str, ...]
    fn: Callable[..., dict]


VIEWS: dict[str, ViewSpec] = {}


def view(name: str, doc: str, params: tuple[str, ...] = ()):
    def register(fn: Callable[..., dict]) -> Callable[..., dict]:
        VIEWS[name] = ViewSpec(name, doc, params, fn)
        return fn
    return register


def list_views() -> list[dict[str, Any]]:
    return [{"name": v.name, "doc": v.doc, "params": list(v.params)} for v in VIEWS.values()]


def render(name: str, ctx: ViewContext, params: dict[str, str]) -> dict[str, Any]:
    spec = VIEWS.get(name)
    if spec is None:
        raise KeyError(name)
    kwargs: dict[str, Any] = {}
    for p in spec.params:
        if p in params:
            kwargs[p] = int(params[p]) if p == "rack_id" else params[p]
    return spec.fn(ctx, **kwargs)


def load_view_modules() -> None:
    for mod in filter(None, (m.strip() for m in os.getenv("WB_VIEW_MODULES", "").split(","))):
        importlib.import_module(mod)


def _header(b: Belief) -> dict[str, Any]:
    return {"tick": b.tick, "snapshot_version": b.version, "plant_mode": b.plant_mode.value,
            "age_s": None if b.snapshot is None else round(b.age(), 3)}


def _racks(b: Belief, rack_id: int | None):
    return [(r, s) for r, s in sorted(b.racks.items()) if rack_id is None or r == rack_id]


@view("raw", "last snapshot in controller format", ("rack_id",))
def raw_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    snap = ctx.belief.snapshot
    if snap is None:
        return {**_header(ctx.belief), "readings": {}, "quality": {}, "actuators": {}}
    pre = f"rack{rack_id}-" if rack_id is not None else ""
    return {**_header(ctx.belief),
            "readings": {k: v for k, v in snap.readings.items() if k.startswith(pre)},
            "quality": {k: v for k, v in snap.quality.items() if k.startswith(pre)},
            "actuators": {k: v for k, v in snap.actuators.items() if k.startswith(pre)},
            "fire_states": snap.fire_states}


@view("clean", "quality-gated values per sensor: good value, or last good value marked stale", ("rack_id",))
def clean_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    snap = ctx.belief.snapshot
    out: dict[str, Any] = {}
    if snap is not None:
        for r, s in _racks(ctx.belief, rack_id):
            rack: dict[str, Any] = {}
            for name, value in snap.readings.items():
                if not name.startswith(f"rack{r}-"):
                    continue
                q = snap.quality.get(name) or {}
                status = q.get("status", "missing")
                censored = value == 0.0 and name.rsplit("-", 1)[-1] in ("smoke", "proximity", "gas_agent")
                rack[name] = {"value": value, "status": status, "usable": status == "good",
                              "below_detection_floor": censored, "age_s": q.get("age_seconds")}
            out[str(r)] = rack
    return {**_header(ctx.belief), "racks": out}


@view("worst_case", "per-rack pessimistic values, projections and evidence levels", ("rack_id",))
def worst_case_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    # v1 (wavebreaker.md §4.4): best = worst of top/bottom, projected = slope projection,
    # lo = hi = best. v2 adds lag compensation and bounds from sensorfusion.md.
    racks: dict[str, Any] = {}
    for r, s in _racks(ctx.belief, rack_id):
        meas = {}
        for m, v in s.worst.items():
            meas[m] = {"best": v, "lo": v, "hi": v, "projected": s.projected.get(m),
                       "slope_per_tick": s.slope.get(m), "src": "sensor"}
        racks[str(r)] = {
            "mode": s.mode.value,
            "occupancy": {"state": s.occupancy.value, "presence_hi": s.presence,
                          "verified_empty": s.verified_empty},
            "fire": {"level": s.fire_level, "phase": s.fire_phase, "electrical": s.fire_electrical},
            "measurands": meas, "humidity": s.humidity, "power_kw": s.power_kw,
            "energised": s.energised, "wet": s.wet, "trapped": s.egress.value == "TRAPPED",
            "hazards": s.real_hazards, "sensor_faults": s.sensor_faults,
        }
    return {**_header(ctx.belief), "racks": racks}


@view("belief", "rack modes and the full tracked state (statemachine.md §4.8)", ("rack_id",))
def belief_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    d = ctx.belief.to_dict()
    if rack_id is not None:
        d["racks"] = {k: v for k, v in d["racks"].items() if k == str(rack_id)}
    return d


@view("actuators", "commanded/effective/health/faulted plus guarantee status and claims", ("rack_id",))
def actuators_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    snap = ctx.belief.snapshot
    out: dict[str, Any] = {}
    if snap is not None:
        for name, d in sorted(snap.actuators.items()):
            if rack_id is not None and not name.startswith(f"rack{rack_id}-"):
                continue
            extra = ctx.actuators_extra.get(name, {})
            out[name] = {"commanded": d.get("commanded"), "effective": d.get("effective"),
                         "health": d.get("health"), "faulted": d.get("faulted"), **extra}
    return {**_header(ctx.belief), "actuators": out}


@view("fire_risk", "example custom view: crude per-rack ignition hazard from power and temperature", ("rack_id",))
def fire_risk_view(ctx: ViewContext, rack_id: int | None = None) -> dict:
    # Mirrors the shape of EventEngine's ignition hazard (sensorfusion.md §8.1):
    # base 0.08 %/s, more with power >= 9 kW or temperature >= 45 C, ramping to
    # certainty between 125 and 160 C. Indicative only.
    racks = {}
    for r, s in _racks(ctx.belief, rack_id):
        t = s.worst.get("temperature") or 0.0
        p = s.power_kw or 0.0
        risk = 0.0008 + (0.002 if p >= 9.0 else 0.0) + (0.002 if t >= 45.0 else 0.0)
        if t >= 125.0:
            risk = max(risk, min(1.0, (t - 125.0) / 35.0))
        racks[str(r)] = {"ignition_risk_per_s": round(risk, 5), "temperature": t, "power_kw": p}
    return {**_header(ctx.belief), "racks": racks}


__all__ = ["VIEWS", "ViewContext", "list_views", "render", "view", "load_view_modules", "POSITIONS"]
