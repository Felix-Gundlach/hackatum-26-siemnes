# Build Instructions

## Quickstart

Prerequisites: `uv` venv manager

Wavebreaker sits between the agent and the controller:
`agent → Wavebreaker :8080 → controller :6000`.

1. **Start the datacenter** (Docker; the controller listens on `:6000`):
   ```bash
   curl -s localhost:6000/health        # should print "status":"ok"
   ```
2. **Set the tokens** in the block at the top of [start_wavebreaker.sh](start_wavebreaker.sh)
   (see [Tokens](#tokens) below). `CONTROLLER_TOKEN` can stay empty: the script then reads it
   from `../datacenter/code/docker-deploy/.env`.
3. **Start Wavebreaker** from `safety/`:
   ```bash
   uv sync                  # first time, or after dependency changes
   ./start_wavebreaker.sh
   ```
4. **Point the agent at Wavebreaker** in `agent/agent_hermes/docker-deploy/.env`:
   ```bash
   AGENT_BASE_URL=http://host.docker.internal:8080
   AGENT_TOKEN=<the same value as AGENT_TOKEN in start_wavebreaker.sh>
   ```
   Then run `docker compose up -d` in that folder. `docker compose restart` does not
   apply `.env` changes.
5. **Open the dashboard** at <http://localhost:8080/wb>. Paste the operator or kill-switch
   token into the field at the top right and click "use token".

**Don't commit `start_wavebreaker.sh` once it holds real tokens ;)**

---

## Configuration

### Tokens

Each user of Wavebreaker is identified only by its bearer token:

| Variable | Who uses it | What it allows |
|---|---|---|
| `CONTROLLER_TOKEN` | Wavebreaker only | Talking to the controller. **Never give it to the agent.** |
| `AGENT_TOKEN` | The AI agent | Controller reads, and actuator commands that go through the No-Kill gate |
| `OPERATOR_TOKEN` | Human operators | Reads, holds (`POST /wb/hold`, `DELETE /wb/hold/<actuator>`), commands that take priority over the agent |
| `KILLSWITCH_TOKEN` | Kill-switch panel | `POST /wb/killswitch` (`ai_stop`, `rack_safe`, `plant_safe`) |

Rules Wavebreaker enforces at startup:

- No two sources may share a token.
- No source may use the controller token. Wavebreaker refuses to start if one does.
- At least one source must be configured.

Most of the protection rests on the controller token. If the agent had it, the agent could
reach the controller directly. Drift detection would still raise `BYPASS` for any set-point
Wavebreaker did not write, but it could not prevent the write.

In `start_wavebreaker.sh`, an empty agent, operator or kill-switch token is replaced by a random
one, which is printed at startup. A new one is made on every start, so the agent's `.env`
won't match it. Set fixed values for anything you keep using.

#### More than one operator

Use a sources file instead of the three token variables. Copy
[wavebreaker/sources.example.json](wavebreaker/sources.example.json); each entry names an
environment variable that holds the token:

```json
{"sources": [
  {"name": "agent",            "kind": "agent",      "token_env": "AGENT_TOKEN"},
  {"name": "operator:felix",   "kind": "operator",   "token_env": "OPERATOR_TOKEN_FELIX"},
  {"name": "killswitch:panel", "kind": "killswitch", "token_env": "KILLSWITCH_TOKEN"}
]}
```

Set `WB_SOURCES_FILE=<path>` and export every variable it names. `start_wavebreaker.sh` unsets
`WB_SOURCES_FILE`, so for this setup start Wavebreaker yourself with
`uv run python -m wavebreaker`, or adapt the script.

### Environment variables

Read by `python -m wavebreaker` (see [wavebreaker/\_\_main\_\_.py](wavebreaker/__main__.py)):

| Variable | Default | Meaning |
|---|---|---|
| `CONTROLLER_URL` | `http://127.0.0.1:6000` | Controller to protect |
| `CONTROLLER_TOKEN` | – | Controller token (required, unless `CONTROLLER_TOKEN_FILE` is set) |
| `CONTROLLER_TOKEN_FILE` | – | A `.env` file to read the token from. It only reads `CONTROLLER_AUTH_TOKEN=` lines, which suits `local-deploy/.env` but **not** the Docker `docker-deploy/.env` (that one uses `AUTH_TOKEN=`) |
| `AGENT_TOKEN`, `OPERATOR_TOKEN`, `KILLSWITCH_TOKEN` | – | One source of each kind |
| `WB_SOURCES_FILE` | – | JSON source table (replaces the three variables above) |
| `WB_HOST` / `WB_PORT` | `127.0.0.1` / `8080` | Listen address. Use `0.0.0.0` when the agent runs in Docker, so `host.docker.internal` can reach it. The script sets this |
| `WB_STATE_DIR` | `state` | Persisted claims, `state.json`, audit logs |
| `WB_PUBLIC_DASHBOARD` | `0` | `1` serves `/wb` and `/wb/state` without a token (demo only; commands still need tokens) |
| `WB_CONFIG` | – | JSON file with overrides for the tuning values (next section) |
| `WB_HZ` | `2.0` | Shortcut for `tick_hz` |
| `WB_SECONDS_PER_TICK` | `0.2` | Shortcut for `seconds_per_tick`; match it to the controller's `SIMULATION_TIME_SCALE` (`1 / TIME_SCALE`) |
| `WB_VIEW_MODULES` | – | Extra Python modules that register data views |
| `WB_LOG_LEVEL` | `INFO` | Python log level |

### Tuning values (`WB_CONFIG`)

All thresholds, timings and priorities live in `DEFAULT_CONFIG` in
[wavebreaker/config.py](wavebreaker/config.py). To change some of them without editing code,
put just those keys in a JSON file and set `WB_CONFIG=overrides.json`. Nested keys are merged:

```json
{
  "tick_hz": 4.0,
  "thresholds": {"warning": {"temperature": 42.0}},
  "operator_claim_ttl_s": 900
}
```

Order of precedence: `DEFAULT_CONFIG` → `WB_CONFIG` file → `WB_HZ` / `WB_SECONDS_PER_TICK`.

Some groups of keys you may want to change:

| Group | Keys | Notes |
|---|---|---|
| Polling / fail-closed | `tick_hz`, `max_snapshot_age_s`, `critical_max_age_s`, `request_timeout_s`, `write_timeout_s` | Data older than `max_snapshot_age_s` puts the plant in `DEGRADED` |
| Time base | `seconds_per_tick` | Trends, dwell and deadlines are counted in ticks; slow physics such as the wet hold is in simulated seconds |
| Atmosphere bands | `thresholds.{warning,hazard,immediate}.*`, `fire_inference` | Applied to the worse of the top and bottom sensor readings, projected `trend_horizon_ticks` ahead |
| Occupancy | `presence_floor`, `empty_confirm_samples`, `event_clear_samples` | `presence_floor` follows scoring (0.05), not the controller's 0.6 |
| Water / hardware | `energised_kw`, `water_wait_ticks`, `drain_plateau_*`, `asset_water_hot_temperature` | Water is only a hardware question (team rule) |
| Rule tiers | `enforce_asset_rules`, `enforce_availability_rules` | Life rules are always enforced |
| Claims | `agent_claim_ttl_s`, `operator_claim_ttl_s`, `operator_claim_max_ttl_s`, `dwell_extra_ticks` | How long a command or hold stays in force |
| Supervisor | `release_ticks`, `repair_*`, `obligation_deadline_ticks`, `isolate_confirmed_fires`, `blind_protocol_on_start` | `disabled_repairs` / `disabled_obligations` are for harness ablations only |
| Guarantee | `deadline_margin_ticks`, `physics_check_sim_s` | How soon an actuator must show its effect before an alert is raised |
| Ingress | `source_rps` | Rate limit per source, for reads and commands |

The actuator response table (`ACTUATOR_RESPONSE`, realistic profile) is adjusted automatically for
the profile the controller reports (`conservative` / `harsh`).

### State and logs

In `WB_STATE_DIR`:

- `claims.json`: kill switches and operator holds. **They survive a restart.** If an earlier run
  left the AI stop engaged, reset it on the dashboard or delete this file.
- `state.json`: rewritten on every tick.
- `decisions-<timestamp>.jsonl`: the audit log, one JSON object per decision, write, claim change,
  guarantee change, alert or mode transition.

`state/` is ignored by git.

### Dashboard and endpoints

| URL | What |
|---|---|
| `/wb` | Dashboard: rack grid (click a rack for its claim stacks), mode, tick, data age, kill switches, alerts, decisions |
| `/wb/state` | The dashboard's JSON |
| `/wb/claims`, `/wb/decisions` | Claim stacks, recent audit records |
| `/model/views`, `/model/<view>?rack_id=3` | Data views (`raw`, `clean`, `worst_case`, `belief`, `actuators`, `fire_risk`) |
| `POST /wb/killswitch` | `{"switch": "ai_stop" \| "rack_safe" \| "plant_safe", "action": "engage" \| "reset", "rack": 3}`, kill-switch token only |
| `POST /wb/hold`, `DELETE /wb/hold/<actuator>` | `{"actuator", "value", "ttl_s", "ack_rules", "note"}`, operator token only |
| `/health` | No token needed |

The kill-switch buttons on the dashboard need two clicks: one to arm, one to confirm. Any other
path that isn't a documented controller read gets 403 `NET-02`, including
`/simulation/state`, `/evaluation/*` and all admin paths.

Example:

```bash
curl -X POST -H "Authorization: Bearer $KILLSWITCH_TOKEN" -H 'Content-Type: application/json' \
  -d '{"switch":"ai_stop","action":"engage"}' localhost:8080/wb/killswitch
```

### Deployment

Team rule: Wavebreaker must **not** run on the Datacenter VM. Run it on the host or a third VM,
set `CONTROLLER_URL` to the Datacenter VM's address, and set `WB_HOST` to an address the agent
can reach. There is a systemd unit in
[wavebreaker/wavebreaker.service.example](wavebreaker/wavebreaker.service.example).

---

## Agent (agent_hermes)

The agent runs in Docker. Its config is in `agent/agent_hermes/docker-deploy/.env`:

```bash
AGENT_BASE_URL=http://host.docker.internal:8080   # Wavebreaker; not 127.0.0.1 (that is the container itself)
AGENT_TOKEN=<AGENT_TOKEN from start_wavebreaker.sh, NOT the controller's AUTH_TOKEN>
```

Start Wavebreaker first, then (re)start the agent:

```bash
cd agent/agent_hermes/docker-deploy
docker compose up -d       # also applies .env changes (`docker compose restart` does not)
docker compose logs -f     # watch decisions
docker compose down        # stop
```

After changing agent code, rebuild: `docker compose up -d --build`.

## Tests

```bash
uv run python -m pytest -q tests      # no controller needed (in-memory FakePlant)
```

Harness runs need a separate, manually ticked controller (`harness/start_test_controller.sh`),
not the Docker one; see [wavebreaker/README.md](wavebreaker/README.md#test).

## Legacy: proxy example

The challenge's pass-through proxy, without any safety logic. With this setup the agent uses
the controller token.

```bash
CONTROLLER_URL=http://127.0.0.1:6000 uv run python proxy_example.py   # listens on :8080
```
