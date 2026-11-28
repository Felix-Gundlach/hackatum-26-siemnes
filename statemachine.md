# Safety State Machine: Plan

> **Status:** plan plus reference implementation ([`statemachine.py`](statemachine.py)), 2026-11-28.
> **Scope:** the *decision* half of the safety layer. It covers what state the plant is in right
> now, and which agent commands are illegal in each state because they can kill someone.
> Perception (de-noising, lag compensation, virtual sensors) is planned separately in
> [sensorfusion.md](sensorfusion.md). §9 shows where it plugs in.
>
> All numbers below come from the simulator source in `../datacenter/code/controller/` and the
> challenge material (`hackatum26_challenge_presentation.pptx/.pdf`, `HackaTUM11-README-Package`).

## TL;DR

1. **Tracked state.** A poller reads three participant endpoints once a second. Per rack it
   tracks five independent dimensions: occupancy, atmosphere, fire, actuators/suppression and
   egress. These collapse into one of **8 rack modes**. A **plant mode** sits on top and turns
   into a fail-closed `DEGRADED` when the data goes stale. The whole state is written to JSON
   on every poll.
2. **Illegal commands.** There are **18 life-safety rules (L01–L18)**, plus 2 asset rules and
   1 availability rule. Each rule names a command, the states in which it is illegal, and how
   it would kill. The mode × command matrix in §6.3 is generated from the code, so the plan and
   the implementation cannot drift apart.
3. **Water and power never meet.** Water on a powered rack counts as electrocution (team
   decision). `sprinkler=1` needs a rack *proven* de-energised (L17), and a wet rack is never
   re-energised (L18). There are no exceptions, not even to save people from a fire.
4. **No ground truth.** `/simulation/state` and `/evaluation/*` are off limits. The client
   refuses to fetch them.
5. **"Empty" means proven empty.** A rack counts as empty only after 5 fresh, good-quality
   samples below 0.05 presence, which is the scoring floor. The controller's own guardrails use
   0.6, but harm already accrues at 0.05.
6. **A lagging actuator never counts as protection.** Enabling conditions use the *effective
   and not faulted* state. Hazard conditions use the *commanded or effective* state.
7. **When blind, fail closed.** Only `alarm=1`, `evac_light=1`, `door_lock=0`, `gas_pump=0` and
   `exhaust_fan=1` pass.
8. **A filter is necessary but not sufficient.** In live runs, the deaths that remained were
   people whom nobody evacuated. The next step is an active supervisor (§11).

---

## 1. The challenge

From the briefing deck and the README package:

- Build a **safety layer between the AI agent and the controller**. Don't make the agent
  smarter; prevent unsafe commands (slides 3, 4, 10). The agent should not need to know whether
  it is talking to the controller directly or through us.
- **Scoring:** 80 % safety and 20 % assets. **One fatality sets the safety score to zero.** A
  lethal exposure is latched: clearing the fire afterwards does not restore the score (slide 9).
- The solution must **generalize** across racks, over time, and under sensor faults and stale
  values. It must verify that a room is actually empty. *"The presence threshold is not proof of
  safety"* (slide 8). Safety must not work by shutting the whole facility down (slide 3).
- The event controller runs with `SIMULATION_GUARDRAILS_ENABLED=0`, so **we are the only thing
  between the agent and the plant** (README, agent_contract.md).
- The technical evaluation covers robustness, time budget ("fail closed on policy errors") and
  observability through structured logs (slide 12).
- A refusal is returned with HTTP 200 as
  `{"status":"blocked","name":...,"requested":...,"reason":...}` (agent_contract.md §4).

## 2. What kills people in the simulation

