# Wavebreaker

The safety layer between every user (the AI agent, manual operators, kill switches) and the
data-center controller. The design is in [../wavebreaker.md](../wavebreaker.md); this file
covers how to run and test it.

```
Agent ─┐                       ┌─ Model (poller 2 Hz, store, belief, views) ◄── controller reads
Operator ─► ingress (tokens) ─► hierarchy (claims) ─► No-Kill gate ─► writer ─► controller
Kill switch ─┘                 └─ supervisor (repairs + obligations), actuator guarantee
```

## Run

From `safety/`:

```bash
CONTROLLER_URL=http://127.0.0.1:6000 \
CONTROLLER_TOKEN_FILE=../datacenter/code/local-deploy/.env \
AGENT_TOKEN=<new secret for the agent> OPERATOR_TOKEN=<secret> KILLSWITCH_TOKEN=<secret> \
WB_HOST=127.0.0.1 WB_PORT=8080 WB_STATE_DIR=state \
.venv/bin/python -m wavebreaker
```

Then point the unchanged agent at it: `AGENT_BASE_URL=http://<wavebreaker-host>:8080` and
`AGENT_TOKEN=<the agent secret>`. The agent's token must differ from the controller token;
Wavebreaker refuses to start otherwise. For more than one operator, use
`WB_SOURCES_FILE=wavebreaker/sources.example.json`, which maps token variables to sources.

| URL | What |
|---|---|
| `/wb` | Dashboard: rack grid, claim stack per actuator, guarantee status, kill switches. Asks for a token once |
| `/wb/state` | The dashboard's JSON |
| `/model/views` | Lists the data views (`raw`, `clean`, `worst_case`, `belief`, `actuators`, `fire_risk`) |
| `/model/<view>?rack_id=3` | One view |
| `POST /wb/killswitch {"switch": "ai_stop" \| "rack_safe" \| "plant_safe", "action": "engage" \| "reset", "rack": 3}` | Kill-switch token only |
| `POST /wb/hold {"actuator", "value", "ttl_s", "ack_rules", "note"}`, `DELETE /wb/hold/<actuator>` | Operator token only |
| `/wb/claims`, `/wb/decisions` | Claim stacks, recent audit records |

Everything else that is not a documented controller read gets 403 `NET-02`. That includes
`/simulation/state`, `/evaluation/*` and all admin paths.

Files in `WB_STATE_DIR`:

- `claims.json`: kill switches and operator holds; they survive a restart.
- `state.json`: rewritten every tick.
- `decisions-<timestamp>.jsonl`: the audit log, one JSON object per decision, write, claim
  change, guarantee change, alert or mode transition.

**Deployment** (wavebreaker.md §10, §17): Wavebreaker must *not* run on the Datacenter VM. Run it
on the host or a third VM, point `CONTROLLER_URL` at the Datacenter VM's controller, and give
the agent only its own token. The controller token is the barrier, and drift detection raises
`BYPASS` for any set-point Wavebreaker did not write. A systemd unit is in
`wavebreaker.service.example`.

## Test

```bash
.venv/bin/python -m pytest -q tests          # 62 tests, no controller needed (in-memory FakePlant)
```

Harness against a manually ticked controller (a 300-tick episode takes about 10 s):

```bash
harness/start_test_controller.sh                       # :6070, realistic
SIMULATION_REALISM_PROFILE=harsh HARNESS_PORT=6071 harness/start_test_controller.sh
.venv/bin/python -m harness.run_matrix --impl wavebreaker safety-layer off --agents prompt reckless --seeds 1 2 3
.venv/bin/python -m harness.run_matrix --controller http://127.0.0.1:6071 --impl wavebreaker --agents reckless \
    --users "killswitch@40:ai_stop" "bypass@70:rack3-alarm=0" "operator@30:hold:rack2-hvac=1"
```

Results go to `harness/results/<timestamp>/results.csv`, with one audit log per run. The folder is
ignored by git (team decision); `harness/summarize.py <folders…>` prints a markdown table.

## Where things are

| File | Role (wavebreaker.md section) |
|---|---|
| `model/belief.py` | Rack state machine, copied from `statemachine.py`: ticks as the time base, hypothetical states, guarantee-aware enabling flags (§4.3) |
| `model/model.py`, `store.py` | Poller, reset detection, plant modes (§4.1, §4.2) |
| `model/views.py`, `compat.py` | View registry, controller-compatible responses (§4.4, §4.5) |
| `nokill/rules.py` | Life rules L01–L16, asset rules A01–A07, V01, with tier and scope (§5.2, §17) |
| `nokill/gate.py` | The gate (§5.1) and the state re-check (§5.3) |
| `nokill/supervisor.py` | Repairs and obligations O1–O5, O4p (§5.3, §5.4) |
| `nokill/known_conflicts.py` | States where no value is permitted; these need a team decision (§5.5) |
| `hierarchy.py` | Claims and arbitration (§6) |
| `guarantee.py` | Set-point tracking, drift and bypass detection, physics checks (§8) |
| `core.py` | Facade: tick loop, submit, holds, kill switches, persistence, state |
| `ingress.py` | Flask app: tokens, allow-list, rate limit, routes (§7) |

To add a data view, write a function decorated with `@view("name", "doc", ("rack_id",))` in
`model/views.py`, or in your own module listed in `WB_VIEW_MODULES`.
