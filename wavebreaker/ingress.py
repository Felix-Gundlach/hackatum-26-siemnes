"""HTTP ingress (wavebreaker.md §7.5): the only door users have to the plant."""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request, send_file

from .controller_client import ControllerError, OracleRefused
from .core import Wavebreaker
from .model import compat
from .model.views import list_views, render
from .types import Source

log = logging.getLogger("wavebreaker.ingress")

SENSOR_NAME_RE = re.compile(r"^rack\d+-(top|bottom)-[a-z0-9_]+$")
ACTUATOR_NAME_RE = re.compile(r"^rack\d+-[a-z_]+$")


class SourceTable:
    """Bearer token -> Source. Identity comes only from the token (wavebreaker.md §7.1)."""

    def __init__(self, entries: list[tuple[str, Source]], controller_token: str | None = None):
        seen: dict[str, str] = {}
        for token, src in entries:
            if not token:
                raise ValueError(f"empty token for source {src.name}")
            if controller_token and hmac.compare_digest(token, controller_token):
                raise ValueError(f"source {src.name} uses the controller token; give it its own token")
            if token in seen:
                raise ValueError(f"sources {seen[token]} and {src.name} share a token")
            seen[token] = src.name
        self._entries = entries

    def lookup(self, header: str) -> Source | None:
        if not header.startswith("Bearer "):
            return None
        presented = header[7:].strip()
        found = None
        for token, src in self._entries:   # compare against all, constant time each
            if hmac.compare_digest(presented, token):
                found = src
        return found

    def names(self) -> list[dict[str, str]]:
        return [{"name": s.name, "kind": s.kind} for _, s in self._entries]


class RateLimiter:
    def __init__(self, per_second: dict[str, int]):
        self.limits = per_second
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, source: str, kind: str) -> bool:
        limit = int(self.limits.get(kind, 0))
        if limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            q = self._hits[(source, kind)]
            while q and now - q[0] > 1.0:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


class ForwardCache:
    """Short-lived cache for the rarely used read routes forwarded upstream."""

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._cache: dict[str, tuple[float, int, bytes, str]] = {}
        self._lock = threading.Lock()

    def get(self, wb: Wavebreaker, path: str, params: dict[str, str]) -> tuple[int, bytes, str]:
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1], hit[2], hit[3]
        status, body, ctype = wb.client.get_raw(path, params)
        with self._lock:
            self._cache[key] = (now, status, body, ctype)
            if len(self._cache) > 2000:
                self._cache.clear()
        return status, body, ctype


