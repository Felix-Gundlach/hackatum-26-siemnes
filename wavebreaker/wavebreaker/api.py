"""HTTP API: agent (controller-compatible), human supervisor, killswitch, dashboard.

Each actor has its own bearer token; only Wavebreaker holds the controller
token. Agent reads are served from the Observer's snapshot (one reader).
"""

from __future__ import annotations

import hmac
import re
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_file

from . import agent_view
from .core import Wavebreaker

CACHED_FOR_A_MINUTE = {"/capabilities", "/sensors"}
ON_DEMAND = [re.compile(p) for p in (r"^/health$", r"^/capabilities$", r"^/sensors$",
                                     r"^/sensors/[A-Za-z0-9_-]+/history$", r"^/actuator/[A-Za-z0-9_-]+$")]


def _bearer() -> str:
    h = request.headers.get("Authorization", "")
    return h[7:] if h.startswith("Bearer ") else ""


def _matches(token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(_bearer(), token)


def create_app(core: Wavebreaker, agent_token: str, supervisor_token: str | None,
               killswitch_token: str | None) -> Flask:
    app = Flask(__name__)
    mode = core.cfg.agent_view

    def deny(rule: str, message: str, status: int):
        core.audit.record(kind="request", source="api", verdict="blocked", rule=rule,
                          path=request.path, method=request.method, reason=message)
        return jsonify({"error": message, "rule": rule}), status

    def require(token: str | None, who: str):
        if not token:
            return jsonify({"error": f"{who} interface disabled: set {who.upper()}_TOKEN"}), 503
        if not _matches(token):
            return deny("AUTH-01", "authentication required", 401)
        return None

    def payload() -> dict[str, Any]:
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    # ------------------------------------------------------------ dashboard
    @app.get("/safety")
    def dashboard():
        return send_file(Path(__file__).with_name("dashboard.html"))

    @app.get("/safety/state")
    def safety_state():
        return jsonify(core.state())

    # ------------------------------------------------------------ human supervisor
    @app.post("/safety/human/claim")
    def human_claim():
        if (r := require(supervisor_token, "supervisor")):
            return r
        p = payload()
        return jsonify(core.human_claim(str(p.get("name", "")), p.get("value"), str(p.get("reason", ""))))

    @app.post("/safety/human/release")
    def human_release():
        if (r := require(supervisor_token, "supervisor")):
            return r
        return jsonify(core.human_release(str(payload().get("name", ""))))

    @app.get("/safety/human/claims")
    def human_claims():
        if (r := require(supervisor_token, "supervisor")):
            return r
        with core.lock:
            return jsonify({"claims": [c.to_dict() for c in core.store.human.values()],
                            "revocations": core.revocations})

    # ------------------------------------------------------------ killswitch
    @app.post("/safety/killswitch/engage")
    def ks_engage():
        if (r := require(killswitch_token, "killswitch")):
            return r
        p = payload()
        return jsonify(core.killswitch_engage(str(p.get("reason", "")), p.get("preset")))

    @app.post("/safety/killswitch/command")
    def ks_command():
        if (r := require(killswitch_token, "killswitch")):
            return r
        p = payload()
        body, status = core.killswitch_command(str(p.get("name", "")), p.get("value"), str(p.get("reason", "")))
        return jsonify(body), status

    @app.post("/safety/killswitch/release")
    def ks_release():
        if (r := require(killswitch_token, "killswitch")):
            return r
        return jsonify(core.killswitch_release())

    # ------------------------------------------------------------ agent: command
    @app.post("/actuator/<name>/command")
    def command(name: str):
        if not _matches(agent_token):
            return deny("AUTH-01", "authentication required", 401)
        body, status = core.agent_command(name, payload().get("value"))
        return jsonify(body), status

    # ------------------------------------------------------------ agent: reads
    @app.get("/sensors/readings")
    def readings():
        if not _matches(agent_token):
            return deny("AUTH-01", "authentication required", 401)
        with core.lock:
            if core.snapshot is None:
                return jsonify({"error": "no plant observation yet"}), 503
            return jsonify(agent_view.readings_response(core.snapshot, request.args.to_dict(), core.safety_view(), mode))

    @app.get("/actuators")
    def actuators():
        if not _matches(agent_token):
            return deny("AUTH-01", "authentication required", 401)
        with core.lock:
            if core.snapshot is None:
                return jsonify({"error": "no plant observation yet"}), 503
            return jsonify(agent_view.actuators_response(core.snapshot, core.held_view, mode))

    @app.get("/simulation/events")
    def events():
        if not _matches(agent_token):
            return deny("AUTH-01", "authentication required", 401)
        try:
            limit = int(request.args.get("limit", 50))
        except ValueError:
            limit = 50
        with core.lock:
            snap = core.snapshot
        if snap is not None and limit <= core.cfg.events_limit:
            return jsonify(agent_view.events_response(snap, limit))
        status, body = core.observer.cached_get("/simulation/events", {"limit": limit})
        return jsonify(body), status

    @app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    def other(path: str):
        route = "/" + path
        if route != "/health" and not _matches(agent_token):
            return deny("AUTH-01", "authentication required", 401)
        if request.method != "GET" or not any(p.match(route) for p in ON_DEMAND):
            return deny("NET-02", f"{request.method} {route} is not available through the safety layer", 403)
        ttl = 60.0 if route in CACHED_FOR_A_MINUTE else None
        try:
            status, body = core.observer.cached_get(route, request.args.to_dict(), ttl)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"controller unreachable: {exc}"}), 502
        if route == "/capabilities" and status == 200:
            body = agent_view.capabilities_response(body, mode)
        return jsonify(body), status

    return app