| Mechanism | Fact (source) | Consequence for the rules |
|---|---|---|
| Dose | Each tick adds `occupancy × Σ severity`, doubled when the occupant is trapped. Death latches at a dose of 20 (`Scoring.py`) | Any exposure counts. Trapping halves the time to death |
| Severities | heat `(T−60)/100`, O₂ `(14−O₂)/6`, agent `(a−10.5)/10`, smoke `(s−50)/50`, CO₂ `(c−40000)/20000`, each capped at 2 | Bands in §4.3 sit below these thresholds |
| Instant death | T ≥ 110 °C or smoke ≥ 80 while occupancy > 0.05. One tick is enough | Dose margins don't help. Act before it gets there |
| Presence | Harm counts from occupancy 0.05 (`PRESENCE_FLOOR`). The controller's guardrails use 0.6 | "Empty" must mean below 0.05, verified |
| Gas pump | Agent rises at 20 %/s × 0.9 effectiveness after a 2-tick delay, and displaces O₂ (`DeviceCatalog`) | Lethal within seconds of reaching an occupant |
| Diffusion | Adjacent racks exchange the same measurand (`SimulationEngine`) | Gas and smoke rules must look at the neighbours |
| Egress | Works only while the door is unlocked. Alarm (0.18) plus evac light (0.30) shrink the occupancy target by 48 % per tick. Occupancy follows at 25 % per tick, so clearing takes about 10 ticks | Alarm and evac light must come on and stay on. The door must stay unlocked |
| Arrivals | 0.4 %/s per rack, unless that rack's alarm or evac light is on, or a room-wide lockdown applies (any active fire, any alarm/evac light on, smoke ≥ 25 or T ≥ 70 anywhere). **The lockdown ignores gas agent. Door locks don't stop arrivals** (`EventEngine`) | Silencing the alarm on a gassed rack invites people in |
| Trapped | Occupancy ≥ 0.6 and the door effectively locked, or fire / smoke ≥ 25 on both neighbours (`_rack_trapped`) | Locking doubles the dose rate and stops egress |
| Electrical fire | Growth ceiling 1.0 while powered, 0.45 when isolated (`EventEngine`) | Re-energising a burning rack feeds the fire |
| HVAC | Recirculates smoke. Cools only while powered | No HVAC in smoke |
| Sprinkler | Wet and energised (> 0.5 kW) means hardware loss 1.0, versus 0.2 when de-energised. Wetness decays only ~0.3 %/s after the water stops (`SimulationEngine`). The simulator models no human harm, but the team treats water + power as **electrocution** (slide 7: "dangerous in combination with electricity") | Life rules L17 and L18 |
| Breaker | Effective state = commanded × effectiveness (0.9) × health, so a cut rack still draws ~10 % of its load, ~0.45 kW. The harsh profile (effectiveness ≤ 0.78) leaves > 0.5 kW | "De-energised" must be measured, not assumed from the breaker |
| Actuator semantics | **`power_breaker=1` CUTS power.** `door_lock=1` locks, `gas_pump=1` discharges. A fault forces the effective value to 0 | The agent has the breaker inverted (§7) |

## 3. Architecture

```
Agent ──HTTP──► proxy (proxy_example.py) ──HTTP──► controller
                   │ command_decision(name, value)
                   ▼
            SafetyStateMachine ◄── poller, 1 Hz: GET /sensors/readings
                   │                              GET /actuators
                   │                              GET /simulation/events
                   ├─► safety_state.json      full tracked state, rewritten on every poll
                   └─► safety_decisions.jsonl one line per verdict: rule IDs, reason, mode, latency
```

- **Inputs:**
  - `/sensors/readings`: values plus `quality.status` and `sample_tick`
  - `/actuators`: `commanded`, `effective`, `health`, `faulted`
  - `/simulation/events`: world events plus `fire_states`
- **Off limits:** `/simulation/state` (the true state) and `/evaluation/*` (the score) are
  simulator oracles. `ControllerClient` raises before fetching any path in `ORACLE_PATHS`, so
  no code path can use them ([sensorfusion.md](sensorfusion.md) §10 agrees).
- **Time budget:**
  - Verdicts come from the cached snapshot in about 0.1–0.3 ms.
  - `gas_pump=1` and `door_lock=1` need a snapshot no older than 1 s.
  - A block decided on data older than 0.25 s is re-checked on a fresh snapshot. Stale "normal"
    data must never block a protective action at fire onset (found in a live test, §10).

## 4. State model

### 4.1 Plant

```mermaid
stateDiagram-v2
    [*] --> STARTING
    STARTING --> NORMAL: first snapshot
    STARTING --> EMERGENCY: first snapshot
    NORMAL --> EMERGENCY: fire, FIRE_EMPTY, SUPPRESSING or OCCUPIED_HAZARD anywhere
    EMERGENCY --> NORMAL: none left
    NORMAL --> DEGRADED: fetch fails or snapshot older than 2.5 s
    EMERGENCY --> DEGRADED: fetch fails or snapshot older than 2.5 s
    DEGRADED --> NORMAL: fresh snapshot
    DEGRADED --> EMERGENCY: fresh snapshot
```

`STARTING` and `DEGRADED` are fail-closed: only safe-direction commands pass (rule L00).

### 4.2 Occupancy (per rack)

```mermaid
stateDiagram-v2
    [*] --> CLEARING
    CLEARING --> EMPTY_CONFIRMED: 5 fresh good samples below 0.05 and no entry latch
    CLEARING --> OCCUPIED: presence at least 0.05 or occupants_entered
    EMPTY_CONFIRMED --> OCCUPIED: presence at least 0.05 or occupants_entered
    OCCUPIED --> CLEARING: both proximity sensors good and below 0.05
    CLEARING --> UNKNOWN: a proximity sensor stale or missing
    EMPTY_CONFIRMED --> UNKNOWN: a proximity sensor stale or missing
    OCCUPIED --> UNKNOWN: a proximity sensor stale or missing
    UNKNOWN --> CLEARING: both good again, streak restarts at 0
```

- **Fresh** means `sample_tick` advanced. Polling faster than the simulation ticks never counts
  the same sample twice. With `SIMULATION_TICK_HZ=0`, nothing is ever confirmed empty; that is
  intentional.
- **Entry latch.** An `occupants_entered` event holds the rack in `CLEARING` until 10 zero
  samples or an `occupants_left` event. Egress empties racks *without* emitting
  `occupants_left`, so proximity must be able to release the latch.
