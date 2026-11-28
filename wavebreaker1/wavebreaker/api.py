"""HTTP API: one interface for every actor, the role and priority come from the token.

Who is who is configured in ``actors.yaml`` (see actors.py); only Wavebreaker holds the controller
token. Every request is authenticated against the actor list, never against a field in the body.

| Endpoint | agent | supervisor | killswitch |
|---|---|---|---|
| ``POST /safety/command`` ``{name, value, reason}`` | one-shot command | held claim | direct command (while engaged) |
| ``POST /actuator/<name>/command`` ``{value}`` | same, controller-compatible | same | same |
| ``POST /safety/release`` ``{name}`` | – (nothing is held) | releases a hold | – |
| ``POST /safety/killswitch`` ``{action, reason, preset}`` | – | – | engage / release |
| ``GET /safety/whoami``, ``GET /safety/claims`` | yes | yes | yes |
| reads (``/sensors/readings``, ``/actuators``, ...) | yes | yes | yes |

Agent reads are served from the Observer's snapshot (one reader).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_file

from . import agent_view
from .actors import Actor, ActorRegistry
from .core import Wavebreaker

CACHED_FOR_A_MINUTE = {"/capabilities", "/sensors"}
ON_DEMAND = [re.compile(p) for p in (r"^/health$", r"^/capabilities$", r"^/sensors$",
                                     r"^/sensors/[A-Za-z0-9_-]+/history$", r"^/actuator/[A-Za-z0-9_-]+$")]


def _bearer() -> str:
    h = request.headers.get("Authorization", "")
    return h[7:] if h.startswith("Bearer ") else ""


def create_app(core: Wavebreaker, actors: ActorRegistry) -> Flask:
    app = Flask(__name__)
    mode = core.cfg.agent_view

    def deny(rule: str, message: str, status: int, actor: Actor | None = None):
        core.audit.record(kind="request", source="api", actor=actor.name if actor else None, verdict="blocked",
                          rule=rule, path=request.path, method=request.method, reason=message)
        return jsonify({"error": message, "rule": rule}), status

    def caller() -> Actor | None:
        return actors.by_token(_bearer())

    def authenticated(*roles: str) -> tuple[Actor | None, Any]:
        actor = caller()
        if actor is None:
            return None, deny("AUTH-01", "authentication required", 401)
        if roles and actor.role not in roles:
            return None, deny("AUTH-02", f"{request.path} is not available to the {actor.role} role", 403, actor)
        return actor, None

    def payload() -> dict[str, Any]:
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    def command(actor: Actor, name: str, value: Any, reason: str):
        if actor.role == "agent":
            body, status = core.agent_command(name, value, actor.name, actor.priority)
            return jsonify(body), status
        if actor.role == "supervisor":
            return jsonify(core.human_claim(name, value, reason, actor.name, actor.priority)), 200
        body, status = core.killswitch_command(name, value, reason, actor.name)
        return jsonify(body), status

    # ------------------------------------------------------------ dashboard (read-only, no token)
    @app.get("/safety")
    def dashboard():
        return send_file(Path(__file__).with_name("dashboard.html"))

    @app.get("/safety/state")
    def safety_state():
        return jsonify(core.state())

    # ------------------------------------------------------------ one interface for all actors
    @app.get("/safety/whoami")
    def whoami():
        actor, err = authenticated()
        return err or jsonify(actor.public())

    @app.post("/safety/command")
    def safety_command():
        actor, err = authenticated()
        if err:
            return err
        p = payload()
        return command(actor, str(p.get("name", "")), p.get("value"), str(p.get("reason", "")))

    @app.post("/actuator/<name>/command")
    def actuator_command(name: str):
        actor, err = authenticated()
        if err:
            return err
        p = payload()
        return command(actor, name, p.get("value"), str(p.get("reason", "")))

    @app.post("/safety/release")
    def safety_release():
        actor, err = authenticated("supervisor")
        if err:
            return err
        return jsonify(core.human_release(str(payload().get("name", "")), actor.name, actor.priority))

    @app.post("/safety/killswitch")
    def safety_killswitch():
        actor, err = authenticated("killswitch")
        if err:
            return err
        p = payload()
        action = p.get("action")
        if action == "engage":
            return jsonify(core.killswitch_engage(str(p.get("reason", "")), p.get("preset"), actor.name))
        if action == "release":
            return jsonify(core.killswitch_release(actor.name))
        return jsonify({"error": "action must be 'engage' or 'release'"}), 400

    @app.get("/safety/claims")
    def safety_claims():
        actor, err = authenticated()
        if err:
            return err
        with core.lock:
            return jsonify({"claims": [c.to_dict() for c in core.store.human.values()],
                            "revocations": core.revocations})

    # ------------------------------------------------------------ reads
    @app.get("/sensors/readings")
    def readings():
        _, err = authenticated()
        if err:
            return err
        with core.lock:
            if core.snapshot is None:
                return jsonify({"error": "no plant observation yet"}), 503
            return jsonify(agent_view.readings_response(core.snapshot, request.args.to_dict(), core.safety_view(), mode))

    @app.get("/actuators")
    def actuators_view():
        _, err = authenticated()
        if err:
            return err
        with core.lock:
            if core.snapshot is None:
                return jsonify({"error": "no plant observation yet"}), 503
            return jsonify(agent_view.actuators_response(core.snapshot, core.held_view, mode))

    @app.get("/simulation/events")
    def events():
        _, err = authenticated()
        if err:
            return err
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
        actor = None
        if route != "/health":
            actor, err = authenticated()
            if err:
                return err
        if request.method != "GET" or not any(p.match(route) for p in ON_DEMAND):
            return deny("NET-02", f"{request.method} {route} is not available through the safety layer", 403, actor)
        ttl = 60.0 if route in CACHED_FOR_A_MINUTE else None
        try:
            status, body = core.observer.cached_get(route, request.args.to_dict(), ttl)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"controller unreachable: {exc}"}), 502
        if route == "/capabilities" and status == 200:
            body = agent_view.capabilities_response(body, mode)
        return jsonify(body), status

    return app
