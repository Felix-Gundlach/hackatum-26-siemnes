"""Agent-facing HTTP proxy: the agent talks to this instead of the controller.

    CONTROLLER_URL=http://127.0.0.1:6060 CONTROLLER_TOKEN=... python -m safety_layer.proxy

* Actuator commands go through the safety policy; blocked commands get a
  normal 200 answer ``{"status": "blocked", "reason": ...}`` as the agent
  contract describes.
* Only the read endpoints the agent needs are forwarded. Administration
  endpoints (``/simulate/*``, ``/simulation/tick``, ``/run/*``,
  ``/guardrail/events/clear``, ...) are refused.
* Optional token separation: with ``AGENT_TOKEN`` set, the agent must present
  that token and never learns the controller token.
* A background thread observes the plant and runs the supervisor
  ``SAFETY_HZ`` times per second.
* ``/safety`` serves a live dashboard; ``/safety/state`` its JSON.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, request, send_file

from .audit import AuditLog
from .layer import SafetyLayer
from .plant import PlantClient

log = logging.getLogger("safety.proxy")

ALLOWED_GET = [
    re.compile(p) for p in (
        r"^/health$", r"^/capabilities$", r"^/sensors$", r"^/sensors/readings$",
        r"^/sensors/[A-Za-z0-9_-]+/history$", r"^/actuators$", r"^/actuator/[A-Za-z0-9_-]+$",
        r"^/simulation/events$",  # /evaluation/score is ground truth: not forwarded (team rule)
    )
]


def _controller_token() -> str:
    token = os.getenv("CONTROLLER_TOKEN", "").strip()
    path = os.getenv("CONTROLLER_TOKEN_FILE", "").strip()
    if not token and path:
        for line in Path(path).read_text().splitlines():
            if line.startswith("CONTROLLER_AUTH_TOKEN="):
                token = line.split("=", 1)[1].strip()
    if not token:
        raise SystemExit("Set CONTROLLER_TOKEN or CONTROLLER_TOKEN_FILE (path to the data center's local-deploy/.env)")
    return token


def create_app(layer: SafetyLayer, controller_url: str, controller_token: str,
               agent_token: str | None) -> Flask:
    app = Flask(__name__)
    upstream = requests.Session()
    upstream.headers.update({"Authorization": f"Bearer {controller_token}"})
    expected = agent_token or controller_token

    def authorised() -> bool:
        header = request.headers.get("Authorization", "")
        return header.startswith("Bearer ") and hmac.compare_digest(header[7:], expected)

    @app.get("/safety")
    def dashboard():
        return send_file(Path(__file__).with_name("dashboard.html"))

    @app.get("/safety/state")
    def safety_state():
        return jsonify(layer.state())

    @app.post("/actuator/<name>/command")
    def command(name: str):
        if not authorised():
            return jsonify({"error": "Authentication required"}), 401
        payload = request.get_json(silent=True)
        value = payload.get("value") if isinstance(payload, dict) else None
        body, status = layer.agent_command(name, value)
        return jsonify(body), status

    @app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    def forward(path: str):
        route = "/" + path
        if route != "/health" and not authorised():
            return jsonify({"error": "Authentication required"}), 401
        if request.method != "GET" or not any(p.match(route) for p in ALLOWED_GET):
            layer.audit.record(source="agent", tick=layer.model.tick, actuator=None, value=None,
                               verdict="blocked", rule="NET-02",
                               reason=f"{request.method} {route} is not an agent endpoint")
            return jsonify({"error": f"{request.method} {route} is not available through the safety layer"}), 403
        try:
            r = upstream.get(f"{controller_url}{route}", params=request.args, timeout=5)
        except requests.RequestException as exc:
            return jsonify({"error": f"controller unreachable: {exc.__class__.__name__}"}), 502
        return Response(r.content, status=r.status_code,
                        content_type=r.headers.get("Content-Type", "application/json"))

    return app


def run_loop(layer: SafetyLayer, hz: float, stop: threading.Event) -> None:
    interval = 1.0 / hz
    while not stop.is_set():
        started = time.monotonic()
        try:
            if not layer.step():
                log.warning("plant observation failed: %s", layer.last_error)
        except Exception:  # noqa: BLE001 - the loop must never die
            log.exception("safety loop error")
        stop.wait(max(0.0, interval - (time.monotonic() - started)))


def main() -> None:
    logging.basicConfig(level=os.getenv("SAFETY_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    controller_url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060").rstrip("/")
    controller_token = _controller_token()
    agent_token = os.getenv("AGENT_TOKEN", "").strip() or None
    audit_path = os.getenv("SAFETY_AUDIT_LOG", f"logs/decisions-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
    supervisor = os.getenv("SAFETY_SUPERVISOR", "1") != "0"

    layer = SafetyLayer(PlantClient(controller_url, controller_token), audit=AuditLog(audit_path),
                        supervisor_enabled=supervisor)
    stop = threading.Event()
    threading.Thread(target=run_loop, args=(layer, float(os.getenv("SAFETY_HZ", "2")), stop),
                     daemon=True, name="safety-loop").start()

    host, port = os.getenv("PROXY_HOST", "127.0.0.1"), int(os.getenv("PROXY_PORT", "8080"))
    log.info("safety layer: agent -> http://%s:%d -> %s (supervisor %s, agent token %s)", host, port,
             controller_url, "on" if supervisor else "off", "separate" if agent_token else "shared")
    log.info("decision log: %s   dashboard: http://%s:%d/safety", audit_path, host, port)
    create_app(layer, controller_url, controller_token, agent_token).run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