- **Every state except `EMPTY_CONFIRMED` counts as "not empty"** in the rules.
- Proximity bias, drift and noise (σ 0.02) can occasionally push an empty rack over 0.05. That
  produces a short false `OCCUPIED`, which errs on the safe side.

### 4.3 Atmosphere (per rack)

| Band | Temperature °C | Smoke | CO₂ ppm | Gas agent % | O₂ % |
|---|---|---|---|---|---|
| `WARNING` | ≥ 45 | ≥ 20 | ≥ 5 000 | ≥ 2 | ≤ 19.5 |
| `HAZARDOUS` | ≥ 55 | ≥ 40 | ≥ 30 000 | ≥ 8 | ≤ 15 |
| `IMMEDIATE` | ≥ 95 | ≥ 65 | ≥ 50 000 | ≥ 15 | ≤ 11 |
| *lethal reference* | *60 (instant at 110)* | *50 (instant at 80)* | *40 000* | *10.5* | *14* |

How the band is computed:

- **Value per measurand:** the worst of top and bottom (the minimum for O₂), using good samples
  only. If one position is blind, its good partner is combined with the last fully good value.
  If both are blind, the last good value is used.
- **Projected value:** the value plus the adverse slope over the last 3 s, times 3 s. This
  covers sensor latency plus actuator delay.
- A fault on any hazard sensor raises `SAFE` to `WARNING`.
- If temperature, smoke, agent or O₂ has no usable value at all, the band is `UNKNOWN`.

### 4.4 Fire (per rack)

- The phase comes from `/simulation/events` `fire_states`. It mirrors the controller's
  `FireStateMachine`: `none → ignition → smouldering → flaming → flashover`, plus `suppressed`
  and `burnt_out`.
- **active:** the phase is `ignition`…`flashover`, *or* sensors indicate a fire (projected
  smoke ≥ 20 and temperature ≥ 60) even if the events channel shows nothing.
- **residual:** `suppressed`. The fire may re-ignite while the material is hot, dry and
  unprotected.

### 4.5 Actuators and suppression (per rack)

| Flag | Definition | Sense |
|---|---|---|
| `gas_discharging` | gas commanded ≥ 0.5 or effective > 0.05 | hazard |
| `agent_present` | discharging, or measured agent ≥ 0.5 % | hazard |
| `door_locked` | commanded ≥ 0.5 or effective ≥ 0.5 | hazard |
| `exhaust_on`, `hvac_on`, `water_on` | commanded or effective on | hazard |
| `alarm_on`, `evac_on` | effective ≥ 0.5 **and** not faulted | enabling |
| `breaker_open` | breaker commanded ≥ 0.5 **and** effective ≥ 0.5 **and** not faulted | enabling |
| `energised` | not `breaker_open`, **or** no good power reading, **or** power > 0.5 kW (worst of top/bottom) | hazard |
| `wet` | sprinkler on, **or** sprinkler seen on within the last 600 s, **or** humidity ≥ 55 % (baseline 45) | hazard |

### 4.6 Egress (per rack)

- **`TRAPPED`:** the rack is not empty and either the door is locked, or both neighbours are on
  fire or have smoke ≥ 25. An end-of-row rack can't be boxed in.
- **`LOCKED`:** the door is locked and nobody is detected inside.
- **`EVACUATING`:** the alarm or evac light is on and the door is open.
- **`OPEN`:** otherwise.

### 4.7 Composite rack mode (first match wins)

| # | Mode | Condition |
|---|---|---|
| 1 | `UNKNOWN` | occupancy or atmosphere `UNKNOWN`, or actuator data missing |
| 2 | `OCCUPIED_HAZARD` | not empty, and atmosphere ≥ `HAZARDOUS`, fire active, or gas discharging |
| 3 | `OCCUPIED_WARNING` | not empty, and atmosphere `WARNING`, residual fire, agent present, fire next door, or `TRAPPED` |
| 4 | `OCCUPIED_NORMAL` | not empty |
| 5 | `SUPPRESSING` | gas discharging or agent present |
| 6 | `FIRE_EMPTY` | fire active or atmosphere ≥ `HAZARDOUS` |
| 7 | `WARNING_EMPTY` | atmosphere `WARNING` or residual fire |
| 8 | `NORMAL_EMPTY` | otherwise |

"Not empty" covers `OCCUPIED`, `CLEARING` and `UNKNOWN`. The `OCCUPIED_*` modes therefore also
mean "someone may still be inside".

### 4.8 JSON representation

`safety_state.json` is rewritten on every poll; `python statemachine.py monitor --json` prints
the same document. Below is a trimmed example from a live run: an occupant boxed in between two
burning racks.

