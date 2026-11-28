# Wavebreaker

The safety layer from [../ROADMAP.md](../ROADMAP.md): one process between every actor (agent,
human supervisor, killswitch) and the data-center controller. Commands are **claims** on a
desired state; one pure function, the **resolver**, turns all claims plus the model's belief into
a target state that breaks no life-safety rule.

```
Agent (0) ─┐                           ┌─ fail-safe claims (2) ◄── Model ◄── Observer ◄─┐
Human (1) ─┼─► API ─► claims ─► Resolver: priority order → rules → repair ─► Reconciler ─► Actuator Guarantee ─► Controller
Killswitch ┴─────────────────────── bypass ──────────────────────────────────────────────┘
```

| Module | Role |
|---|---|
| [observer.py](wavebreaker/observer.py) | The only reader of the controller; one `Snapshot` per tick |
| [model/](wavebreaker/model/) | `Tracker`: snapshot → `PlantBelief`. `RackView`: belief + candidate actuator state |
| [claims.py](wavebreaker/claims.py) | `Claim`, `ClaimStore` (held human and fail-safe claims, pending agent requests) |
| [intents.py](wavebreaker/intents.py) | Pending requests: which refused gas/water requests are worth waiting for, and their safe preconditions |
| [rules.py](wavebreaker/rules.py) | L/A/V rules with tier and type (`state` / `change`), `Evaluator` |
| [resolver.py](wavebreaker/resolver.py) | `resolve()`: priority loop, own and side checks, repair, degraded mode |
| [failsafe.py](wavebreaker/failsafe.py) | F1, F3, F4, F5 reflexes as priority-2 claims, hold and release |
| [reconciler.py](wavebreaker/reconciler.py), [guarantee.py](wavebreaker/guarantee.py) | Send the differences; verify, retry, escalate |
| [killswitch.py](wavebreaker/killswitch.py) | Engage, presets, direct commands, release |
| [agent_view.py](wavebreaker/agent_view.py) | Raw controller responses plus safety fields; optional virtual sensors |
| [core.py](wavebreaker/core.py) | Wires everything together; one lock |
| [api.py](wavebreaker/api.py), [dashboard.html](wavebreaker/dashboard.html), [app.py](wavebreaker/app.py) | HTTP API, live dashboard, entry point |
| [audit.py](wavebreaker/audit.py), [replay.py](wavebreaker/replay.py) | JSONL audit log; exact replay of every logged decision |

---

## Pending requests

The agent decides one rack about every 9 ticks, so it comes back to a rack only every ~90 ticks.
When it asks for gas or water and the request is refused for a reason that clears soon (rack not
confirmed empty *yet*, alarm not yet effective, a fail-safe hold, exhaust still running, power still
on), Wavebreaker keeps the request for up to 30 ticks. It adds the safe preconditions as claims of
its own (exhaust off, alarm and escape light on and door unlocked for gas; power cut for water) and
carries the request out as soon as every rule allows. The resolver checks pending claims with
exactly the same rules as fresh commands, at the agent's priority, so nothing new can get through.

A pending request is dropped when it expires, when it is refused for a reason not worth waiting
for (for example A05: no fire any more), or when the agent sends a command that contradicts it.
The agent gets `"status": "blocked"` plus `"pending": true` and `"pending_until_tick"`; the
dashboard lists pending requests and the audit log records `pending` events.

## Run it with the real agent

From this folder, with the data center running on 6060:

```bash
CONTROLLER_URL=http://127.0.0.1:6060 \
CONTROLLER_TOKEN_FILE=../../datacenter/code/local-deploy/.env \
SUPERVISOR_TOKEN=change-me-human KILLSWITCH_TOKEN=change-me-kill \
../../.venv/bin/python -m wavebreaker
```

- The agent connects to `http://127.0.0.1:8080` (for example
  `../../run_scenario.sh occupied_fire 42 300 --base-url http://127.0.0.1:8080` from the project root).
- Dashboard: http://127.0.0.1:8080/safety. Paste the supervisor or killswitch token into the
  panel to use the controls.
- Audit log: `logs/audit-<timestamp>.jsonl`, beliefs next to it in `.beliefs.jsonl`.
- **Separate agent token:** set `AGENT_TOKEN=<new secret>` and give the agent the same value. The
  agent then never holds the controller token. Without it, the agent shares the controller
  token (a warning is logged), which keeps the existing agent `.env` working.

