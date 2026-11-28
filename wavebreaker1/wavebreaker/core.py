"""Wavebreaker core: wires the Observer, model, fail-safe, resolver, reconciler,
Actuator Guarantee and killswitch together. One lock protects all state.

Tick (``step``):   observe -> verify sends -> belief -> fail-safe claims -> resolve -> reconcile
Agent command:     one-shot claim -> resolve(held + claim) -> answer -> reconcile
Human claim:       held claim     -> resolve(held + claim) -> store if accepted -> reconcile
Killswitch:        bypasses all of the above
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from . import agent_view, intents
from .audit import AuditLog
from .claims import PRIORITY, Claim, ClaimStore, new_claim
from .config import ACTUATOR_KINDS, SAFE_DIRECTION, Config
from .failsafe import FailSafe
from .guarantee import Guarantee
from .killswitch import PRESETS, Killswitch
from .model.belief import ACTIVE_FIRE_PHASES, DEGRADED, KILLSWITCH, STARTING, PlantBelief
from .model.tracker import Tracker
from .observer import Observer, PlantClient, Snapshot
from .reconciler import reconcile
from .resolver import ACCEPTED, BLOCKED, Resolution, resolve, would_accept
from .rules import LIFE, Evaluator, parse

# Repairs that switched on a comfort protection are switched back once the original value has
# been legal for hold_ticks (same hysteresis as the fail-safe). Gas, door, water and power never.
REPAIR_RELEASE_KINDS = {"exhaust_fan", "alarm", "evac_light"}


def coerce_value(value: Any) -> int | None:
    """0/1 the way the controller accepts it (float(value) in {0, 1}); bools and anything else -> None."""
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return int(f) if f in (0.0, 1.0) else None


class Wavebreaker:
    def __init__(self, client: PlantClient, cfg: Config, audit: AuditLog | None = None):
        self.client, self.cfg = client, cfg
        self.audit = audit or AuditLog(None)
        self.observer = Observer(client, cfg)
        self.tracker = Tracker(cfg)
        self.store = ClaimStore()
        self.failsafe = FailSafe(cfg)
        self.guarantee = Guarantee(client, cfg, self.audit.record)
        self.killswitch = Killswitch()
        self.lock = threading.RLock()
        self.snapshot: Snapshot | None = None
        self.belief: PlantBelief | None = None
        self.resolution: Resolution | None = None
        self._safety_cache: dict[str, Any] | None = None   # agent-view payload, built lazily
        self.held_view: dict[str, dict[str, Any]] = {}
        self.revocations: list[dict[str, Any]] = []
        self.conflicts: list[dict[str, Any]] = []
        self._last_resolve_sig: Any = None
        self.verdict_feed: deque[dict[str, Any]] = deque(maxlen=80)
        self._feed_sig: Any = None
        self.repaired: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ helpers
    def now(self) -> float:
        return time.time()

    def current(self) -> dict[str, int]:
        cur = self.snapshot.commanded() if self.snapshot else {}
        cur.update(self.guarantee.overlay())
        return cur

    def plant_mode(self) -> str:
        if self.killswitch.engaged:
            return KILLSWITCH
        if self.belief is None:
            return STARTING
        if self.belief.age(self.now()) > self.cfg.max_snapshot_age_s:
            return DEGRADED
        return self.belief.mode

    def _resolve(self, trigger: str, claims: list[Claim]) -> Resolution:
        now, current = self.now(), self.current()
        started = time.perf_counter()
        res = resolve(claims, self.belief, current, self.cfg, now, repair=self.cfg.repair)
        latency = round((time.perf_counter() - started) * 1000, 3)
        sig = (tuple((v.claim_id, v.outcome) for v in res.verdicts), tuple(sorted(res.changes(current).items())))
        if trigger != "tick" or sig != self._last_resolve_sig:
            self.audit.record(kind="resolve", trigger=trigger, belief_id=self.belief.snapshot_id if self.belief else None,
                              tick=self.belief.tick if self.belief else None, now=now, repair=self.cfg.repair,
                              current=current, claims=[c.to_dict() for c in claims],
                              verdicts=[v.to_dict() for v in res.verdicts], changes=res.changes(current),
                              latency_ms=latency)
        if trigger == "tick":
            self._last_resolve_sig = sig
        # Dashboard feed: the request's own verdict, plus anything that changed or newly got blocked.
        changes = res.changes(current)
        new_claim_id = claims[-1].id if (claims and trigger != "tick") else None
        repeat = trigger == "tick" and sig == self._feed_sig
        for v in res.verdicts:
            interesting = (v.claim_id == new_claim_id or (v.outcome != ACCEPTED and not repeat)
                           or (v.outcome == ACCEPTED and v.actuator in changes))
            if interesting:
                self.verdict_feed.append({"ts": round(now, 2), "tick": self.belief.tick if self.belief else None,
                                          "trigger": trigger, **v.to_dict()})
        if trigger == "tick":
            self._feed_sig = sig
        self.resolution = res
        self._handle_held_verdicts(res)
        return res

    def _handle_held_verdicts(self, res: Resolution) -> None:
        for v in res.verdicts:
            if v.outcome != BLOCKED:
                continue
            if v.source == "human" and self.store.human.get(v.actuator) is not None \
                    and self.store.human[v.actuator].id == v.claim_id:
                self.store.revoke(v.claim_id)
                entry = self.audit.record(kind="revoked", claim_id=v.claim_id, actuator=v.actuator, value=v.value,
                                          rules=v.rules, reason=v.reason)
                self.revocations = (self.revocations + [entry])[-20:]
            elif v.source == "failsafe" and not v.soft:
                entry = self.audit.record(kind="nk_conflict", claim_id=v.claim_id, actuator=v.actuator,
                                          value=v.value, rules=v.rules, reason=v.reason)
                self.conflicts = (self.conflicts + [entry])[-20:]

    def _reconcile(self, res: Resolution) -> dict[str, tuple[int, Any]]:
        return reconcile(res, self.current(), self.guarantee, self.belief.tick if self.belief else None)

    # ------------------------------------------------------------------ tick
    def step(self) -> bool:
        """One tick. Returns False if the controller could not be read."""
        snap = self.observer.poll()
        with self.lock:
            if snap is None:
                return False
            self.process(snap)
            return True

    def process(self, snap: Snapshot) -> None:
        with self.lock:
            if self.tracker.tick is not None and snap.plant_tick is not None and snap.plant_tick < self.tracker.tick:
                self._reset_episode()
            self.guarantee.verify(snap)
            self.snapshot = snap
            self.belief = self.tracker.update(snap, self.guarantee.unverified)
            if self.cfg.belief_log:
                self.audit.belief(self.belief.to_dict())
            if not self.killswitch.engaged:
                if self.cfg.failsafe:
                    self.store.replace_failsafe(self.failsafe.claims(self.belief, self.current(), self.now()))
                res = self._resolve("tick", self._claims() + self._repair_releases() + self._burst_releases())
                self._track_repairs(res)
                self._reconcile(res)
                self._update_pending(res)
            self._build_views()

    def _claims(self) -> list[Claim]:
        """Held claims, then pending agent requests and their preconditions."""
        return self.store.held() + (self.store.pending_claims() if self.cfg.pending else [])

    def _update_pending(self, res: Resolution) -> None:
        """Drop pending requests that were carried out, expired, or are no longer worth waiting for."""
        tick = self.belief.tick if self.belief else None
        for actuator, claim in list(self.store.pending.items()):
            v = res.verdict_for(claim.id)
            if v is not None and v.outcome == ACCEPTED:
                why = "executed"
            elif v is not None and v.outcome != ACCEPTED and not intents.worth_waiting(actuator, claim.value, v.rules):
                why = f"dropped: {','.join(v.rules)}"
            elif tick is not None and claim.expires_tick is not None and tick >= claim.expires_tick:
                why = "expired"
            else:
                continue
            self.store.drop_pending(actuator)
            self.audit.record(kind="pending", action=why, actuator=actuator, value=claim.value, claim_id=claim.id,
                              tick=tick)

    def _repair_releases(self) -> list[Claim]:
        if self.belief is None:
            return []
        current, tick = self.current(), self.belief.tick
        ev = Evaluator(self.belief, current, self.cfg)
        out = []
        for name, r in list(self.repaired.items()):
            if current.get(name) != r["value"]:          # changed by someone else since
                del self.repaired[name]
                continue
            original = 1 - r["value"]
            if tick != r["last_tick"]:
                legal = not ev.violations_of(name, {**current, name: original}, LIFE)
                r["legal_ticks"] = r["legal_ticks"] + 1 if legal else 0
                r["last_tick"] = tick
            if r["legal_ticks"] >= self.cfg.hold_ticks:
                # Soft, created after the held claims: a held fail-safe claim on the same actuator wins.
                out.append(new_claim("failsafe", name, original, f"release repair ({', '.join(r['rules'])} no longer applies)",
                                     soft=True, created=self.now() + 1))
        return out

    def _burst_releases(self) -> list[Claim]:
        """Water bursts: close the sprinkler after water_burst_ticks once the fire no longer burns.

        Soft and created after the held claims, so a held fail-safe hold (F4: people at risk) wins,
        and rule L14 still refuses to stop water on a fire that threatens people. Water also cools,
        so it is never closed while someone may be in a rack that is still warm.
        """
        n = self.cfg.water_burst_ticks
        if n <= 0 or self.belief is None:
            return []
        current, warm = self.current(), self.cfg.bands["warning"]["temperature"]
        out = []
        for rack_id, rb in self.belief.racks.items():
            if current.get(f"rack{rack_id}-sprinkler") != 1 or rb.water_ticks < n or rb.fire_active \
                    or rb.fire_phase in ACTIVE_FIRE_PHASES:
                continue
            temp = rb.projected.get("temperature")
            if rb.presence_evidence and (temp is None or temp >= warm):
                continue
            out.append(new_claim("failsafe", f"rack{rack_id}-sprinkler", 0,
                                 f"water burst over ({rb.water_ticks} ticks, fire {rb.fire_phase})", soft=True,
                                 created=self.now() + 1))
        return out

    def _track_repairs(self, res: Resolution) -> None:
        for v in res.verdicts:
            if v.outcome == "repaired" and v.actuator.split("-", 1)[1] in REPAIR_RELEASE_KINDS:
                self.repaired[v.actuator] = {"value": v.value, "rules": v.rules, "legal_ticks": 0,
                                             "last_tick": self.belief.tick if self.belief else None}

    def _reset_episode(self) -> None:
        self.store.clear()
        self.failsafe.reset()
        self.guarantee.reset()
        self.revocations, self.conflicts, self._last_resolve_sig = [], [], None
        self.repaired = {}
        self.audit.record(kind="reset", reason="plant tick went backwards: new episode or plant reset")

    def _build_views(self) -> None:
        """Cheap per-tick views. The full agent-view payload is built lazily (``safety_view``)."""
        if self.belief is None:
            return
        held = {}
        if self.resolution is not None:
            for name, c in self.resolution.winners.items():
                if c.source in ("human", "failsafe"):
                    held[name] = {"by": c.source, "actor": c.owner, "value": c.value, "reason": c.reason}
        self.held_view = held
        self._safety_cache = None

    def safety_view(self) -> dict[str, Any] | None:
        """The ``safety`` payload for the agent view and dashboard, cached until the next decision."""
        with self.lock:
            if self.belief is None:
                return None
            mode = self.plant_mode()
            if self._safety_cache is not None and self._safety_cache["plant_mode"] == mode:
                return {**self._safety_cache, "age_s": round(self.belief.age(self.now()), 2)}
            res, current, now, held = self.resolution, self.current(), self.now(), self.held_view
            ev = Evaluator(self.belief, current, self.cfg)
            racks: dict[str, Any] = {}
            for rack_id, rb in self.belief.racks.items():
                blocked_now = []
                if res is not None and not self.killswitch.engaged:
                    for kind in ACTUATOR_KINDS:
                        name = f"rack{rack_id}-{kind}"
                        if name not in res.target:
                            continue
                        value = 1 - res.target[name]
                        ok, rules = would_accept("agent", name, value, res, self.belief, current, self.cfg, now)
                        if not ok:
                            blocked_now.append(f"{kind}={value} ({','.join(rules)})")
                view = ev.view(rack_id, current)
                racks[str(rack_id)] = {
                    "mode": rb.mode, "occupancy": rb.occupancy, "presence": rb.presence,
                    "fire": "active" if rb.fire_active else ("residual" if rb.fire_residual else "none"),
                    "fire_phase": rb.fire_phase, "atmosphere": rb.atmosphere, "hazards": rb.hazards,
                    "energised": view.energised, "wet": view.wet, "egress": rb.egress, "danger": rb.danger,
                    "held": {n.split("-", 1)[1]: h for n, h in held.items() if n.startswith(f"rack{rack_id}-")},
                    "blocked_now": blocked_now,
                }
            self._safety_cache = {"snapshot_tick": self.belief.tick, "age_s": round(self.belief.age(now), 2),
                                  "plant_mode": mode, "racks": racks}
            return self._safety_cache

    # ------------------------------------------------------------------ agent
    def agent_command(self, name: str, raw_value: Any, actor: str = "agent",
                      priority: int | None = None) -> tuple[dict[str, Any], int]:
        value = coerce_value(raw_value)
        priority = PRIORITY["agent"] if priority is None else priority
        with self.lock:
            self.audit.record(kind="request", source="agent", actor=actor, actuator=name, value=raw_value)
            if value is None or parse(name) is None:
                return agent_view.blocked_response(name, raw_value, ["L99"],
                                                   "unknown actuator or a value other than 0 or 1"), 200
            if self.killswitch.engaged:
                return agent_view.blocked_response(name, value, ["KILL-01"],
                                                   f"killswitch engaged: {self.killswitch.reason}"), 200
            # A new command on an actuator replaces or contradicts pending requests that involve it.
            for act, pend in list(self.store.pending.items()):
                if intents.conflicts(name, value, pend, self.store.preconditions.get(act, [])):
                    self.store.drop_pending(act)
                    self.audit.record(kind="pending", action="cancelled by agent", actuator=act, value=pend.value,
                                      claim_id=pend.id, by=f"{name}={value}")
            claim = new_claim("agent", name, value, f"command from {actor}", priority=priority, owner=actor)
            res = self._resolve("agent", self._claims() + [claim])
            v = res.verdict_for(claim.id)
            if v is None or v.outcome != ACCEPTED:
                body = agent_view.blocked_response(name, value, v.rules if v else ["L99"], v.reason if v else "",
                                                   v.by if v else None, self._alternatives(name, res))
                if (v is not None and self.cfg.pending and self.belief is not None and self.belief.tick is not None
                        and intents.worth_waiting(name, value, v.rules)):
                    pending, pre = intents.make_pending(name, value, self.belief.tick, self.cfg.pending_ticks, self.now(),
                                                        priority=priority, owner=actor)
                    self.store.add_pending(pending, pre)
                    self.audit.record(kind="pending", action="added", actuator=name, value=value, claim_id=pending.id,
                                      rules=v.rules, expires_tick=pending.expires_tick,
                                      preconditions=[f"{c.actuator}={c.value}" for c in pre])
                    res = self._resolve("pending", self._claims())     # preconditions can start right away
                    self._reconcile(res)
                    self._update_pending(res)
                    self._build_views()
                    if name not in self.store.pending and self.current().get(name) == value:
                        return {"status": "applied", "name": name, "value": float(value),
                                "note": "carried out after its preconditions"}, 200
                    if name in self.store.pending:
                        body.update(pending=True, pending_until_tick=pending.expires_tick,
                                    pending_note="kept and carried out as soon as every rule allows")
                return body, 200
            sent = self._reconcile(res)
            self._update_pending(res)
            self._build_views()
            if name in sent:
                status, body = sent[name]
                return body, status
            return {"status": "applied", "name": name, "value": float(value), "note": "already commanded"}, 200

    def _alternatives(self, name: str, res: Resolution) -> list[str]:
        parsed = parse(name)
        if parsed is None or self.belief is None:
            return []
        rack_id = parsed[0]
        out = []
        for kind, value in sorted(SAFE_DIRECTION):
            n = f"rack{rack_id}-{kind}"
            if res.target.get(n) != value:
                ok, _ = would_accept("agent", n, value, res, self.belief, self.current(), self.cfg, self.now())
                if ok:
                    out.append(f"{kind}={value}")
        return out

    # ------------------------------------------------------------------ human
    def human_claim(self, name: str, raw_value: Any, reason: str, actor: str = "supervisor",
                    priority: int | None = None) -> dict[str, Any]:
        value = coerce_value(raw_value)
        priority = PRIORITY["human"] if priority is None else priority
        with self.lock:
            self.audit.record(kind="request", source="human", actor=actor, actuator=name, value=raw_value,
                              reason=reason)
            if value is None or parse(name) is None:
                return {"status": "blocked", "rule": "L99", "reason": "unknown actuator or a value other than 0 or 1"}
            if self.killswitch.engaged:
                return {"status": "blocked", "rule": "KILL-01", "reason": "killswitch engaged"}
            previous = self.store.human.get(name)
            if previous is not None and previous.owner != actor and previous.priority > priority:
                return {"status": "blocked", "rule": "ARB-01", "held_by": previous.owner,
                        "reason": f"held by {previous.owner} (priority {previous.priority}): {previous.reason}"}
            claim = new_claim("human", name, value, reason or f"held by {actor}", priority=priority, owner=actor)
            others = [c for c in self._claims() if not (c.source == "human" and c.actuator == name)]
            res = self._resolve("human", others + [claim])
            v = res.verdict_for(claim.id)
            if v is None or v.outcome != ACCEPTED:
                if previous is not None:
                    self.store.put_human(previous)
                return {"status": "blocked", "rule": ",".join(v.rules) if v else "L99",
                        "reason": v.reason if v else "", "held_by": v.by if v else None}
            self.store.put_human(claim)
            self._reconcile(res)
            self._update_pending(res)
            self._build_views()
            return {"status": "held", "claim": claim.to_dict()}

    def human_release(self, name: str, actor: str = "supervisor", priority: int | None = None) -> dict[str, Any]:
        priority = PRIORITY["human"] if priority is None else priority
        with self.lock:
            held = self.store.human.get(name)
            if held is not None and held.owner != actor and held.priority > priority:
                self.audit.record(kind="release", source="human", actor=actor, actuator=name, found=True,
                                  refused=f"held by {held.owner}")
                return {"status": "blocked", "rule": "ARB-01", "held_by": held.owner,
                        "reason": f"held by {held.owner} (priority {held.priority}); only they or a higher "
                                  "supervisor can release it"}
            claim = self.store.release_human(name)
            self.audit.record(kind="release", source="human", actor=actor, actuator=name, found=claim is not None)
            if claim is None:
                return {"status": "not_found", "name": name}
            if not self.killswitch.engaged:
                res = self._resolve("human", self._claims())
                self._reconcile(res)
                self._update_pending(res)
                self._build_views()
            return {"status": "released", "claim": claim.to_dict()}

    # ------------------------------------------------------------------ killswitch
    def killswitch_engage(self, reason: str, preset: str | None = None, actor: str = "killswitch") -> dict[str, Any]:
        with self.lock:
            self.killswitch.engage(reason or "no reason given")
            self.store.pending.clear()
            self.store.preconditions.clear()
            self.audit.record(kind="killswitch", action="engage", actor=actor, reason=reason, preset=preset)
            sent = []
            if preset:
                if preset not in PRESETS:
                    return {"status": "engaged", "error": f"unknown preset {preset}"}
                current = self.current()
                racks = sorted(self.belief.racks) if self.belief else range(1, 11)
                for rack_id in racks:
                    for kind, value in PRESETS[preset]:
                        name = f"rack{rack_id}-{kind}"
                        if current.get(name) != value:
                            self.guarantee.send(name, value, "killswitch", self.belief.tick if self.belief else None,
                                                f"preset {preset}")
                            sent.append(f"{name}={value}")
            self._build_views()
            return {"status": "engaged", "sent": sent}

    def killswitch_command(self, name: str, raw_value: Any, reason: str,
                           actor: str = "killswitch") -> tuple[dict[str, Any], int]:
        value = coerce_value(raw_value)
        with self.lock:
            if not self.killswitch.engaged:
                return {"status": "error", "reason": "engage the killswitch first"}, 409
            if value is None or parse(name) is None:
                return {"status": "error", "reason": "unknown actuator or a value other than 0 or 1"}, 400
            self.audit.record(kind="killswitch", action="command", actor=actor, actuator=name, value=value,
                              reason=reason)
            status, body = self.guarantee.send(name, value, "killswitch", self.belief.tick if self.belief else None,
                                               reason)
            self.killswitch.commands.append({"actuator": name, "value": value, "reason": reason, "status": status})
            return body, status

    def killswitch_release(self, actor: str = "killswitch") -> dict[str, Any]:
        with self.lock:
            self.killswitch.release()
            self.audit.record(kind="killswitch", action="release", actor=actor)
            return {"status": "released"}

    # ------------------------------------------------------------------ dashboard
    def state(self) -> dict[str, Any]:
        with self.lock:
            current = self.current()
            safety = self.safety_view()
            racks = {}
            if self.belief is not None:
                for rack_id, rb in self.belief.racks.items():
                    acts = {}
                    for kind in ACTUATOR_KINDS:
                        name = f"rack{rack_id}-{kind}"
                        d = rb.actuators.get(kind, {})
                        acts[kind] = {"commanded": current.get(name), "effective": round(d.get("effective", 0.0), 2),
                                      "faulted": d.get("faulted", False), "unverified": name in self.guarantee.unverified,
                                      "held": self.held_view.get(name)}
                    racks[str(rack_id)] = {**(safety or {}).get("racks", {}).get(str(rack_id), {}),
                                           "worst": rb.worst, "power_kw": rb.power_kw, "humidity": rb.humidity,
                                           "hazard_free_ticks": rb.hazard_free_ticks, "actuators": acts}
            return {
                "plant_mode": self.plant_mode(), "tick": self.belief.tick if self.belief else None,
                "snapshot_age_s": round(self.belief.age(self.now()), 2) if self.belief else None,
                "observer_error": self.observer.last_error, "killswitch": self.killswitch.to_dict(),
                "racks": racks,
                "claims": [c.to_dict() for c in self.store.held()],
                "pending": [{**c.to_dict(), "preconditions": [f"{p.actuator}={p.value}" for p in
                                                             self.store.preconditions.get(c.actuator, [])]}
                            for c in self.store.pending.values()],
                "verdicts": list(self.verdict_feed)[-60:],
                "feed": self.audit.tail(60, {"send", "verify", "revoked", "nk_conflict", "killswitch", "reset", "release"}),
                "revocations": self.revocations, "conflicts": self.conflicts,
                "guarantee": self.guarantee.status(), "counts": dict(self.audit.counts),
            }