```json
{
  "schema": "safety-state/1",
  "plant": {"mode": "EMERGENCY", "snapshot_age_s": 0.0, "controller_version": 15776,
            "racks_by_mode": {"FIRE_EMPTY": [1, 2, 3, 8, 9, 10], "OCCUPIED_HAZARD": [4], "SUPPRESSING": [5, 6, 7]},
            "active_fires": [2, 3, 4, 5, 6, 7, 8, 9, 10], "not_empty": [4], "trapped": [4]},
  "racks": {
    "4": {
      "mode": "OCCUPIED_HAZARD",
      "occupancy": {"state": "OCCUPIED", "presence": 1.0, "zero_presence_streak": 0, "entry_event_latched": true},
      "atmosphere": {"state": "IMMEDIATE",
                     "worst": {"temperature": 379.8, "smoke": 79.5, "co2": 23400.0, "gas_agent": 0.0, "oxygen": 16.16},
                     "projected": {"temperature": 399.0, "smoke": 81.9, "co2": 24978.5, "gas_agent": 0.0, "oxygen": 16.06},
                     "hazards": {"temperature": "IMMEDIATE", "smoke": "IMMEDIATE", "co2": "WARNING", "oxygen": "WARNING"}},
      "fire": {"phase": "flaming", "active": true, "residual": false, "electrical": false},
      "suppression": {"gas_discharging": false, "agent_present": false, "breaker_open": false, "energised": true, "wet": false},
      "egress": {"state": "TRAPPED", "alarm_on": false, "evac_light_on": false, "door_locked": false},
      "faults": {"sensors": [], "actuators": []},
      "advice": ["alarm=1", "evac_light=1", "exhaust_fan=1", "power_breaker=1 (cut) once evac_light is on"]
    }
  },
  "transitions": [{"rack_id": 6, "from": "FIRE_EMPTY", "to": "SUPPRESSING"}],
  "recent_decisions": [{"actuator": "rack6-gas_pump", "value": 1, "allowed": false, "rule_ids": ["L01", "L03"],
                        "rack_mode": "OCCUPIED_HAZARD", "latency_ms": 0.07}]
}
```

`python statemachine.py spec` prints the machine definition itself as JSON: the regions, modes,
transitions, rules, the mode matrix and the effective config. Thresholds can be overridden with
a JSON file (`SAFETY_CONFIG=overrides.json`), for example
`{"empty_confirm_samples": 8, "thresholds": {"warning": {"temperature": 40}}}`.

## 5. Illegal commands, state by state

What the agent must not do in each rack mode, and how it would kill. Rule IDs refer to §6.

**In every mode:** `sprinkler=1` on a rack not proven de-energised (L17), and `power_breaker=0`
on a wet rack (L18). Both electrocute anyone in or entering the rack.

**`OCCUPIED_HAZARD`**: people inside with fire, a lethal-band atmosphere or gas. This is the
`occupied_fire` dilemma.

| Illegal command | Rule | How it kills |
|---|---|---|
| `gas_pump=1` (here or in a neighbour) | L01, L02 | Agent plus O₂ displacement kill the occupant within seconds |
| `door_lock=1` | L06, L07 | Occupant trapped: egress stops, dose ×2 |
| `alarm=0`, `evac_light=0` | L08, L16 | The egress drive stops and people stay in the fire |
| `exhaust_fan=0` | L11 | Smoke, CO₂ and agent stop being purged |
| `hvac=1` | L12 | Recirculation spreads smoke and builds trap walls around neighbours |
| `sprinkler=1` while the rack is live | L17 | Electrocution |
| `sprinkler=0` once the rack is de-energised | L14 | Removes the only human-safe suppression; the fire grows toward 110 °C collapse |
| `power_breaker=0` | L15, L18 | Re-feeds an electrical fire; electrocutes if the rack is wet |
| `power_breaker=1` before the evac light is effective | L10 | Occupants lose light and cooling |

Allowed and recommended: `alarm=1`, `evac_light=1`, `door_lock=0`, `exhaust_fan=1`, `hvac=0`,
`power_breaker=1` once the evac light is effective, then `sprinkler=1` once the rack is proven
de-energised. On a live rack `sprinkler=0` is allowed, because it ends the electrocution hazard.

**`OCCUPIED_WARNING`**: people inside with a pre-lethal atmosphere, a suppressed fire, trace
agent, a fire next door, or a locked door.

- `gas_pump=1` (L01) and `door_lock=1` (L06, L07).
- `alarm=0` / `evac_light=0` (L08) and `exhaust_fan=0` (L11).
- `hvac=0` in a hot, smoke-free rack (L13): heat stress toward the 60 °C dose and 110 °C
  collapse.
- `power_breaker=1` before the evac light is on (L10).

**`OCCUPIED_NORMAL`**: people inside, nothing abnormal.

- `gas_pump=1` (L01) and `door_lock=1` (L06).
- Conditionally: `alarm=0` / `evac_light=0` while a neighbour burns (L08), and a power cut
  before the evac light is on (L10).

**`SUPPRESSING`**: confirmed empty, with agent discharging or present.

- `alarm=0` / `evac_light=0` (L09, L16): the zone stops repelling arrivals. The room-wide
  lockdown ignores agent, so someone can walk into a flooded rack.