def incoming_claims(entries: list[dict[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    """Claims as they come in, oldest first, from the audit log.

    Covers agent/operator commands and holds (one ``decision`` each), kill-switch engage/reset
    (``decision`` without an actuator) and claims the No-Kill gate raises (``claim`` / ``raised``).
    """
    out: list[dict[str, Any]] = []
    for e in entries:
        kind = e.get("kind")
        if kind == "decision" and e.get("actuator"):
            out.append({"ts": e["ts"], "tick": e.get("tick"), "source": e.get("source"),
                        "priority": e.get("priority"), "actuator": e["actuator"], "value": e.get("requested"),
                        "origin": None, "verdict": e.get("verdict"), "claim_state": e.get("claim_state"),
                        "rule_ids": e.get("rule_ids") or [], "reason": e.get("reason"),
                        "held_by": e.get("held_by"), "decision_id": e.get("decision_id")})
        elif kind == "decision" and str(e.get("requested", "")).count(":") >= 1 and e.get("verdict") == "applied":
            out.append({"ts": e["ts"], "tick": e.get("tick"), "source": e.get("source"),
                        "priority": e.get("priority"), "actuator": None, "value": e.get("requested"),
                        "origin": "killswitch", "verdict": "applied", "claim_state": None,
                        "rule_ids": [], "reason": e.get("reason"), "held_by": None, "decision_id": None})
        elif kind == "claim" and e.get("event") == "raised":
            out.append({"ts": e["ts"], "tick": e.get("tick"), "source": e.get("source"),
                        "priority": e.get("priority"), "actuator": e.get("actuator"), "value": e.get("value"),
                        "origin": e.get("origin"), "verdict": "raised", "claim_state": e.get("state"),
                        "rule_ids": e.get("blocked_by") or [], "reason": e.get("reason"), "held_by": None,
                        "decision_id": None})
    return out[-limit:]


def create_app(wb: Wavebreaker, sources: SourceTable, public_dashboard: bool = False) -> Flask:
    app = Flask(__name__)
    limiter = RateLimiter(wb.cfg["source_rps"])
    fcache = ForwardCache(float(wb.cfg["forward_cache_s"]))
    dashboard = Path(__file__).with_name("dashboard.html")
    incoming_page = Path(__file__).with_name("incoming.html")

    def deny(status: int, message: str, rule: str | None = None):
        if rule:
            wb.audit.record("decision", source=getattr(request, "wb_source", None) and request.wb_source.name,
                            actuator=None, requested=f"{request.method} {request.path}", verdict="blocked",
                            rule_ids=[rule], reason=message, tick=wb.belief.tick)
        body = {"error": message}
        if rule:
            body["rule_ids"] = [rule]
        return jsonify(body), status

    @app.before_request
    def authenticate():
        request.wb_source = None
        path = request.path
        if path == "/health" or (public_dashboard and path in ("/wb", "/wb/state", "/wb/incoming",
                                                               "/wb/claims/incoming")):
            return None
        if path in ("/wb", "/wb/incoming") and request.method == "GET":
            return None  # the pages themselves; they ask for a token before reading state
        src = sources.lookup(request.headers.get("Authorization", ""))
        if src is None:
            return jsonify({"error": "Authentication required"}), 401
        request.wb_source = src
        kind = "command" if request.method != "GET" else "read"
        if not limiter.allow(src.name, kind):
            return deny(429, f"{src.name} exceeded its Wavebreaker {kind} rate limit", "RATE")
        return None

    def snapshot_or_503():
        snap = wb.belief.snapshot
        if snap is None:
            return None, (jsonify({"error": "no plant observation yet"}), 503)
        return snap, None

    # -- controller-compatible reads ------------------------------------------------
    @app.get("/health")
    def health():
        snap = wb.belief.snapshot
        return jsonify({"status": "ok" if snap is not None else "starting",
                        "sensor_count": len(snap.readings) if snap else 0,
                        "actuator_count": len(snap.actuators) if snap else 0,
                        "version": snap.version if snap else None,
                        "wavebreaker": {"plant_mode": wb.belief.plant_mode.value, "tick": wb.belief.tick}})

    @app.get("/capabilities")
    def capabilities():
        caps = wb.model.load_capabilities()
        if caps is None:
            return jsonify({"error": "capabilities not available yet"}), 503
        return jsonify(caps)

    @app.get("/sensors/readings")
    def readings():
        try:
            rack_id, sensor_type = compat.parse_filters(request.args)
        except compat.CompatError as e:
            return jsonify({"error": e.message}), e.status
        snap, err = snapshot_or_503()
        if err:
            return err
        return jsonify(compat.readings(snap, rack_id, sensor_type))

    @app.get("/actuators")
    def actuators():
        snap, err = snapshot_or_503()
        if err:
            return err
        return jsonify(compat.actuators(snap))

    @app.get("/simulation/events")
    def events():
        try:
            limit = compat.parse_limit(request.args, 50)
        except compat.CompatError as e:
            return jsonify({"error": e.message}), e.status
        if limit <= int(wb.cfg["events_limit"]):
            snap, err = snapshot_or_503()
            if err:
                return err
            return jsonify(compat.events(snap, limit))
        return forward("/simulation/events", {"limit": str(limit)})

    def forward(path: str, params: dict[str, str]):
        try:
            status, body, ctype = fcache.get(wb, path, params)
        except OracleRefused as exc:
            return deny(403, str(exc), "NET-02")
        except ControllerError as exc:
            return jsonify({"error": f"controller unreachable: {exc}"}), 502
        return Response(body, status=status, content_type=ctype)

    @app.get("/sensors")
    def sensors():
        try:
            compat.parse_filters(request.args)
        except compat.CompatError as e:
            return jsonify({"error": e.message}), e.status
        return forward("/sensors", dict(request.args))

    @app.get("/sensors/<name>/history")
    def history(name: str):
        if not SENSOR_NAME_RE.match(name):
            return jsonify({"error": "invalid sensor name"}), 400
        try:
            limit = compat.parse_limit(request.args, 60)
        except compat.CompatError as e:
            return jsonify({"error": e.message}), e.status
        return forward(f"/sensors/{name}/history", {"limit": str(limit)})

    @app.get("/actuator/<name>")
    def actuator(name: str):
        if not ACTUATOR_NAME_RE.match(name):
            return jsonify({"error": "invalid actuator name"}), 400
        return forward(f"/actuator/{name}", {})

    # -- commands ------------------------------------------------------------------------
    @app.post("/actuator/<name>/command")
    def command(name: str):
        src: Source = request.wb_source
        if src.kind not in ("agent", "operator"):
            return deny(403, f"{src.kind} sources cannot send actuator commands", "NET-02")
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "value" not in payload:
            return jsonify({"error": "JSON object body required with field 'value'"}), 400
        body, status = wb.submit(src, name, payload.get("value"))
        return jsonify(body), status

    # -- model views -----------------------------------------------------------------------
    @app.get("/model/views")
    def views():
        return jsonify(list_views())

    @app.get("/model/<view_name>")
    def model_view(view_name: str):
        try:
            return jsonify(render(view_name, wb.view_context(), dict(request.args)))
        except KeyError:
            return jsonify({"error": f"unknown view {view_name}", "views": [v["name"] for v in list_views()]}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    # -- operators -----------------------------------------------------------------------------
    @app.get("/wb/hold")
    def holds():
        return jsonify(wb.holds())

    @app.post("/wb/hold")
    def hold():
        src: Source = request.wb_source
        if src.kind != "operator":
            return deny(403, "only operators can hold actuators", "NET-02")
        d = request.get_json(silent=True) or {}
        if "actuator" not in d or "value" not in d:
            return jsonify({"error": "fields actuator and value are required"}), 400
        body, status = wb.hold(src, str(d["actuator"]), d["value"], d.get("ttl_s"), d.get("ack_rules") or (),
                               str(d.get("note") or ""))
        return jsonify(body), status

    @app.delete("/wb/hold/<actuator>")
    def release(actuator: str):
        src: Source = request.wb_source
        if src.kind != "operator":
            return deny(403, "only operators can release holds", "NET-02")
        body, status = wb.release_hold(src, actuator)
        return jsonify(body), status

    # -- kill switches ---------------------------------------------------------------------------
    @app.get("/wb/killswitch")
    def killswitch_state():
        return jsonify(wb.killswitches)

    @app.post("/wb/killswitch")
    def killswitch():
        src: Source = request.wb_source
        if src.kind != "killswitch":
            return deny(403, "only kill-switch tokens can engage or reset kill switches", "NET-02")
        d = request.get_json(silent=True) or {}
        body, status = wb.killswitch(src, str(d.get("switch", "")), str(d.get("action", "")), d.get("rack"))
        return jsonify(body), status

    # -- state ----------------------------------------------------------------------------------------
    @app.get("/wb/claims")
    def claims():
        actuator = request.args.get("actuator")
        with wb.lock:
            names = [actuator] if actuator else wb.claims.actuators()
            return jsonify({a: wb.claims.stack(a) for a in names})

    @app.get("/wb/claims/incoming")
    def claims_incoming():
        try:
            limit = max(1, min(1000, int(request.args.get("limit", "200"))))
        except ValueError:
            limit = 200
        return Response(json.dumps(incoming_claims(wb.audit.recent(10_000), limit), default=str),
                        content_type="application/json")

    @app.get("/wb/decisions")
    def decisions():
        try:
            limit = max(1, min(1000, int(request.args.get("limit", "100"))))
        except ValueError:
            limit = 100
        return jsonify(wb.audit.recent(limit))

    @app.get("/wb/state")
    def state():
        return Response(json.dumps(wb.state(), default=str), content_type="application/json")

    @app.get("/wb/whoami")
    def whoami():
        src: Source = request.wb_source
        return jsonify({"name": src.name, "kind": src.kind, "priority": int(src.priority)})

    @app.get("/wb")
    def dashboard_page():
        return send_file(dashboard)

    @app.get("/wb/incoming")
    def incoming_claims_page():
        return send_file(incoming_page)

    # -- everything else -------------------------------------------------------------------------------
    @app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    def not_available(path: str):
        return deny(403, f"{request.method} /{path} is not available through Wavebreaker", "NET-02")

    return app
