"""Entry point: ``python -m wavebreaker``.

    CONTROLLER_URL=http://127.0.0.1:6060 \\
    CONTROLLER_TOKEN_FILE=../../datacenter/code/local-deploy/.env \\
    AGENT_TOKEN=... SUPERVISOR_TOKEN=... KILLSWITCH_TOKEN=... \\
    python -m wavebreaker

Actors (who may send what, with which priority) come from ``WAVEBREAKER_ACTORS`` (a YAML file),
else ``actors.yaml`` in the working directory, else from the three token variables above.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from .actors import ActorConfigError, actors_from_env, load_actors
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
    actors_path = os.getenv("WAVEBREAKER_ACTORS", "").strip() or ("actors.yaml" if Path("actors.yaml").exists() else "")
    try:
        actors = load_actors(actors_path, controller_token=ctoken) if actors_path else actors_from_env(controller_token=ctoken)
    except (ActorConfigError, OSError) as exc:
        raise SystemExit(f"actor configuration: {exc}") from exc
    for warning in actors.warnings:
        log.warning(warning)
    audit_path = os.getenv("SAFETY_AUDIT_LOG", f"logs/audit-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")

    core = Wavebreaker(PlantClient(url, ctoken, cfg.request_timeout_s), cfg, AuditLog(audit_path, beliefs=cfg.belief_log))
    stop = threading.Event()
    threading.Thread(target=run_loop, args=(core, stop), daemon=True, name="wavebreaker-tick").start()

    host, port = os.getenv("WAVEBREAKER_HOST", "127.0.0.1"), int(os.getenv("WAVEBREAKER_PORT", "8080"))
    log.info("Wavebreaker: agent -> http://%s:%d -> %s", host, port, url)
    log.info("dashboard http://%s:%d/safety | audit %s | agent view %s", host, port, audit_path, cfg.agent_view)
    log.info("actors (%s): %s", actors_path or "environment", actors.summary())
    create_app(core, actors).run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