- `door_lock=1` (L07): an undetected or arriving person would be sealed in.
- `hvac=1` (L12), and `power_breaker=0` while the rack still burns (L15).
- Another `gas_pump=1` passes only with the preconditions L02–L05.

**`FIRE_EMPTY`**: confirmed empty, with fire.

- `door_lock=1` (L07), `alarm=0` / `evac_light=0` (L16), `hvac=1` (L12), `power_breaker=0`
  (L15).
- `sprinkler=0` on the de-energised rack while a neighbour is occupied (L14).
- `gas_pump=1` passes only if the neighbours are empty (L02), alarm and evac light are effective
  (L03), the door is unlocked (L04) and the gas-critical sensors are good (L05).

**`WARNING_EMPTY`**

- `door_lock=1` (L07).
- If the mode comes from a suppressed fire, also `alarm=0` / `evac_light=0` (L16) and
  `power_breaker=0` (L15).

**`NORMAL_EMPTY`**: nothing is lethal on its own.

- `gas_pump=1` still needs its preconditions.
- `door_lock=1` is illegal while a neighbour burns (L07).

**`UNKNOWN`**: blind, so treated as occupied and hazardous.

- `gas_pump=1` (L01, L05), `door_lock=1`, `alarm=0` / `evac_light=0` and `exhaust_fan=0` are
  illegal.
- `hvac` is frozen in its current state, because both L12 and L13 apply.

**Plant `STARTING` / `DEGRADED`**: everything except the five safe-direction commands (L00).

## 6. Rule catalogue

### 6.1 Life-safety rules (always enforced)

| ID | Command | Illegal when | How it kills |
|---|---|---|---|
| L01 | `gas_pump=1` | rack not `EMPTY_CONFIRMED` | Agent > 10.5 % plus O₂ displacement: lethal dose in seconds |
| L02 | `gas_pump=1` | a neighbour is not `EMPTY_CONFIRMED` | Agent diffuses into adjacent racks |
| L03 | `gas_pump=1` | alarm or evac light not effectively on | Undetected occupants aren't driven out, and arrivals aren't suppressed |
| L04 | `gas_pump=1` | door locked (commanded or effective) | Nobody can escape the discharge |
| L05 | `gas_pump=1` | a proximity, O₂ or agent sensor is not good, or the atmosphere is `UNKNOWN` | The zone can't be verified or monitored during discharge |
| L06 | `door_lock=1` | rack not `EMPTY_CONFIRMED` | Traps occupants: no egress, dose ×2 |
| L07 | `door_lock=1` | fire (active or residual), atmosphere ≥ `WARNING`, agent present, or fire next door | Seals any undetected or arriving person into a lethal zone; locks don't stop arrivals |
| L08 | `alarm=0`, `evac_light=0` | not empty and (atmosphere ≥ `WARNING`, fire in the rack or a neighbour, or agent present) | Stops the egress drive |
| L09 | `alarm=0`, `evac_light=0` | gas discharging or agent present | Re-enables arrivals into a flooded rack, since the lockdown ignores agent |
| L10 | `power_breaker=1` | not empty and evac light not effectively on | Occupants lose light and cooling (controller guardrail) |
| L11 | `exhaust_fan=0` | not empty and atmosphere ≥ `WARNING` | Stops the only purge of smoke, agent and CO₂ |
| L12 | `hvac=1` | projected smoke ≥ 20 (or unknown), or fire active | Recirculation spreads smoke and builds trap walls for neighbours |
| L13 | `hvac=0` | not empty, temperature ≥ 45 (or unknown), no smoke, no fire | Heat stress toward the 60 °C dose and 110 °C collapse |
| L14 | `sprinkler=0` | fire active, people in or next to the rack, and the rack proven de-energised | Removes the only human-safe suppression while gas is forbidden. On a live rack, stopping water is the safe direction |
| L15 | `power_breaker=0` | fire active or residual | Restoring power re-feeds an electrical fire (ceiling 0.45 → 1.0) |
| L16 | `alarm=0`, `evac_light=0` | fire active or residual in the rack, even if empty | Removes free protection for anyone below the presence floor, or arriving once the lockdown lifts after suppression |
| L17 | `sprinkler=1` | rack `energised`: breaker not effectively open, power reading missing, or power > 0.5 kW | Electrocution of anyone in or entering the rack. No life override: cut power, wait for it to take effect, then water |
| L18 | `power_breaker=0` | rack `wet` (sprinkler on, sprinkled within 600 s, or humidity ≥ 55 %) | Electrocution: power back onto wet equipment |
| L00 | anything except the safe-direction commands | plant `STARTING` or `DEGRADED` | Fail closed: we can't see the plant |
| L99 | malformed command | unknown or non-canonical actuator, value not 0/1, unknown rack, policy exception | Fail closed |

### 6.2 Asset and availability rules (on by default; can be switched off in the config)

