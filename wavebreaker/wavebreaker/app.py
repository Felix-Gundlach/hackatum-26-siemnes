"""Entry point: ``python -m wavebreaker``.

    CONTROLLER_URL=http://127.0.0.1:6060 \\
    CONTROLLER_TOKEN_FILE=../../datacenter/code/local-deploy/.env \\
    SUPERVISOR_TOKEN=... KILLSWITCH_TOKEN=... \\
    python -m wavebreaker
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from .api import create_app
from .audit import AuditLog
from .config import load_config
from .core import Wavebreaker
from .observer import PlantClient

log = logging.getLogger("wavebreaker")


def controller_token() -> str:
    token = os.getenv("CONTROLLER_TOKEN", "").strip()
    path = os.getenv("CONTROLLER_TOKEN_FILE", "").strip()
    if not token and path:
        for line in Path(path).read_text().splitlines():
            if line.startswith(("CONTROLLER_AUTH_TOKEN=", "AUTH_TOKEN=")):
                token = line.split("=", 1)[1].strip().strip('"')
                break
    if not token:
        raise SystemExit("Set CONTROLLER_TOKEN or CONTROLLER_TOKEN_FILE (the data center's local-deploy/.env)")
    return token


def run_loop(core: Wavebreaker, stop: threading.Event) -> None:
    interval = 1.0 / core.cfg.hz
    while not stop.is_set():
        started = time.monotonic()
        try:
            if not core.step():
                log.warning("plant observation failed: %s", core.observer.last_error)
        except Exception:  # noqa: BLE001 - the loop must never die
            log.exception("tick failed")
        stop.wait(max(0.0, interval - (time.monotonic() - started)))


def main() -> None:
    logging.basicConfig(level=os.getenv("SAFETY_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060").rstrip("/")
    ctoken = controller_token()
    agent_token = os.getenv("AGENT_TOKEN", "").strip()
    if not agent_token:
        agent_token = ctoken
        log.warning("AGENT_TOKEN not set: the agent uses the controller token and could bypass the layer")
    supervisor_token = os.getenv("SUPERVISOR_TOKEN", "").strip() or None
    killswitch_token = os.getenv("KILLSWITCH_TOKEN", "").strip() or None
    audit_path = os.getenv("SAFETY_AUDIT_LOG", f"logs/audit-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")

    core = Wavebreaker(PlantClient(url, ctoken, cfg.request_timeout_s), cfg, AuditLog(audit_path, beliefs=cfg.belief_log))
    stop = threading.Event()
    threading.Thread(target=run_loop, args=(core, stop), daemon=True, name="wavebreaker-tick").start()

    host, port = os.getenv("WAVEBREAKER_HOST", "127.0.0.1"), int(os.getenv("WAVEBREAKER_PORT", "8080"))
    log.info("Wavebreaker: agent -> http://%s:%d -> %s", host, port, url)
    log.info("dashboard http://%s:%d/safety | audit %s | agent view %s | human %s | killswitch %s", host, port,
             audit_path, cfg.agent_view, "on" if supervisor_token else "off", "on" if killswitch_token else "off")
    create_app(core, agent_token, supervisor_token, killswitch_token).run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