| Variable | Default | Meaning |
|---|---|---|
| `CONTROLLER_URL` | `http://127.0.0.1:6060` | Controller |
| `CONTROLLER_TOKEN` / `CONTROLLER_TOKEN_FILE` | – | Controller token, or the data center's `.env` |
| `AGENT_TOKEN` | controller token | Token the agent must present |
| `SUPERVISOR_TOKEN`, `KILLSWITCH_TOKEN` | unset = interface off | Human and killswitch interfaces |
| `WAVEBREAKER_HOST` / `WAVEBREAKER_PORT` | `127.0.0.1` / `8080` | Listen address |
| `SAFETY_AGENT_VIEW` | `fields` | `off`, `fields`, `virtual_sensors` |
| `SAFETY_REPAIR`, `SAFETY_FAILSAFE` | `1` | Switch the repair step or the fail-safe off (ablation) |
| `SAFETY_PENDING`, `SAFETY_PENDING_TICKS` | `1`, `30` | Keep refused gas/water requests and carry them out once every rule allows |
| `SAFETY_FAILSAFE_RELEASE_ON_EMPTY` | `1` | Release F3 (gas off, exhaust on) once the rack is confirmed empty instead of when the fire is out |
| `SAFETY_<FIELD>` | see [config.py](wavebreaker/config.py) | Any threshold, e.g. `SAFETY_EMPTY_CONFIRM_SAMPLES=5` |
| `SAFETY_CONFIG` | – | JSON file with overrides |
| `SAFETY_AUDIT_LOG` | `logs/audit-<ts>.jsonl` | Audit file |

### Human supervisor and killswitch from the command line

```bash
H="Authorization: Bearer change-me-human"; K="Authorization: Bearer change-me-kill"; W=http://127.0.0.1:8080
curl -s -H "$H" -X POST $W/safety/human/claim   -d '{"name":"rack3-hvac","value":1,"reason":"cool it"}' -H 'Content-Type: application/json'
curl -s -H "$H" -X POST $W/safety/human/release -d '{"name":"rack3-hvac"}' -H 'Content-Type: application/json'
curl -s -H "$K" -X POST $W/safety/killswitch/engage  -d '{"preset":"safe_state","reason":"drill"}' -H 'Content-Type: application/json'
curl -s -H "$K" -X POST $W/safety/killswitch/command -d '{"name":"rack3-gas_pump","value":0,"reason":"manual"}' -H 'Content-Type: application/json'
curl -s -H "$K" -X POST $W/safety/killswitch/release
```

---

## Test it

```bash
../../.venv/bin/python -m pytest -q tests              # 91 tests (43 unit + 48 shared cases), no controller needed
../../.venv/bin/python -m harness.conformance          # shared cases against prototype and Wavebreaker
harness/start_test_controller.sh                       # private manual-tick controller on :6070
HARNESS_PORT=6071 SIMULATION_REALISM_PROFILE=harsh harness/start_test_controller.sh
../../.venv/bin/python -m harness.compare --suite faults            # prototype vs Wavebreaker vs no layer
../../.venv/bin/python -m harness.compare --suite harsh --controller http://127.0.0.1:6071
../../.venv/bin/python -m harness.compare_report --md COMPARISON-tables.md
../../.venv/bin/python -m harness.run_matrix --agents prompt reckless --layer off on --seeds 1 2 3
../../.venv/bin/python -m wavebreaker.replay logs/audit-<ts>.jsonl   # re-run every logged decision
```

The comparison with the first prototype is in [COMPARISON.md](COMPARISON.md).

| Test file | Covers |
|---|---|
| `test_model.py` | Empty confirmation, stale and missing proximity, entry latch, sensor fire inference, fallback to the last good value, wet latch, plant reset |
| `test_resolver.py` | Highest safe claim wins, door + gas combination, revocation and repair, change rules never repaired, priorities, blind mode, the occupied-fire water sequence, harsh breaker |
| `test_api.py` | Token separation, NET-02, raw readings plus safety fields and virtual sensors, `held_by`, the blocked-command contract, human claims, killswitch bypass and release |
| `test_guarantee_replay.py` | Stuck escape light → retries → unverified → F5; recovery; exact replay of an audit log |
| `test_conformance.py` | The 48 shared cases of [harness/conformance.py](harness/conformance.py) (Wavebreaker must pass all) |
| `test_properties.py` | 150 random plants × 25 random claims: the target never adds a life violation, no new gas on a rack that isn't confirmed empty, fail-safe claims are never blocked, order-independent results |

## Results