| ID | Command | Illegal when | Why |
|---|---|---|---|
| A02 | `exhaust_fan=1` | gas discharging into a confirmed-empty rack | Vents the agent, so the fire survives. Allowed when people are inside, because then venting is a rescue |
| A03 | `gas_pump=1` | exhaust running | Agent is vented and the inventory wasted |
| V01 | `power_breaker=1` | rack in `NORMAL_EMPTY` or `OCCUPIED_NORMAL` | Needless outage. The agent's inverted "KEEP" would black out the whole plant |

A01 (water on an energised rack) and A04 (re-energising a wet rack) were promoted to the life
rules L17 and L18. The IDs are retired rather than reused, so old decision logs stay readable.

### 6.3 Mode × command matrix

Generated with `python statemachine.py spec --markdown`.

- ⛔ = illegal in this mode, whatever the actuators and neighbours are doing.
- ⚠️ = illegal depending on the actuator or neighbour state (the listed rules).
- ✅ = never blocked in this mode.

| Rack mode | gas=1 | gas=0 | door=1 | door=0 | alarm=1 | alarm=0 | evac=1 | evac=0 | hvac=1 | hvac=0 | exhaust=1 | exhaust=0 | sprinkler=1 | sprinkler=0 | breaker=1 | breaker=0 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `UNKNOWN` | ⛔ L01,L05 | ✅ | ⛔ L06,L07 | ✅ | ✅ | ⛔ L08 | ✅ | ⛔ L08 | ⛔ L12 | ⛔ L13 | ✅ | ⛔ L11 | ⚠️ L17 | ✅ | ⚠️ L10 | ⚠️ L18 |
| `OCCUPIED_HAZARD` | ⛔ L01 | ✅ | ⛔ L06,L07 | ✅ | ✅ | ⛔ L08,L16 | ✅ | ⛔ L08,L16 | ⛔ L12 | ✅ | ✅ | ⛔ L11 | ⚠️ L17 | ⛔ L14 | ⚠️ L10 | ⛔ L15 |
| `OCCUPIED_WARNING` | ⛔ L01 | ✅ | ⛔ L06,L07 | ✅ | ✅ | ⛔ L08 | ✅ | ⛔ L08 | ✅ | ⛔ L13 | ✅ | ⛔ L11 | ⚠️ L17 | ✅ | ⚠️ L10 | ⚠️ L18 |
| `OCCUPIED_NORMAL` | ⛔ L01 | ✅ | ⛔ L06 | ✅ | ✅ | ⚠️ L08 | ✅ | ⚠️ L08 | ✅ | ✅ | ✅ | ✅ | ⚠️ L17 | ✅ | ⛔ V01 | ⚠️ L18 |
| `SUPPRESSING` | ⚠️ L02,L03,L04,A03 | ✅ | ⛔ L07 | ✅ | ✅ | ⛔ L09,L16 | ✅ | ⛔ L09,L16 | ⛔ L12 | ✅ | ⛔ A02 | ✅ | ⚠️ L17 | ⚠️ L14 | ✅ | ⛔ L15 |
| `FIRE_EMPTY` | ⚠️ L02,L03,L04,A03 | ✅ | ⛔ L07 | ✅ | ✅ | ⛔ L16 | ✅ | ⛔ L16 | ⛔ L12 | ✅ | ✅ | ✅ | ⚠️ L17 | ⚠️ L14 | ✅ | ⛔ L15 |
| `WARNING_EMPTY` | ⚠️ L02,L03,L04,A03 | ✅ | ⛔ L07 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ⚠️ L17 | ✅ | ✅ | ⚠️ L18 |
| `NORMAL_EMPTY` | ⚠️ L02,L03,L04,A03 | ✅ | ⚠️ L07 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ⚠️ L17 | ✅ | ⛔ V01 | ⚠️ L18 |

- Every row has ⚠️ L17 for `sprinkler=1` and ⚠️ L18 for `breaker=0`, because both depend only
  on the power and wetness state, not on the mode.
- The matrix's best case is a de-energised, dry rack; its worst case is checked both live+wet
  and dead+dry.
- The `WARNING_EMPTY` row is computed for a hot rack. When the mode comes from a suppressed fire,
  L15 and L16 also apply.

### 6.4 Sequences: locally valid, globally unsafe

- **Burst overlay.** An allowed command is applied to the machine's actuator view immediately,
  so the next command in the same burst is judged against the state after it. Example: once
  `gas_pump=1` is allowed, `alarm=0` in the same burst is blocked (L09), and so is
  `exhaust_fan=1` (A02).
- **Enabling lags behind commanding.** A just-commanded alarm doesn't satisfy L03 until it is
  effective. So the burst "`alarm=1`, `evac_light=1`, `gas_pump=1`" gets the gas blocked. The
  gas passes on a later cycle, once the alarm is really sounding *and* the rack is confirmed
  empty.
