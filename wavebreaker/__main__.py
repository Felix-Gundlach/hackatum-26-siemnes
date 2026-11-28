"""python -m wavebreaker   (wavebreaker.md §10)

Environment:
  CONTROLLER_URL              controller to protect (default http://127.0.0.1:6000)
  CONTROLLER_TOKEN            controller token, or
  CONTROLLER_TOKEN_FILE       path to the data center's local-deploy/.env
  WB_SOURCES_FILE             JSON token -> source table (see sources.example.json), or the
  AGENT_TOKEN / OPERATOR_TOKEN / KILLSWITCH_TOKEN   shortcut for one source of each kind
  WB_HOST / WB_PORT           listen address (default 127.0.0.1:8080)
  WB_STATE_DIR                persisted claims, state.json, audit logs (default ./state)
  WB_CONFIG                   JSON overrides of wavebreaker/config.py DEFAULT_CONFIG
  WB_PUBLIC_DASHBOARD=1       serve /wb/state without a token (demo only)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

from .audit import AuditLog
from .config import load_config
from .controller_client import ControllerClient
from .core import Wavebreaker
from .ingress import SourceTable, create_app
from .model.views import load_view_modules
from .types import KIND_PRIORITY, Source

log = logging.getLogger("wavebreaker")


def controller_token() -> str:
    token = os.getenv("CONTROLLER_TOKEN", "").strip()
    path = os.getenv("CONTROLLER_TOKEN_FILE", "").strip()
    if not token and path:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.startswith("CONTROLLER_AUTH_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not token:
        raise SystemExit("Set CONTROLLER_TOKEN or CONTROLLER_TOKEN_FILE (the data center's local-deploy/.env)")
    return token


def load_sources(ctrl_token: str) -> SourceTable:
    entries: list[tuple[str, Source]] = []
    path = os.getenv("WB_SOURCES_FILE", "").strip()
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for s in data.get("sources", []):
            kind = s["kind"]
            if kind not in KIND_PRIORITY or kind in ("nokill", "restore"):
                raise SystemExit(f"source {s.get('name')}: kind must be agent, operator or killswitch")
            token = os.getenv(s["token_env"], "").strip()
            if not token:
                raise SystemExit(f"source {s['name']}: environment variable {s['token_env']} is not set")
            entries.append((token, Source(s["name"], kind)))
    else:
        for env, name, kind in (("AGENT_TOKEN", "agent", "agent"), ("OPERATOR_TOKEN", "operator", "operator"),
                                ("KILLSWITCH_TOKEN", "killswitch", "killswitch")):
            token = os.getenv(env, "").strip()
            if token:
                entries.append((token, Source(name, kind)))
    if not entries:
        raise SystemExit("No sources configured: set WB_SOURCES_FILE or AGENT_TOKEN (and optionally "
                         "OPERATOR_TOKEN, KILLSWITCH_TOKEN). The agent must not use the controller token.")
    try:
        return SourceTable(entries, controller_token=ctrl_token)
    except ValueError as exc:
        raise SystemExit(str(exc))


def main() -> None:
    logging.basicConfig(level=os.getenv("WB_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6000").rstrip("/")
    token = controller_token()
    sources = load_sources(token)
    state_dir = os.getenv("WB_STATE_DIR", "state")
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    audit = AuditLog(str(Path(state_dir) / f"decisions-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"))
    load_view_modules()

    client = ControllerClient(url, token, timeout=float(cfg["request_timeout_s"]),
                              write_timeout=float(cfg["write_timeout_s"]))
    wb = Wavebreaker(client, cfg, audit=audit, state_dir=state_dir)
    for attempt in range(60):
        if wb.model.load_capabilities(force=True) is not None:
            break
        log.warning("controller %s not reachable yet (%s); retrying", url, wb.model.last_error)
        time.sleep(1.0)
    wb.start()

    host, port = os.getenv("WB_HOST", "127.0.0.1"), int(os.getenv("WB_PORT", "8080"))
    public = os.getenv("WB_PUBLIC_DASHBOARD", "0") == "1"
    log.info("Wavebreaker: users -> http://%s:%d -> %s  (profile %s, sources %s)", host, port, url,
             wb.model.profile, sources.names())
    log.info("dashboard http://%s:%d/wb   audit %s", host, port, audit.path)
    app = create_app(wb, sources, public_dashboard=public)
    try:
        app.run(host=host, port=port, threaded=True)
    finally:
        wb.stop()


if __name__ == "__main__":
    sys.exit(main())