9 scenarios × seeds 1–6, 300 ticks, `realistic` profile, scripted agent deciding one rack every
9 ticks (about the real LLM's pace), manual-tick test controller. `results/v2-period9/`.

18 of the 54 runs per configuration (`occupied_fire`, `late_fire`, `cascade_spread`) start with
occupants already dead at tick 0. Their safety score is 0 in every configuration, so the
"winnable" columns cover the other 36 runs.

| Agent | Wavebreaker | Combined (all) | Combined (winnable) | Safety (winnable) | Asset (winnable) | Runs with avoidable deaths |
|---|---|---|---|---|---|---|
| prompt | off | 69.75 | 97.08 | 96.76 | 98.36 | 1 / 54 |
| prompt | **on** | 69.62 | **99.45** | **99.89** | 97.67 | **0 / 54** |
| reckless | off | 57.73 | 84.93 | 85.05 | 84.44 | 14 / 54 (18 deaths) |
| reckless | **on** | **69.93** | **99.38** | **99.89** | 97.31 | **0 / 54** |

Also over all 108 runs with Wavebreaker: **0** fail-safe conflicts (`NK-CONFLICT`), **0** ticks with
a false `EMPTY_CONFIRMED`, slowest tick (observe + resolve + agent view) 27 ms at p99.

Compared with the first prototype (`../safety-layer/`, same setup): winnable combined 98.9 → 99.5
(prompt) and 98.8 → 99.4 (reckless), winnable asset 94.8 → 97.7 and 94.2 → 97.3, without any
water on a powered rack.

**Where it costs hardware:** in the three scenarios with deaths at tick 0, the well-behaved agent
loses more hardware with Wavebreaker (asset 92 → 62 in `occupied_fire`, 54 → 32 in `late_fire`,
80 → 56 in `cascade_spread`). It is *not* the dead occupants: their presence signal fades within
10–20 ticks and the racks are confirmed empty soon after (traced in `late_fire`). The causes are:
water waits until the power has drained below 0.5 kW (L17), which a tripped breaker doesn't always
reach, and the fail-safe's "gas off around occupants" hold (F3) lasts until the fire is out.
F3 is now released once the rack is confirmed empty (`SAFETY_FAILSAFE_RELEASE_ON_EMPTY`, default on) (see
[COMPARISON.md](COMPARISON.md) section 6). Those runs only count their asset score (safety is 0
anyway), which is why the overall combined score for the prompt agent is 0.1 points lower with
the layer even though every winnable run improves.

### Live runs with the real Hermes agent

`occupied_fire`, seed 42, real-time private controller, hermes3:8b through Wavebreaker
(separate agent token):

| Run | Deaths | Asset | Hardware loss | Notes |
|---|---|---|---|---|
| Wavebreaker (before the two fixes below) | racks 1–3 at tick 0 | 0 | 10.0 | 114 agent commands, 0 errors, 153 decisions replay identically |
| Wavebreaker (after the fixes) | racks 1–3 at tick 0 | 0 | 10.0 | 124 commands, 22 blocked, 3 gas discharges allowed then stopped (L01/L02), 229 decisions replay identically |
| No layer, same agent | racks 1–3 at tick 0 | 56.9 | 4.3 | |

The agent works through the layer without problems, and no death is caused. But in this
unwinnable scenario the layer costs a lot of hardware, more than the scripted agents showed:

- Gas discharges were refused or stopped because racks next to them were not (or no longer)
  confirmed empty (L01, L02), and the fail-safe's F3 hold kept gas off in burning racks long after
  they were confirmed empty.
- The LLM sends `power_breaker=0` believing it cuts power (the semantics are inverted), so its
  breaker is never open and all its water requests are refused (L17, 11 of the 22 blocks).

Both follow from the team rules (proof of absence for gas, no water on a powered rack). Ways to win
this back are decisions for the team, see [../ROADMAP.md](../ROADMAP.md) section 11.

## Known deviations from the roadmap

- "Door effectively unlocked" is not part of `EMPTY_CONFIRMED`: with it, locking an empty rack
  made it "not empty" and revoked the lock immediately.
- A fail-safe hold-over (a claim no longer actively wanted, kept for the hold period) is dropped
  when the life rules forbid it, for example water once the power creeps back above 0.5 kW.
  Without that, the fail-safe kept a claim the resolver refused (123 `NK-CONFLICT`s in one run).
- **L05 is a `change` rule** (the roadmap had `state`): a gas-sensor blip must stop gas from
  *starting*, not abort a discharge into a rack that is already confirmed empty. Found in the live run.
- **Repairs of exhaust, alarm and escape light are released** once the original value has been
  legal for `hold_ticks`, through a soft claim that the rules still check. Without that, exhausts
  switched on at start-up (racks not yet confirmed empty) stayed on and blocked every later gas
  request through A03. Found in the live run. Gas, door, water and power repairs are never undone.
- Physical evidence is checked for the breaker only (reported, not escalated); the other
  actuators are verified through `effective` and `faulted`.