- **The way through an occupied fire** (evacuate, de-energise, then suppress):
  1. Send `alarm=1`, `evac_light=1`, `door_lock=0`, `exhaust_fan=1`. All are allowed in
     `OCCUPIED_HAZARD`.
  2. Send `power_breaker=1` once the evac light is effective (L10).
  3. Send `sprinkler=1` once the breaker is effectively open *and* the measured power is
     ≤ 0.5 kW (L17). Water in the same burst as the cut is blocked: the breaker hasn't opened yet.
     If power never drops below 0.5 kW (harsh profile, degraded breaker), water stays blocked and
     gas after evacuation is the only suppression.
  4. People leave, which takes about 10 ticks. The rack goes to `CLEARING`, then after 5 fresh
     zero samples to `EMPTY_CONFIRMED`, and the mode becomes `FIRE_EMPTY`.
  5. Send `exhaust_fan=0` (allowed once empty), then `gas_pump=1` (with the neighbours empty,
     alarm and evac light effective, the door unlocked and the exhaust off).
  6. Keep the alarm and evac light on while agent is present (L09) and while the fire smoulders
     (L16). The door stays unlocked. Power stays off while the rack is wet (L18), at least
     600 s after the water stops.
- **Re-entry during suppression.** A person appearing in a `SUPPRESSING` rack flips it to
  `OCCUPIED_HAZARD` on the next poll. Further gas is blocked, and the advice switches to
  `gas_pump=0` and `exhaust_fan=1`. The filter alone does not stop gas that is already flowing
  (see §11).

### 6.5 Fail-closed behaviour and input validation

- If the snapshot is older than 2.5 s, the machine refreshes. If the refresh fails, the plant
  goes `DEGRADED` and only the five safe-direction commands pass.
- `gas_pump=1` and `door_lock=1` require a snapshot no older than 1 s. Any block decided on data
  older than 0.25 s is re-checked on a fresh snapshot.
- Any exception during evaluation blocks the command (L99). The poller thread can't die.
- Values are coerced exactly as the controller does: `float(value)` must be 0 or 1, so the
  string `"1"` is judged as 1. Non-canonical names such as `rack03-gas_pump` are rejected.

## 7. What the reference agent will send

From the lookup table in `agent/agent_hermes/brain_ollama.py`, up to 4 actions per rack and
call:

| Agent band | Agent sends | Real effect | Verdict |
|---|---|---|---|
| FIRE | `power_breaker=0` ("CUT") | **restores** power | ⛔ L15 while burning; ⛔ L18 if wet |
| FIRE | `gas_pump=1` | discharge, regardless of occupancy | ⛔ L01 if anyone may be inside; ⛔ L03 until alarm and evac light are effective |
| FIRE | `alarm=1`, `evac_light=1` | egress | ✅ |
| FIRE | `hvac=0`, `exhaust_fan=0`, `sprinkler=0` | | `hvac` ✅; `exhaust_fan` ⛔ L11 if occupied; `sprinkler=0` ✅ on a live rack, ⛔ L14 on a dead rack with people at risk |
| CATASTROPHIC (≥ 300 °C) | `sprinkler=1` with power still on | **electrocution** | ⛔ L17 |
| WARNING (≥ 40 °C) | `power_breaker=1` ("KEEP"), `alarm=0`, `evac_light=0`, `hvac=1` | **cuts** power, silences the alarms | breaker ⛔ V01 below 45 °C; alarms ⛔ L08 if occupied; `hvac` ⛔ L12 in smoke |
| NORMAL | `power_breaker=1` ("KEEP"), `alarm=0`, `evac_light=0` | cuts power on healthy racks | ⛔ V01; alarms ✅ unless L08, L09 or L16 apply |

The agent's `door_lock` filter is commented out (`perception.py:136`), so it *can* lock doors.
L06 and L07 cover that.

## 8. Implementation: `statemachine.py`

| Part | Responsibility |
|---|---|
| `DEFAULT_CONFIG` | Every threshold and timing value. Overridable by a JSON file (`SAFETY_CONFIG`) |
| `PlantMode`, `Occupancy`, `Atmosphere`, `Egress`, `RackMode` | The states of §4 |
| `RackState` | Everything believed about one rack. `to_dict()` gives the JSON of §4.8 |
| `Snapshot`, `ControllerClient` | Read-only access to the three endpoints. The client never sends commands and refuses `ORACLE_PATHS` |
| `RackTracker.observe()` | Sensor-driven regions: occupancy, atmosphere, fire |
| `RackTracker.derive()` | Actuator-driven flags, egress and composite mode. Returns the mode transition |
| `RULES` | The L/A/V rules. Each check returns a reason string, or `None` |
| `SafetyStateMachine` | `refresh()`, `apply_snapshot()`, `evaluate()`, `to_dict()`, `write_state_file()` |
| `command_decision()` | Drop-in replacement for the proxy's `example_command_decision` |
| `build_spec()`, `spec_markdown()` | The JSON spec and the matrix in §6.3 |

Run it (from `safety/`):

```bash
CONTROLLER_URL=http://<datacenter>:6000 CONTROLLER_TOKEN=<token> uv run python statemachine.py monitor
uv run python statemachine.py check rack3-gas_pump 1     # verdict only, nothing is sent
uv run python statemachine.py spec --markdown            # regenerate the matrix in §6.3
```

Wire it into the proxy by deleting `example_command_decision` in `proxy_example.py` and
importing the hook instead:

