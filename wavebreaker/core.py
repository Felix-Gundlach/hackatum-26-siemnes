"""Wavebreaker facade: ties Model, No-Kill protocol, hierarchy, guarantee and writer together.

The same object runs inside the HTTP server (a background thread calls
``step()`` at tick_hz) and inside the test harness (manual ticks).
All decisions and writes happen under one lock (wavebreaker.md §2.5).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .audit import AuditLog
from .config import dwell_ticks, load_config
from .controller_client import ControllerClient
from .guarantee import Guarantee
from .hierarchy import ClaimTable, Resolution, arbitrate
from .model.belief import Belief, PlantMode
from .model.model import Model
from .model.views import ViewContext
from .nokill.gate import Gate, coerce_value
from .nokill.rules import ACKNOWLEDGEABLE
from .nokill.supervisor import Supervisor
from .persist import Persist
from .types import (NOKILL, RESTORE, Claim, Priority, Source, Verdict, is_hazardous, is_safe_direction,
                    new_id, parse_actuator)
from .writer import Writer, WriteResult

log = logging.getLogger("wavebreaker.core")

CRITICAL = frozenset({("gas_pump", 1), ("door_lock", 1)})
RACK_SAFE_CLAIMS = (("gas_pump", 0), ("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("power_breaker", 1))
OWNED_KINDS = ("nokill", "killswitch")       # claims whose end restores the baseline value
KILLSWITCHES = ("ai_stop", "rack_safe", "plant_safe")
LOUD_ALERTS = frozenset({"BYPASS"})
LOG_ONLY = frozenset({"RULE_CONFLICT"})      # team decision: logged, not shown as alerts


class Wavebreaker:
    def __init__(self, client: ControllerClient, cfg: dict | None = None, audit: AuditLog | None = None,
                 state_dir: str | None = None):
        self.cfg = cfg if cfg is not None else load_config()
        self.client = client
        self.audit = audit or AuditLog(None)
        self.lock = threading.RLock()
        self.guarantee = Guarantee(self.cfg)
        self.model = Model(client, self.cfg, status_provider=self.guarantee.statuses)
        self.gate = Gate(self.cfg)
        self.supervisor = Supervisor(self.cfg, self.gate)
        self.claims = ClaimTable()
        self.writer = Writer(client)
        self.state_dir = Path(state_dir) if state_dir else None
        self.persist = Persist(state_dir) if state_dir else None
        self.killswitches: dict[str, dict[str, Any]] = {}
        self.pending: dict[str, tuple[int, int | None]] = {}       # actuator -> (value, written tick)
        self.last_change_tick: dict[str, int] = {}
        self.owned_baseline: dict[str, int | None] = {}
        self._last_winner: dict[str, str | None] = {}
        self._conflicts_alerted: set[str] = set()
        self._alert_last: dict[str, int] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.latencies_ms: list[float] = []
        if self.persist:
            self._load_persisted()

    # ------------------------------------------------------------------
    # small helpers
    @property
    def belief(self) -> Belief:
        return self.model.belief

    @property
    def last_readings(self) -> dict[str, Any] | None:
        snap = self.model.belief.snapshot
        return snap.raw_readings if snap else None

    def verified_empty(self, rack_id: int) -> bool:
        rack = self.model.belief.racks.get(rack_id)
        return bool(rack and rack.verified_empty)

    def current_value(self, actuator: str, belief: Belief | None = None) -> int | None:
        if actuator in self.pending:
            return self.pending[actuator][0]
        return (belief or self.belief).commanded(actuator)

    def current_values(self, belief: Belief) -> dict[str, int | None]:
        return {a: self.current_value(a, belief) for a in belief.actuator_names()}

    def _overlay(self) -> dict[str, int]:
        return {a: v for a, (v, _) in self.pending.items()}

    def _clean_pending(self, belief: Belief) -> None:
        for a, (v, t) in list(self.pending.items()):
            if belief.commanded(a) == v or (belief.tick is not None and t is not None and belief.tick - t > 3):
                del self.pending[a]

    def _check(self, claim: Claim, belief: Belief) -> Verdict:
        acks = set(claim.ack_rules)
        if claim.source.kind in ("killswitch", "nokill"):
            acks |= ACKNOWLEDGEABLE          # life obligations and deliberate shutdowns beat asset/availability rules
        return self.gate.check(claim.actuator, claim.value, belief, self._overlay(), acks)

    def _alert(self, alert: str, **detail: Any) -> None:
        # Actuator alerts repeat on flapping physics/transient faults: one per actuator+kind per 20 ticks.
        if alert.startswith("ACTUATOR_"):
            key = f"{alert}:{detail.get('actuator')}"
            tick = int(detail.get("tick") or 0)
            last = self._alert_last.get(key)
            if last is not None and 0 <= tick - last < 20:
                return
            self._alert_last[key] = tick
        if alert in LOG_ONLY:
            log.debug("NOTICE %s %s", alert, detail)
            self.audit.record("notice", alert=alert, **detail)
            return
        level = logging.WARNING if alert in LOUD_ALERTS else logging.INFO
        log.log(level, "ALERT %s %s", alert, detail)
        self.audit.record("alert", alert=alert, **detail)

    def _ttl(self, source: Source, ttl_s: float | None) -> float | None:
        if source.kind == "agent":
            return float(self.cfg["agent_claim_ttl_s"])
        if source.kind == "operator":
            ttl = float(ttl_s) if ttl_s else float(self.cfg["operator_claim_ttl_s"])
            return max(1.0, min(ttl, float(self.cfg["operator_claim_max_ttl_s"])))
        return None

    # ------------------------------------------------------------------
    # arbitration and writes
    def _arbitrate(self, actuator: str, belief: Belief, now: float) -> Resolution:
        res = arbitrate(self.claims, actuator, lambda c: self._check(c, belief), now)
        for c, why in res.removed:
            self.audit.record("claim", event="removed", why=why, tick=belief.tick, **c.to_dict(now))
        wid = res.winner.claim_id if res.winner else None
        if self._last_winner.get(actuator) != wid:
            self._last_winner[actuator] = wid
            self.audit.record("arbitration", actuator=actuator, tick=belief.tick,
                              winner=res.winner.to_dict(now) if res.winner else None,
                              stack=self.claims.stack(actuator, now))
        return res

    def _dwell_ok(self, actuator: str, belief: Belief) -> bool:
        last = self.last_change_tick.get(actuator)
        if last is None or belief.tick is None:
            return True
        kind = actuator.split("-", 1)[1]
        return belief.tick - last >= dwell_ticks(kind, self.model.profile, int(self.cfg["dwell_extra_ticks"]))

    def _apply(self, res: Resolution, belief: Belief, from_submit: bool = False,
               drift: bool = False) -> WriteResult | None:
        w = res.winner
        if w is None:
            return None
        current = self.current_value(w.actuator, belief)
        if w.source.kind == "restore" and current == w.value:
            self.claims.remove(w)
            return None
        if current == w.value and not from_submit and not drift:
            return None
        exempt = (from_submit or drift or w.origin.startswith("R-")
                  or (w.priority == Priority.NOKILL and is_safe_direction(w.actuator, w.value)))
        if not exempt and not self._dwell_ok(w.actuator, belief):
            return None
        return self._write(w, belief)

    def _write(self, claim: Claim, belief: Belief) -> WriteResult:
        a = claim.actuator
        before = self.current_value(a, belief)
        r = self.writer.write(a, claim.value, belief.tick)
        self.audit.record("write", source=claim.source.name, priority=int(claim.priority), origin=claim.origin,
                          actuator=a, value=claim.value, verdict="applied" if r.ok else "failed",
                          tick=belief.tick, snapshot_version=belief.version, http_status=r.status,
                          error=r.error, latency_ms=round(r.latency_ms, 2), reason=claim.reason[:300])
        if r.ok:
            self.pending[a] = (claim.value, belief.tick)
            if before != claim.value:
                self.last_change_tick[a] = int(belief.tick or 0)
            sp = self.guarantee.setpoints.get(a)
            if sp is None or sp.value != claim.value:
                self.guarantee.track(a, claim.value, claim.claim_id, claim.source.name, belief)
            if claim.source.kind == "restore":
                self.claims.remove(claim)
        return r

    # ------------------------------------------------------------------
    # owned claims (nokill, killswitch) and the baseline they restore
    def _owned(self, actuator: str) -> list[Claim]:
        return [c for c in self.claims.for_actuator(actuator) if c.source.kind in OWNED_KINDS]

    def _add_owned(self, claim: Claim, belief: Belief) -> None:
        if not self._owned(claim.actuator) and claim.actuator not in self.owned_baseline:
            self.owned_baseline[claim.actuator] = self.current_value(claim.actuator, belief)
        self.claims.upsert(claim)

    def _restore_released(self, actuators: Iterable[str], belief: Belief, now: float) -> None:
        for a in sorted(set(actuators)):
            if self._owned(a) or a not in self.owned_baseline:
                continue
            base = self.owned_baseline.pop(a)
            if base is None or is_hazardous(a, base):
                continue
            if any(c.source.kind in ("agent", "operator") for c in self.claims.for_actuator(a)):
                continue
            if self.current_value(a, belief) == base:
                continue
            self.claims.remove_where(lambda c, a=a: c.actuator == a and c.source.kind == "restore")
            self.claims.upsert(Claim(a, base, RESTORE, now, now + 30.0, "restore value from before the hold",
                                     "restore", created_tick=belief.tick))

    def _sync_nokill(self, wants, belief: Belief, now: float) -> None:
        desired = {(w.actuator, w.origin): w for w in wants}
        released: set[str] = set()
        for c in self.claims.by_source_kind("nokill"):
            if (c.actuator, c.origin) not in desired:
                self.claims.remove(c)
                released.add(c.actuator)
                self.audit.record("claim", event="released", tick=belief.tick, **c.to_dict(now))
        for (a, origin), w in desired.items():
            existing = self.claims.get(a, ("nokill", origin))
            if existing is None:
                c = Claim(a, w.value, NOKILL, now, None, w.reason, origin, created_tick=belief.tick)
                self._add_owned(c, belief)
                self.audit.record("claim", event="raised", tick=belief.tick, **c.to_dict(now))
            else:
                existing.value, existing.reason = w.value, w.reason
        self._restore_released(released, belief, now)

    # ------------------------------------------------------------------
    # the tick loop
    def step(self) -> bool:
        with self.lock:
            previous = self.model.store.latest()
            res = self.model.poll()
            if self.model.take_reset():
                self._reset_runtime("plant tick went back (new episode or reset)")
            belief = self.model.belief
            self._log_mode_transitions()
            if not res.ok:
                if belief.plant_mode == PlantMode.DEGRADED and belief.racks:
                    self._supervise(belief)
                return False
            self.guarantee.profile = self.model.profile
            self._clean_pending(belief)
            ev = self.guarantee.update(belief, previous, self.writer.wrote_since)
            for alert in ev.alerts:
                self._alert(alert.pop("alert"), tick=belief.tick, **alert)
            for a, old, new in ev.changed:
                self.audit.record("guarantee", actuator=a, tick=belief.tick, old=old.value, new=new.value,
                                  note=self.guarantee.setpoints[a].note if a in self.guarantee.setpoints else "")
            self._supervise(belief, set(ev.drifted))
            self._write_state_file()
            return True

    def _supervise(self, belief: Belief, drifted: set[str] | None = None) -> None:
        drifted = drifted or set()
        now = time.monotonic()
        current = self.current_values(belief)
        wants, _releases = self.supervisor.evaluate(belief, current, self._overlay(), self.guarantee.statuses())
        self._sync_nokill(wants, belief, now)
        for c in self.claims.expire(now):
            self.audit.record("claim", event="expired", tick=belief.tick, **c.to_dict(now))
        for a in sorted(set(self.claims.actuators()) | drifted):
            res = self._arbitrate(a, belief, now)
            self._apply(res, belief, drift=a in drifted)
            if a in drifted and res.winner is None:
                self.guarantee.setpoints.pop(a, None)   # nobody wants the old value: accept, alert stays
        self._conflicts(belief)

    def _conflicts(self, belief: Belief) -> None:
        limit = int(self.cfg["obligation_deadline_ticks"])
        for c in self.claims.by_source_kind("nokill"):
            if c.state != "pending" or c.created_tick is None or belief.tick is None:
                continue
            if belief.tick - c.created_tick >= limit and c.claim_id not in self._conflicts_alerted:
                self._conflicts_alerted.add(c.claim_id)
                self._alert("RULE_CONFLICT", tick=belief.tick, actuator=c.actuator, value=c.value,
                            origin=c.origin, blocked_by=list(c.last_verdict.rule_ids) if c.last_verdict else [],
                            detail=(c.last_verdict.reason[:300] if c.last_verdict else ""))

    def _log_mode_transitions(self) -> None:
        for t in self.model.drain_transitions():
            self.audit.record("mode", **t)

    # ------------------------------------------------------------------
    # user commands
    def submit(self, source: Source, actuator: str, raw_value: Any, origin: str = "command",
               ttl_s: float | None = None, ack_rules: Iterable[str] = (), note: str = "") -> tuple[dict, int]:
        """Agent or operator command. Returns (response body, HTTP status)."""
        with self.lock:
            t0 = time.monotonic()
            did = new_id("d")
            belief = self.model.belief
            parsed = parse_actuator(actuator)
            value = coerce_value(raw_value)
            if parsed is None:
                return self._decided(did, source, actuator, raw_value, False, ("L99",), "invalid actuator name",
                                     belief, t0, body={"error": "invalid actuator name"}, status=400)
            if value is None:
                return self._decided(did, source, actuator, raw_value, False, ("L99",), "value must be 0 or 1",
                                     belief, t0, body={"error": "value must be 0 or 1 for actuator commands"},
                                     status=400)
            if belief.snapshot is not None and belief.snapshot.actuators and actuator not in belief.snapshot.actuators:
                return self._decided(did, source, actuator, value, False, ("L99",), "unknown actuator", belief, t0,
                                     body={"error": f"Actuator {actuator} not found"}, status=404)
            if source.kind == "agent" and "ai_stop" in self.killswitches:
                return self._decided(did, source, actuator, value, False, ("KS-AI",),
                                     "the ai_stop kill switch is engaged", belief, t0)
            if (parsed[1], value) in CRITICAL:
                self.model.refresh_for_critical(float(self.cfg["critical_max_age_s"]))
                if self.model.take_reset():
                    self._reset_runtime("plant tick went back (seen by a critical refresh)")
                belief = self.model.belief
            now = time.monotonic()
            ttl = self._ttl(source, ttl_s)
            claim = Claim(actuator, value, source, now, None if ttl is None else now + ttl,
                          note or f"{source.kind} command", origin, frozenset(ack_rules), created_tick=belief.tick)
            self.claims.upsert(claim)
            res = self._arbitrate(actuator, belief, now)
            gate_blocked = claim.last_verdict is not None and not claim.last_verdict.allowed
            if gate_blocked and belief.age() > float(self.cfg["fresh_block_age_s"]):
                # Never block on data that may predate the event: re-check on a fresh snapshot.
                if self.model.refresh_for_critical(float(self.cfg["fresh_block_age_s"])):
                    if self.model.take_reset():
                        self._reset_runtime("plant tick went back (seen by a re-check refresh)")
                    belief = self.model.belief
                    claim.last_verdict, claim.state = None, "evaluated"
                    self.claims.upsert(claim)
                    res = self._arbitrate(actuator, belief, time.monotonic())

            if res.winner is claim or claim.state == "agrees":
                if res.winner is claim:
                    r = self._apply(res, belief, from_submit=True)
                else:  # a stronger claim already holds this value: forward the no-op for the real body
                    r = self.writer.write(actuator, value, belief.tick)
                if r is None or not r.ok:
                    if source.kind == "agent":
                        self.claims.remove(claim)
                    if r is not None and 400 <= r.status < 500:
                        return self._decided(did, source, actuator, value, False, ("L99",), r.error or "rejected",
                                             belief, t0, body=r.body, status=r.status)
                    return self._decided(did, source, actuator, value, False, ("NET-01",),
                                         f"controller unreachable ({r.error if r else 'no write'}); failing closed",
                                         belief, t0)
                body = dict(r.body)
                return self._decided(did, source, actuator, value, True, (), "applied", belief, t0, body=body,
                                     claim=claim)

            winner = res.winner
            v = claim.last_verdict
            if v is not None and not v.allowed:
                ids, reason, held = v.rule_ids, v.reason, None
            else:
                ids = ("HOLD",)
                reason = (f"held by {winner.source.name} ({winner.origin}) at {winner.value}" if winner
                          else "held by a stronger claim")
                held = winner
            if source.kind == "agent" or claim.hazardous:
                self.claims.remove(claim)
            extra = {"held_by": held.source.name, "held_value": held.value, "held_origin": held.origin} if held else {}
            return self._decided(did, source, actuator, value, False, ids, reason, belief, t0, extra=extra,
                                 claim=claim)

    def _decided(self, did: str, source: Source, actuator: str, value: Any, allowed: bool, ids: tuple[str, ...],
                 reason: str, belief: Belief, t0: float, body: dict | None = None, status: int = 200,
                 extra: dict | None = None, claim: Claim | None = None) -> tuple[dict, int]:
        latency = (time.monotonic() - t0) * 1000
        self.latencies_ms.append(latency)
        del self.latencies_ms[:-5000]
        parsed = parse_actuator(actuator) if isinstance(actuator, str) else None
        rack = belief.racks.get(parsed[0]) if parsed else None
        in_table = claim is not None and self.claims.get(claim.actuator, claim.key) is claim
        self.audit.record("decision", decision_id=did, source=source.name, priority=int(source.priority),
                          actuator=actuator, requested=value, verdict="allowed" if allowed else "blocked",
                          rule_ids=list(ids), reason=reason[:500], tick=belief.tick,
                          snapshot_version=belief.version, plant_mode=belief.plant_mode.value,
                          rack_mode=rack.mode.value if rack else None,
                          claim_state=(claim.state if in_table else "rejected") if claim else None,
                          claim_stack=self.claims.stack(actuator) if parsed else [], latency_ms=round(latency, 3),
                          **(extra or {}))
        if body is None:
            body = {"status": "blocked", "name": actuator, "requested": value, "reason": reason,
                    "rule_ids": list(ids), "blocked_by": "wavebreaker", **(extra or {})}
        body = dict(body)
        body["decision_id"] = did
        if claim is not None and source.kind == "operator":
            body["claim_state"] = claim.state if in_table else "rejected"
        return body, status

    # ------------------------------------------------------------------
    # operators
    def hold(self, source: Source, actuator: str, value: Any, ttl_s: float | None = None,
             ack_rules: Iterable[str] = (), note: str = "") -> tuple[dict, int]:
        acks = set(ack_rules or ())
        bad = sorted(acks - ACKNOWLEDGEABLE)
        if bad:
            return {"error": f"only asset/availability rules can be acknowledged, not {bad}"}, 400
        return self.submit(source, actuator, value, origin="hold", ttl_s=ttl_s, ack_rules=acks,
                           note=note or "operator hold")

    def release_hold(self, source: Source, actuator: str) -> tuple[dict, int]:
        with self.lock:
            claim = self.claims.get(actuator, (source.name, ""))
            if claim is None:
                return {"error": f"no hold by {source.name} on {actuator}"}, 404
            self.claims.remove(claim)
            belief, now = self.model.belief, time.monotonic()
            self.audit.record("claim", event="released", tick=belief.tick, **claim.to_dict(now))
            self._apply(self._arbitrate(actuator, belief, now), belief)
            self._save()
            return {"status": "released", "actuator": actuator}, 200

    def holds(self) -> list[dict]:
        now = time.monotonic()
        with self.lock:
            return [c.to_dict(now) for c in self.claims.by_source_kind("operator")]

    # ------------------------------------------------------------------
    # kill switches
    def killswitch(self, source: Source, switch: str, action: str, rack: int | None = None) -> tuple[dict, int]:
        if switch not in KILLSWITCHES or action not in ("engage", "reset"):
            return {"error": f"switch must be one of {KILLSWITCHES}, action engage|reset"}, 400
        with self.lock:
            belief, now = self.model.belief, time.monotonic()
            racks = sorted(belief.racks) or list(range(1, 11))
            if switch == "rack_safe":
                if rack is None or int(rack) not in racks:
                    return {"error": f"rack must be one of {racks}"}, 400
                name = f"rack_safe:{int(rack)}"
            else:
                name = switch
            touched: list[str] = []
            if action == "engage":
                self.killswitches[name] = {"switch": switch, "rack": rack, "by": source.name, "since": time.time()}
                if switch == "ai_stop":
                    for c in self.claims.remove_where(lambda c: c.source.kind == "agent"):
                        self.audit.record("claim", event="removed", why="ai_stop", tick=belief.tick, **c.to_dict(now))
                else:
                    for r in ([int(rack)] if switch == "rack_safe" else racks):
                        for kind, value in RACK_SAFE_CLAIMS:
                            a = f"rack{r}-{kind}"
                            c = Claim(a, value, source, now, None, f"kill switch {name}", name,
                                      frozenset(ACKNOWLEDGEABLE), created_tick=belief.tick)
                            self._add_owned(c, belief)
                            touched.append(a)
            else:
                if name not in self.killswitches:
                    return {"error": f"{name} is not engaged"}, 404
                del self.killswitches[name]
                gone = self.claims.remove_where(lambda c: c.source.kind == "killswitch" and c.origin == name)
                touched = [c.actuator for c in gone]
                self._restore_released(touched, belief, now)
            self.audit.record("decision", source=source.name, priority=int(Priority.KILLSWITCH), actuator=None,
                              requested=f"{name}:{action}", verdict="applied", rule_ids=[],
                              reason=f"kill switch {name} {action}", tick=belief.tick)
            for a in sorted(set(touched)):
                self._apply(self._arbitrate(a, belief, now), belief, from_submit=True)
            self._save()
            return {"status": "engaged" if action == "engage" else "reset", "switch": name,
                    "killswitches": self.killswitches}, 200

    # ------------------------------------------------------------------
    # lifecycle
    def _reset_runtime(self, why: str) -> None:
        self.supervisor.reset()
        self.guarantee.reset()
        self.writer.reset()
        self.pending.clear()
        self.last_change_tick.clear()
        self.owned_baseline.clear()
        self._last_winner.clear()
        self._conflicts_alerted.clear()
        self._alert_last.clear()
        dropped = self.claims.remove_where(lambda c: c.source.kind != "killswitch")
        for c in self.claims.all():
            self.owned_baseline.setdefault(c.actuator, None)
        self.audit.record("episode_boundary", why=why, dropped_claims=len(dropped),
                          kept_killswitches=sorted(self.killswitches))

    def reset(self) -> None:
        """New episode (harness) or operator reset: forget the plant, keep kill switches."""
        with self.lock:
            self.model.reset()
            self.model.take_reset()
            self._reset_runtime("explicit reset")

    def start(self) -> None:
        self.model.load_capabilities(force=True)
        self.guarantee.profile = self.model.profile
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="wavebreaker-tick")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        interval = 1.0 / float(self.cfg["tick_hz"])
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.step()
                self.model.load_capabilities()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("tick loop error")
            self._stop.wait(max(0.0, interval - (time.monotonic() - started)))

    # ------------------------------------------------------------------
    # persistence and state
    def _save(self) -> None:
        if self.persist:
            try:
                self.persist.save(self.killswitches, list(self.claims.all()))
            except OSError:
                log.exception("could not persist claims")

    def _load_persisted(self) -> None:
        switches, claims = self.persist.load()
        self.killswitches = switches
        for c in claims:
            self.claims.upsert(c)
            if c.source.kind in OWNED_KINDS:
                self.owned_baseline.setdefault(c.actuator, None)
        if switches or claims:
            log.warning("restored %d kill switches and %d claims from %s", len(switches), len(claims),
                        self.persist.path)

    def view_context(self) -> ViewContext:
        with self.lock:
            now = time.monotonic()
            extra: dict[str, Any] = {}
            for a, sp in self.guarantee.setpoints.items():
                extra.setdefault(a, {})["guarantee"] = sp.to_dict()
            for a in self.claims.actuators():
                extra.setdefault(a, {})["claims"] = self.claims.stack(a, now)
            return ViewContext(self.model.belief, self.model.store, extra)

    def state(self) -> dict[str, Any]:
        with self.lock:
            b = self.model.belief
            now = time.monotonic()
            racks = []
            for r, s in sorted(b.racks.items()):
                acts = {}
                for a in b.actuator_names():
                    if not a.startswith(f"rack{r}-"):
                        continue
                    d = b.actuator_detail(a)
                    sp = self.guarantee.setpoints.get(a)
                    stack = self.claims.stack(a, now)
                    acts[a.split("-", 1)[1]] = {
                        "commanded": d.get("commanded"), "effective": d.get("effective"),
                        "faulted": d.get("faulted"), "status": sp.status.value if sp else None,
                        "held_by": next((c["source"] + ":" + c["origin"] for c in stack if c["state"] == "winning"), None),
                        "claims": stack}
                racks.append({"rack_id": r, "mode": s.mode.value, "occupancy": s.occupancy.value,
                              "presence": s.presence, "fire": s.fire_level, "fire_phase": s.fire_phase,
                              "atmosphere": s.atmosphere.value, "hazards": s.real_hazards,
                              "temperature": s.worst.get("temperature"), "smoke": s.worst.get("smoke"),
                              "oxygen": s.worst.get("oxygen"), "gas_agent": s.worst.get("gas_agent"),
                              "power_kw": s.power_kw, "humidity": s.humidity, "energised": s.energised,
                              "wet": s.wet, "egress": s.egress.value, "sensor_faults": s.sensor_faults,
                              "actuators": acts})
            lat = sorted(self.latencies_ms)
            return {
                "time": time.time(), "tick": b.tick, "plant_mode": b.plant_mode.value,
                "snapshot_age_s": None if b.snapshot is None else round(b.age(), 2),
                "profile": self.model.profile, "last_error": self.model.last_error,
                "killswitches": self.killswitches, "racks": racks,
                "alerts": self.audit.alerts(30),
                "decisions": self.audit.recent(150, kinds=("decision", "write", "alert")),
                "counts": dict(self.audit.counts),
                "latency_ms": {"n": len(lat), "p50": lat[len(lat) // 2] if lat else None,
                               "p99": lat[int(len(lat) * 0.99)] if lat else None},
            }

    def _write_state_file(self) -> None:
        if not self.state_dir:
            return
        try:
            tmp = self.state_dir / "state.json.tmp"
            tmp.write_text(json.dumps(self.state(), default=str), encoding="utf-8")
            tmp.replace(self.state_dir / "state.json")
        except OSError:
            log.exception("could not write state file")