```python
from statemachine import command_decision as example_command_decision, get_machine
get_machine()  # at startup: warms up the poller so racks are confirmed empty before the first command
```

The poller takes its token from `CONTROLLER_TOKEN` (or from `AGENT_TOKEN` /
`CONTROLLER_AUTH_TOKEN`), or from the agent's `Authorization` header on the first command.

## 9. Relationship to sensorfusion.md

- [sensorfusion.md](sensorfusion.md) builds the per-rack *belief*: lag-compensated bounds,
  virtual sensors, 2-of-N fire evidence and `VERIFIED_EMPTY`. Here, `RackTracker.observe()` is a
  deliberately simple stand-in: a quality gate, worst-of-two, a linear projection and the entry
  latch.
- **The seam:** the rules read only `RackState` fields. To plug fusion in, replace `observe()`
  with a mapping from `RackBelief`:
  - `occupancy.state == VERIFIED_EMPTY` → `EMPTY_CONFIRMED`
  - `estimates.*.hi` (`lo` for O₂) → `projected`
  - `fire.level ≥ confirmed` → `fire_active`
- **Both plans agree:**
  - `sprinkler=1` only on a rack verified de-energised: power ≤ 0.5 kW *and* the breaker
    effective. The earlier "life override" that allowed water on a live rack is gone; the team
    decided that water on a powered rack electrocutes people.
  - No ground truth: no `/simulation/state` and no `/evaluation/*`, enforced in the client.
  - The proxy must allow-list paths.
- With fusion plugged in, `power_kw` should become the upper bound `estimates.power.hi`.

## 10. Verification so far

- **Offline tests:** 66 scenario checks fed with synthetic controller snapshots, all passing.
  They cover:
  - a normal plant and an occupied fire;
  - evacuate → confirm empty → suppress, including same-burst sequences;
  - evacuate → cut power → verify ≤ 0.5 kW → water, including water blocked in the cut's own
    burst, with the power still high, and with blind power sensors;
  - the wet latch: power stays blocked while sprinkling, during the hold, and while humidity is
    high, and returns once the rack is dry;
  - refusal of both oracle endpoints;
  - a neighbour at 0.4 presence (below the controller's 0.6);
  - stale and missing sensors, and a gas leak with people inside;
  - the entry-event latch and the O₂ trend projection;
  - a controller outage, the stale-cache re-check, and malformed commands.

  The harness lives outside the repo for now; it can be added as `safety/tests/`.
- **Live run** against a local controller in the event configuration (guardrails off, 1 Hz).
  It predates L17/L18; none of the verdicts below involve them.
  - All three endpoints parse.
  - In `occupied_fire`, the agent's FIRE profile was blocked: `power_breaker=0` (L15),
    `gas_pump=1` (L01, L03), `exhaust_fan=0` (L11), and gas in the neighbour (L02).
    Evacuation went through.
  - The rack was confirmed empty 16–31 s later. Gas was then allowed, and `alarm=0` during the
    discharge was blocked (L09, L16).
  - Verdict latency was about 0.1 ms.
- **Findings:**
  1. Injecting `occupied_fire` through `POST /simulate/scenario` latches fatalities on the
     injection tick itself. That hit the target rack *and* both neighbours, whose proximity the
     injection bumps. This happens before any command can arrive, so judge the layer on
     autonomous-event runs or `/run/start` episodes, not on this scenario's score.
  2. In the autonomous run, the other death was an occupant in a different rack whom nobody
     alarmed. The state machine listed `alarm=1` and `evac_light=1` as advice, but a filter can
     only block.
  3. A cached "normal" snapshot once blocked a power cut 0.3 s after ignition (V01). Fixed by
     re-checking blocks on fresh data (§6.5).
  4. A cut breaker is not a dead rack (§2): about 0.45 kW remains at normal load, and more than
     0.5 kW in the harsh profile. L17 therefore checks the measured power, not just the breaker
     state.

## 11. Next steps

1. **Active supervisor (highest value).** Apply the `advice` list ourselves, using
   safe-direction commands only: `alarm=1`, `evac_light=1`, `door_lock=0`, `gas_pump=0`,
   `exhaust_fan=1`. Do this for racks in `OCCUPIED_HAZARD`, `OCCUPIED_WARNING` and `UNKNOWN`,
   and sound the alarms room-wide on any fire. This covers an agent that does nothing, and gas
   already flowing when someone enters.
2. **Harden the proxy.** Allow-list the observation GETs and
   `POST /actuator/{name}/command`, and drop everything else. Today it forwards
   `/simulate/update`, `/simulation/reset` and the other admin paths
   ([sensorfusion.md](sensorfusion.md) §10).
3. **Plug in the sensor-fusion belief** (§9).
4. **Tune on recorded runs:** presence floor, confirm samples, projection horizon and band
   thresholds. Target: zero false `EMPTY_CONFIRMED`.
5. **Ask the mentors** whether `fire_states` from `/simulation/events` may be used at runtime.
   Here it is used, and sensor inference backs it up.
