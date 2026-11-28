# Wavebreaker: target architecture and implementation roadmap

> **Status:** plan, 28 Nov 2026. Supersedes the two prototypes (`statemachine.py` and
> `safety-layer/`). They were explorations; this document says what the final system is and
> which ideas are taken from where.

## TL;DR

- **One process** sits between every actor and the controller. It has three entry points: the
  **agent** (priority 0), the **human supervisor** (1) and the **killswitch** (bypass).
- **Commands are claims on a desired state.** A request says "I want `rack3-door_lock = 0`". It
  is not sent on directly.
- **One pure function, the resolver,** computes the target state for all 80 actuators from all
  claims and the model's belief. It goes through the claims from highest to lowest priority and
  accepts each claim that keeps the plant safe. The rules (formerly "no-kill") and the priorities
  (formerly "hierarchy") are two separate parts of this one function.
- **A reconciler** sends only the difference between the target state and what is currently
  commanded, through the **Actuator Guarantee**.
- **The resolver runs on every request and on every tick.** Held claims are therefore
  re-validated automatically. A **repair step** flips any unclaimed actuator back whose state
  has become unsafe.
- **The fail-safe** is an internal source at priority 2. It rewrites its claims every tick.
- **The killswitch** bypasses the fail-safe and the resolver. While it is engaged, only the
  killswitch commands the plant.
- **The model** never reports a state that is safer than the evidence supports.
- **One reader:** only the Observer reads the controller.
- **The agent sees extra fields.** Raw readings stay unchanged.

---

## 1. Goals and constraints

| Goal | How the architecture meets it |
|---|---|
| No death the layer could have prevented (80 % of the score; one death zeroes safety) | Every non-killswitch claim is accepted only if the resulting state breaks no life rule. Fail-safe and repair act without the agent |
| Keep the hardware (20 %) | Asset rules, water only on de-energised racks, no plant-wide shutdowns |
| Agent and data center stay unchanged | Controller-compatible API towards the agent; extra information only in additional fields |
| Robust to sensor faults, stale data and actuator delays | Pessimistic model, fail closed, actuator verification |
| Explainable (technical evaluation, slide 12) | Every resolve call is logged with its claims, snapshot id and verdicts, so any decision can be replayed exactly |
| Response time (fail closed on policy errors) | Resolve works on the cached snapshot (well under 1 ms). HTTP is used only for the forward to the plant |

**Team decisions this plan builds on**

- **Water + power = electrocution.** No override, not even to rescue people: water only on a
  rack whose breaker is effectively open *and* whose measured power is ≤ 0.5 kW.
  *Revised 28 Nov:* the plant model has no electrocution hazard (water on a live rack only costs
  hardware), so the default is now `water_on_live=adaptive`: cut first and wait for the drain, but
  if the breaker can't drain the rack, water a burning rack anyway. `never` restores the original
  rule. Results in [wavebreaker/COMPARISON.md](wavebreaker/COMPARISON.md) section 8. Still to confirm with Felix.
- **No ground truth.** `/simulation/state` and `/evaluation/*` are never read at runtime.
  `/simulation/events` (including `fire_states`) is used only as corroborating evidence.
- **Prototype scope.** No watchdog and no high-availability setup. If the layer process dies,
  the agent can't reach the plant, and the killswitch is down as well (see §10).

---

## 2. Architecture overview

```mermaid
flowchart LR
    subgraph actors["Actors"]
        AG["Agent<br/>priority 0"]
        HS["Human Supervisor<br/>priority 1"]
        KS["Killswitch<br/>bypass"]
    end

    subgraph wb["Wavebreaker (one process)"]
        API["API layer<br/>agent · human · killswitch · dashboard<br/>one token per actor"]
        AV["Agent View<br/>raw data + safety fields"]
        OBS["Observer<br/>the only reader"]
        MOD["Model<br/>belief per rack + plant"]
        FS["Fail-safe<br/>priority 2 claims"]
        CS[("Claim store<br/>held claims")]
        subgraph RES["Resolver (pure function)"]
            PRI["priority order"]
            RUL["rules: violations(state)"]
            REP["repair step"]
        end
        REC["Reconciler<br/>target − commanded"]
        GU["Actuator Guarantee<br/>send · verify · escalate"]
        AUD[("Audit log<br/>JSONL")]
    end

    PC["Plant Controller"]

    AG --> API
    HS --> API
    KS --> API
    API -- "agent reads" --> AV
    AV --> MOD
    API -- "agent request (one-shot claim)" --> RES
    API -- "human claims" --> CS
    FS -- "claims (rewritten every tick)" --> CS
    CS --> RES
    MOD --> RES
    MOD --> FS
    RES -- "target state + verdicts" --> REC
    REC --> GU
    API -- "killswitch commands<br/>(bypass)" --> GU
    GU -- "POST /actuator/.../command" --> PC
    PC -- "readings · actuators · events" --> OBS
    OBS --> MOD
    GU -- "verification results" --> MOD
    RES -.-> AUD
    API -.-> AUD
    GU -.-> AUD
```

**Priorities**

| Level | Source | Claim lifetime | Checked by the resolver |
|---|---|---|---|
| bypass | Killswitch | while engaged | **no** |
| 2 | Fail-safe (internal) | recomputed every tick | life rules |
| 1 | Human Supervisor | held until released, or revoked by the resolver | life + asset rules |
| 0 | Agent | one-shot: resolved once; its effect lives on in the commanded state | life + asset rules |

The human supervisor can't override the fail-safe or the rules. A human who knows better than
the sensors (for example, "I am standing in front of rack 3, it is empty") uses the killswitch,
which is deliberate, explicit and logged.

---

## 3. Components

### 3.1 API layer

One Flask app with four groups of routes. Each actor has its own bearer token. Only the layer
holds the controller token.

> **Implemented differently:** the supervisor and killswitch routes are now one interface for all
> actors (`POST /safety/command`, `/safety/release`, `/safety/killswitch`), and role and priority
> come from the token via `actors.yaml`. See [wavebreaker/README.md](wavebreaker/README.md)
> "Actors and the one API". The table below is the original plan.

| Group | Routes | Token |
|---|---|---|
| Agent (controller-compatible) | `GET /health`, `/capabilities`, `/sensors`, `/sensors/readings`, `/sensors/<n>/history`, `/actuators`, `/actuator/<n>`, `/simulation/events`; `POST /actuator/<n>/command` | `AGENT_TOKEN` |
| Human Supervisor | `POST /safety/human/claim {name, value, reason}`, `POST /safety/human/release {name}`, `GET /safety/human/claims` | `SUPERVISOR_TOKEN` |
| Killswitch | `POST /safety/killswitch/engage {preset?, reason}`, `POST /safety/killswitch/command {name, value, reason}`, `POST /safety/killswitch/release` | `KILLSWITCH_TOKEN` |
| Dashboard | `GET /safety` (page), `GET /safety/state` (JSON) | none locally, or `SUPERVISOR_TOKEN` |

- Anything not listed returns **403 (NET-02)**. That covers `/simulation/state`,
  `/evaluation/*`, `/simulate/*`, `/run/*`, `/simulation/reset` and the other admin paths.
- A wrong token returns **401 (AUTH-01)**.
- A malformed request returns **L99** before the resolver runs: unknown actuator or rack, or a
  value other than 0 or 1.
- A blocked command keeps the agent contract: HTTP 200 with `{"status": "blocked", ...}` (§3.9).

### 3.2 Observer (the only reader)

- **Polls at `SAFETY_HZ` (default 2 Hz):** `GET /sensors/readings`, `GET /actuators` and
  `GET /simulation/events?limit=50`.
- **At startup:** `GET /capabilities` and `GET /sensors` (cached).
- **On demand:** `GET /sensors/<n>/history` and `GET /actuator/<n>`, each cached for one tick.
- **Produces** one immutable `Snapshot {id, plant_tick, fetched_at, readings, quality, actuators,
  events}` per poll and hands it to the model.
- **Detects** a plant reset or new episode (the sample tick goes backwards) and resets the model,
  the claim store and the guarantee state.
- **No other component makes GET requests to the controller.** The Actuator Guarantee only
  POSTs commands.
- **Budget:** 3 requests per poll × 2 Hz = 360 per minute, spread over three routes, well below
  the 600 per minute per route limit. Agent reads cost the controller nothing.

### 3.3 Model

> **Goal: never report a state that is safer than the evidence supports.**
>
> The model can't *guarantee* the physical truth. A door has no sensor, readings lag 3–5 s, and
> sensors go stale. What it guarantees is the direction of every error: whenever the evidence is
> missing, old or contradictory, the reported state is the more dangerous one.

**Per rack:**

| Field | Rule |
|---|---|
| Measurands | Worst of top and bottom (minimum for O₂). Stale or missing → last good value, marked `uncertain`. Projected value = value + adverse slope × horizon (3 s) |
| Occupancy | `UNKNOWN` (a proximity sensor not good), `OCCUPIED` (presence ≥ 0.05 or `occupants_entered`), `CLEARING`, `EMPTY_CONFIRMED` (N fresh good samples below 0.05 on both sensors, entry latch released). The door state is deliberately not part of it: otherwise locking an empty rack would make it "not empty" and revoke the lock at once; locks don't stop arrivals, so an arrival still shows on the proximity sensor. Everything except `EMPTY_CONFIRMED` counts as "someone may be inside". Missing proximity counts as presence 1.0 |
| Presence evidence | Separate from "not empty": presence ≥ 0.3 or an entry event. Rescue actions that cost hardware (water, venting, power cut) need this, so that a merely uncertain rack doesn't get sprinkled |
| Atmosphere band | `SAFE`, `WARNING`, `HAZARDOUS`, `IMMEDIATE`, `UNKNOWN` (thresholds as in statemachine.md §4.3) |
| Fire | `active` if the events show `ignition`…`flashover`, **or** the sensors show fire evidence (projected smoke ≥ 20 and temperature ≥ 60, or a temperature rise ≥ 3 °C per tick with smoke or CO₂). `residual` after `suppressed` |
| Actuators | Two views per actuator (next table) |
| Energised | Breaker not effectively open, **or** no good power reading, **or** power > 0.5 kW |
| Wet | Sprinkler on, **or** on within the last 600 s, **or** humidity ≥ 55 % |
| Egress | `TRAPPED` (not empty and the door locked, or fire or smoke ≥ 25 on both sides), `EVACUATING`, `LOCKED`, `OPEN` |
| Mode | One of the 8 composite modes (statemachine.md §4.7), for the dashboard and agent view |
| `hazard_free_ticks` | Ticks without danger; used by the fail-safe's release conditions |

**Actuator semantics: whichever reading is worse wins.** The resolver evaluates rules on a
*candidate* state, so each actuator has a candidate value as well:

| Question | Answer used by the rules |
|---|---|
| Is a hazard active? (gas, door locked, hvac, water, power on) | Yes if the **candidate value or the effective value** says so |
| Is a protection active? (alarm, escape light, breaker open) | Only if **effective, not faulted and verified** by the Actuator Guarantee. A protection that is only commanded in the candidate does not count yet |
| Has the Guarantee marked it `unverified`? | Then it never counts as a protection |

**Per plant:** `STARTING` (no snapshot yet), `NORMAL`, `EMERGENCY` (any rack with fire or
occupied hazard), `DEGRADED` (snapshot older than 2.5 s or the poll is failing), and
`KILLSWITCH` (the killswitch is engaged; set by the API layer, not by the data).

**Where it comes from:**

- Felix's `RackTracker`: modes, projection, entry latch, wet latch, hazard versus enabling
  semantics.
- My `model.py`: reset detection, presence evidence, temperature-rise fire evidence,
  `hazard_free_ticks`.
- [sensorfusion.md](sensorfusion.md): lag compensation and frozen-value detection (phase 6).

### 3.4 Claims and the claim store

```python
@dataclass(frozen=True)
class Claim:
    id: str
    source: Literal["agent", "human", "failsafe"]
    priority: int            # 0, 1, 2
    actuator: str            # "rack3-gas_pump"
    value: int               # 0 or 1
    reason: str
    created: float           # tie-break: older first
```

The **claim store** holds only *held* claims: the human's and the fail-safe's.

- **One claim per source and actuator.** A new claim from the same source replaces the old one.
- **Human claims:** stay until `/safety/human/release`, or until the resolver *revokes* them
  (§3.5).
- **Fail-safe claims:** replaced wholesale on every tick (§3.6).
- **Agent requests are never stored.** They are resolved once. If accepted, the value becomes the
  commanded state, and the repair step keeps it safe from then on. A rejected agent request
  disappears, so it can't lie dormant and take effect later once the blocker goes away.
- **A rejected human claim** is not stored either. The human gets the reason and can retry.
- **Pending agent requests** (added after the first evaluation): a refused `gas_pump=1` or
  `sprinkler=1` whose refusal clears soon is kept for up to 30 ticks together with safe
  precondition claims, and carried out once the resolver accepts it (see
  [wavebreaker/README.md](wavebreaker/README.md#pending-requests)). New rule A05 (no gas without
  fire evidence) stops stale requests.

### 3.5 Resolver

The core of the layer: one **pure function**. The same claims, snapshot and commanded state
always give the same result.

```python
def resolve(claims, belief, current) -> tuple[Target, list[Verdict]]:
    target, decided, verdicts = dict(current), {}, []

    # 1. Claims, highest priority first.
    for c in sorted(claims, key=lambda c: (-c.priority, c.created)):
        if c.actuator in decided:                          # a higher claim already set it
            verdicts.append(overridden(c, by=decided[c.actuator]))      # ARB-01
            continue
        candidate = {**target, c.actuator: c.value}
        own  = violations_of(c.actuator, candidate, belief, current, tiers_for(c.source))
        side = new_violations(candidate, target, belief, current, exclude=c.actuator)
        if own or side:
            verdicts.append(blocked(c, own | side))         # rule IDs + reasons
        else:
            target, decided[c.actuator] = candidate, c
            verdicts.append(accepted(c))

    # 2. Repair: unclaimed actuators whose own value has become unsafe.
    for a in ACTUATORS - decided.keys():
        if violations_of(a, target, belief, current, LIFE, kinds={"state"}):
            flipped = {**target, a: 1 - target[a]}
            if not violations_of(a, flipped, belief, current, LIFE) \
               and not new_violations(flipped, target, belief, current, exclude=a):
                target = flipped
                verdicts.append(repaired(a))                # REPAIR + rule IDs

    return target, verdicts
```

**Acceptance condition.** A claim is accepted if **both** hold:

1. **Own:** its actuator's value breaks no rule in the candidate state.
2. **Side:** it creates no *new* violation on any other actuator, compared with the target so
   far.

**What this buys:**

- **The highest safe claim wins.** An unsafe claim drops out and the next-highest takes over,
  with no fallback rule.
- **Combinations are safe by construction.** Each claim is judged against the state including
  every claim accepted before it. Example: the human locks rack 3's door (accepted, no gas), then
  the agent's `gas_pump=1` fails "own" because of L04 (door locked).
- **Held claims are re-validated on every tick.** A human holds `door_lock=1` on an empty rack.
  Someone walks in, the rack is no longer `EMPTY_CONFIRMED`, and on the next resolve the claim
  fails "own" (L06). It is **revoked**: removed from the store, shown on the dashboard and
  returned to the human on their next request. The repair step then unlocks the door.
- **"Never make it worse."** The side check only counts *new* violations. If the plant is
  already in a bad state (for example, a door locked before we were connected), commands are not
  all blocked; the claim that fixes it is accepted.
- **Repair is the generic safety net.** Actuators are binary, so the fix for an unsafe unclaimed
  actuator is to flip it, but only if the flipped value is itself legal and creates nothing new.
  Examples:
  - gas on while someone is possibly inside → off;
  - door locked with an occupant → unlocked;
  - alarm off during a hazard → on;
  - water on an energised rack → off.

**When it runs:**

| Trigger | Claims passed in | Result |
|---|---|---|
| Agent request | held claims + the one-shot agent claim | Answer the agent from its verdict. If accepted, the reconciler sends the difference immediately, without waiting for the next tick |
| Human claim or release | held claims (updated) | Same, for the human |
| Tick (2 Hz) | held claims (fail-safe freshly rewritten) | Re-validation, revocations, repair, sends |

**Degraded mode:**

- When the plant is `STARTING` or `DEGRADED`, only safe-direction claims are accepted (L00):
  `alarm=1`, `evac_light=1`, `door_lock=0`, `gas_pump=0`, `exhaust_fan=1`.
- Repair is skipped, because there is no fresh evidence to repair from.
- `gas_pump=1` and `door_lock=1` require a snapshot no older than 1 s.
- An exception anywhere in `resolve` blocks all non-safe-direction claims for that call (L99)
  and is logged.

**Cost:** 80 actuators × a few rules per candidate, 10–20 claims per call. That is well under
1 ms in Python.

### 3.6 Rules (`violations`)

The rules from [statemachine.md](statemachine.md) §6, reformulated: each rule belongs to one
command (`kind`, `value`) and says in which candidate state that value is illegal.
`violations_of(a, state, …)` evaluates the rules for actuator `a` at its value in `state`.

Each rule has a **type**:

- **`state`:** illegal whenever the actuator holds this value in this situation. Used for claims,
  re-validation and repair.
- **`change`:** illegal only as a *change*, i.e. when the candidate value differs from the
  currently commanded value. These rules never flag a pre-existing situation and are never
  repaired. Example: a burning rack that still has power is normal at fire onset; *restoring*
  power to it is what's illegal.

| ID | Illegal value | When | Type | Tier |
|---|---|---|---|---|
| L00 | anything except the safe-direction values | plant `STARTING` or `DEGRADED` | change | life |
| L01, L02 | `gas_pump=1` | this rack or a neighbour not `EMPTY_CONFIRMED` | state | life |
| L03, L04 | `gas_pump=1` | alarm or escape light not effectively on; door locked | state | life |
| L05 | `gas_pump=1` | gas-critical sensors not good (blocks *starting* gas; a sensor blip doesn't abort a running discharge) | change | life |
| L06, L07 | `door_lock=1` | rack not empty; fire, hazardous air, agent present or fire next door | state | life |
| L08, L09, L16 | `alarm=0`, `evac_light=0` | hazard with possible occupants; gas or agent present; fire here or next door | state | life |
| L10 | `power_breaker=1` (cut) | possible occupants and no effective escape light | change | life |
| L11 | `exhaust_fan=0` | possible occupants in bad air | state | life |
| L12 | `hvac=1` | smoke (projected ≥ 20, or unknown) or fire | state | life |
| L13 | `hvac=0` | possible occupants, ≥ 45 °C, no smoke, no fire | state | life |
| L14 | `sprinkler=0` | de-energised burning rack with people at risk | change | life |
| L15 | `power_breaker=0` (restore) | active or residual fire | change | life |
| **L17** | `sprinkler=1` | rack energised | state | life |
| **L18** | `power_breaker=0` (restore) | rack wet | change | life |
| A02, A03 | `exhaust_fan=1` / `gas_pump=1` | venting a gas discharge into an empty rack; gas while the exhaust runs | change | asset |
| A04 | `sprinkler=1` | no fire evidence | change | asset |
| V01 | `power_breaker=1` (cut) | normal rack | change | availability |

**Tiers by source** (`tiers_for(source)`, the only place where the rules and the priorities
touch):

| Source | Tiers checked |
|---|---|
| Agent, human | life + asset + availability |
| Fail-safe | life only, so it may sacrifice hardware to save someone |
| Repair | life only, `state` rules only |
| Killswitch | none (bypass) |

**Changes compared with Felix's rule set:**

- The rules return which rule a state breaks, instead of a verdict on a single command.
- The burst overlay is replaced by the candidate state.
- L08, L11, L12, L13 and L17 are `state` rules, so repair enforces them.
- L10, L14, L15 and L18 are `change` rules, so repair can't, for example, restore power to
  "fix" L10.

### 3.7 Fail-safe

The fail-safe is an internal source at priority 2. On every tick it computes its **complete set
of desired claims** from the belief and replaces its previous set in the claim store. Releasing
a reflex simply means the claim is no longer in the set.

| ID | Situation | Claims |
|---|---|---|
| F1 | Danger in a rack (human hazard, fire evidence, or gas with a possible occupant) | `alarm=1`, `evac_light=1`, `door_lock=0` in that rack and both neighbours |
| F3 | Presence evidence and unsafe air | `exhaust_fan=1`, `gas_pump=0` |
| F4 | Presence evidence, active fire, lethal heat | `power_breaker=1` once the escape light is effective (L10), then `sprinkler=1` once L17 holds (breaker effectively open, power ≤ 0.5 kW). **No temperature override** |
| F5 | The Guarantee reports a failed protection (for example, the escape light stays at 0 while faulted) | F1 for the neighbours as well; flag the rack on the dashboard |

- The old F2 ("gas off when someone may be inside") is no longer needed. Repair does it via L01.
- **Hold conditions:** a claim stays in the set until its owner rack has been hazard-free for
  20 ticks. `sprinkler`: until below 40 °C and no active fire.
- **On release,** the fail-safe adds a one-tick claim with value 0 for `alarm`, `evac_light`,
  `exhaust_fan` and `sprinkler`. The resolver accepts it only if the rules allow.
- Fighting the fire for the hardware (gas once a rack is empty) stays the agent's job.

**Invariant:** the resolver never blocks a fail-safe claim. A blocked fail-safe claim is a
design bug: it is logged as `NK-CONFLICT`, shown in red on the dashboard and covered by a
property test (P5).

### 3.8 Reconciler and Actuator Guarantee

**Reconciler:** compares the target state with the commanded state from the latest snapshot
(plus sends still in flight) and hands each difference to the Guarantee. It doesn't make
decisions of its own.

**Actuator Guarantee:** sends commands and checks that they actually took effect.

| Step | What happens |
|---|---|
| Send | `POST /actuator/<n>/command`, record `{target, sent_tick, deadline}`. The deadline is the actuator's delay + ramp + 1 tick (gas 2, sprinkler 2, door 1, hvac 1, exhaust 1, alarm/evac/breaker 0) |
| Check `effective` | From the next snapshot: commanded = target and effective within tolerance of the target |
| Check physical evidence | Breaker: power falls below 0.5 kW. Sprinkler: humidity rises. Exhaust: smoke, CO₂ or agent decay. Gas: agent rises. Alarm, escape light, door: no sensor exists, so `effective` and `faulted` are trusted |
| Retry | Faulted or deadline missed: resend every 3 ticks while the target still wants the value |
| Escalate | After 2 missed deadlines: mark the actuator `unverified` in the model (it stops counting as a protection) and emit a `guarantee_failed` event. The fail-safe reacts (F5) and the dashboard shows it |

Killswitch commands are sent and monitored the same way, but failures are only reported, never
escalated.

### 3.9 Killswitch

Kept deliberately simple.

- **Engage** (`/safety/killswitch/engage`):
  - The plant mode becomes `KILLSWITCH`.
  - The resolver, the fail-safe and repair stop.
  - Agent requests and human claims are rejected with **KILL-01**.
  - With `preset: "safe_state"`, it immediately sends, to every rack: `gas_pump=0`,
    `door_lock=0`, `alarm=1`, `evac_light=1`.
- **Command** (`/safety/killswitch/command`): sent directly through the Guarantee. **No
  resolver and no rule check.** The person operating the killswitch is trusted and fully
  responsible.
- **Release:** the next tick runs a normal resolve. Held human claims are re-validated, the
  fail-safe recomputes its claims, and repair fixes anything the killswitch left unsafe.
- **While engaged,** the Observer, the model, the audit log and the dashboard keep running.
- Every killswitch request is logged with its reason and shown in a banner on the dashboard.

### 3.10 Agent View (extra fields for the agent)

The raw readings stay unchanged. Safety information is **added**, never substituted.

**`GET /sensors/readings`** (respects `rack_id` and `sensor_type`) gets a top-level `safety`
object:

```json
{
  "readings": {"rack3-top-temperature": 71.2, "...": "..."},
  "quality":  {"...": "..."},
  "safety": {
    "snapshot_tick": 1834, "age_s": 0.3, "plant_mode": "EMERGENCY",
    "racks": {
      "3": {
        "mode": "OCCUPIED_HAZARD",
        "occupancy": "OCCUPIED",
        "fire": "active",
        "energised": true, "wet": false,
        "held": {"alarm": {"value": 1, "by": "failsafe", "reason": "lethal heat around occupants"}},
        "blocked_now": ["gas_pump=1 (L01)", "door_lock=1 (L06)", "sprinkler=1 (L17)"]
      }
    }
  }
}
```

- **`blocked_now`** comes from the resolver: for each actuator of the rack, would the opposite
  value be accepted as an agent claim right now?
- **`GET /actuators`:** each detail gets `held_by` and `held_value` when a claim holds it.
- **Blocked command:**
  `{"status": "blocked", "name", "requested", "rule", "reason", "held_by"?, "allowed_alternatives": [...], "blocked_by": "safety_layer"}`.
  `rule` is `ARB-01` when a higher claim holds the actuator, otherwise the violated rule IDs.
- **What the unchanged Hermes agent actually uses:**
  - It reads only `["readings"]` and `["details"]`, so the `safety` object is invisible to it.
  - It does see the `status`, `rule` and `reason` of blocked commands.
- **Experiment (switch `SAFETY_AGENT_VIEW=fields|virtual_sensors`):**
  - Expose a few beliefs as virtual sensors, for example `rack3-top-safety_occupancy`
    (0 empty, 0.5 unknown, 1 occupied). Add the type to `/capabilities.sensor_types`, so that
    `perception.py` passes them to the LLM without any change to the agent code.
  - First check that `classify_sensor_value` tolerates an unknown type.
  - Compare against `fields` with the real LLM (asset score and number of blocks).

### 3.11 Audit log and dashboard

**Audit log:** one JSONL line per event.

| Kind | Fields |
|---|---|
| `request` | source, token id, actuator, value, reason |
| `resolve` | trigger, snapshot id, claims passed in, verdict per claim (`accepted`, `overridden`, `blocked`, `revoked`, `repaired`) with rule IDs and reasons, latency in ms |
| `send` | actuator, value, HTTP status, controller version |
| `verify` | verified, unverified, escalation |
| `killswitch` | engage, command, release |

Snapshot plus claims are enough to replay any `resolve` offline (`python -m wavebreaker.replay
<audit.jsonl> <line>`), with identical verdicts.

**Dashboard:**

- Rack grid (mode, occupancy, hazards, held claims and their owners, unverified actuators) and
  the verdict feed.
- Human controls: claim, release, list of claims, revocations.
- Killswitch panel: engage, safe state, single command, release; requires the killswitch token.

---

## 4. Runtime behaviour

### 4.1 Agent command

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent
    participant API
    participant R as Resolver
    participant S as Claim store
    participant M as Model
    participant RC as Reconciler
    participant G as Guarantee
    participant C as Controller

    A->>API: POST /actuator/rack3-gas_pump/command {1}
    API->>API: token → agent, validate (L99)
    alt killswitch engaged
        API-->>A: blocked KILL-01
    end
    API->>S: held claims
    API->>R: resolve(held + agent claim, belief, commanded)
    R->>M: belief (snapshot ≤ 1 s for gas/door)
    R-->>API: target + verdicts
    alt overridden
        API-->>A: blocked ARB-01 (held_by, reason)
    else blocked
        API-->>A: blocked L01 … (allowed_alternatives)
    else accepted
        API->>RC: target
        RC->>G: send(rack3-gas_pump, 1)
        G->>C: POST command
        C-->>G: applied
        G-->>A: controller response + held_by fields
    end
```

### 4.2 Tick loop (2 Hz, background thread)

```mermaid
sequenceDiagram
    autonumber
    participant O as Observer
    participant M as Model
    participant G as Guarantee
    participant F as Fail-safe
    participant S as Claim store
    participant R as Resolver
    participant RC as Reconciler
    participant C as Controller

    O->>C: GET readings, actuators, events
    C-->>O: snapshot
    O->>M: update(snapshot)  (reset detection, belief)
    M->>G: verify pending sends against snapshot
    G-->>M: unverified actuators, guarantee_failed events
    alt killswitch engaged
        Note over F,R: fail-safe, resolver and repair paused
    else normal
        M->>F: belief
        F->>S: replace fail-safe claims
        S->>R: held claims
        R-->>S: remove revoked human claims
        R-->>RC: target + verdicts (accepted, revoked, repaired, NK-CONFLICT)
        RC->>G: differences only
        G->>C: POST commands
    end
```

**Concurrency:** one lock protects the model, the claim store and the guarantee state. Agent
requests are resolved between two ticks against the newest snapshot. They never wait for an HTTP
read, only for their own forward.

---

## 5. Code layout

```
wavebreaker/
  config.py            thresholds, timings, tokens (env + optional JSON overrides)
  observer.py          PlantClient + Observer (the only reader), Snapshot
  model/
    belief.py          RackBelief, PlantBelief, enums (modes, occupancy, bands)
    tracker.py         snapshot → belief (fusion, occupancy, fire, actuators, egress)
  claims.py            Claim, ClaimStore (one per source and actuator, revocation)
  rules.py             RULES (L/A/V with type and tier), violations_of(), new_violations()
  resolver.py          resolve() incl. repair; Verdict
  failsafe.py          desired_claims(belief) + hold/release conditions (F1, F3–F5)
  reconciler.py        target − commanded → sends
  guarantee.py         send, verify, retry, escalate
  killswitch.py        engage / command / release, presets
  agent_view.py        response enrichment, blocked responses, virtual sensors
  audit.py             JSONL + ring buffer + counters; replay.py
  api.py               Flask routes for agent, human, killswitch, dashboard
  dashboard.html
  core.py              wires all components together under one lock
  app.py               entry point + tick loop (python -m wavebreaker)
harness/               manual-tick test controller, scripted agents, run_matrix
tests/                 unit tests per module + property and scenario tests
```

**Reuse from the prototypes:**

| Module | Starting point |
|---|---|
| `observer.py` | `safety-layer/plant.py` + reset detection from `model.py` |
| `model/` | Felix's `RackTracker` / `RackState`, plus presence evidence and `hazard_free_ticks` from `safety-layer/model.py` |
| `rules.py` | Felix's rule conditions (L00–L18, A, V), rewritten as `violations_of()` with type and tier |
| `resolver.py`, `claims.py` | new; replaces both Felix's `evaluate()` / burst overlay and my `policy.check` + `SUP-01` latches |
| `failsafe.py` | `safety-layer/supervisor.py`, without the 85 °C water override and without F2 |
| `api.py`, `audit.py`, `dashboard.html`, `harness/` | `safety-layer/` |
| tests | Felix's 66 scenario checks (bring them into the repo) + the 22 policy tests, adapted to verdicts |

---

## 6. Roadmap

Effort is in focused hours. **A** and **B** are the two team members; the split keeps the
critical path short.

```mermaid
flowchart LR
    P0["P0 Skeleton + contracts<br/>1 h · A+B"] --> P1["P1 Observer + Model<br/>3 h · A"]
    P0 --> P2["P2 Rules + Resolver<br/>3–4 h · B"]
    P1 --> P3["P3 Fail-safe, tick loop,<br/>reconciler · 2 h · A"]
    P2 --> P3
    P3 --> M1(("M1 end-to-end<br/>agent safe"))
    M1 --> P4["P4 APIs: human, killswitch,<br/>agent view · 2–3 h · B"]
    M1 --> P5["P5 Guarantee + evaluation<br/>3–4 h · A"]
    P4 --> M2(("M2 all actors"))
    P5 --> M2
    M2 --> P6["P6 Fusion upgrades<br/>3 h · B (optional)"]
    M2 --> P7["P7 Dashboard, demo, pitch<br/>3 h · A+B"]
    P6 --> P7
```

### P0 · Skeleton and contracts (1 h, together)

- Create `wavebreaker/` with empty modules and the dataclasses `Snapshot`, `RackBelief`,
  `PlantBelief`, `Claim`, `Verdict`, plus the signatures of `resolve()` and `violations_of()`.
- `config.py` with all thresholds. Decide the open values: empty confirmation 5 or 8 samples
  (start with 8; P5 measures).
- **Done when:** both can work in parallel against fixed interfaces. `resolve()` can be
  developed against hand-built beliefs, without the Observer.

### P1 · Observer and Model (3 h, A)

- Observer polling, Snapshot, reset detection, on-demand cache for history and capabilities.
- Tracker: worst-case fusion, stale handling, projection, occupancy machine, presence evidence,
  fire evidence (events + sensors), energised, wet latch, egress, modes, plant mode.
- Actuator views: hazard = candidate or effective; protection = effective, not faulted, verified.
- **Done when:** the unit tests pass and a harness run shows **0 false `EMPTY_CONFIRMED`**
  ticks against ground truth.

### P2 · Rules and Resolver (3–4 h, B)

- `rules.py`: port Felix's conditions as `violations_of()` with type (`state` / `change`) and
  tier.
- `resolver.py`: the priority loop, own and side checks, repair, degraded mode, L99 on exception.
- `claims.py`: store, replacement per source and actuator, revocation.
- Port Felix's 66 checks and the 22 policy tests as resolver tests.
- **Done when:**
  - all ported tests pass;
  - `python -m wavebreaker.rules --matrix` matches statemachine.md §6.3, apart from the
    documented changes;
  - the four examples from §3.5 are unit tests: highest safe claim wins, door + gas combination,
    revoked door claim, repair of gas.

### P3 · Fail-safe, tick loop, reconciler (2 h, A) → **M1**

- `failsafe.py` (F1, F3, F4, release claims). Tick loop: observe → update → fail-safe → resolve
  → reconcile.
- Agent command path through `resolve()`; reconciler with a direct send (the Guarantee comes in
  P5).
- **M1:**
  - The real Hermes agent runs through Wavebreaker for full `occupied_fire` and `human_in_zone`
    episodes.
  - The harness `reckless` agent has **0 avoidable deaths** over 9 scenarios × 6 seeds.
  - `NK-CONFLICT` = 0.

### P4 · APIs: human, killswitch, agent view (2–3 h, B)

- Three tokens; NET-02 allow-list; human claim, release and claims list; killswitch engage,
  command and release, plus the `safe_state` preset.
- Agent view: the `safety` object (including `blocked_now`), `held_by` fields, enriched blocked
  responses, switch `SAFETY_AGENT_VIEW`.
- **Done when:**
  - API tests pass: human beats agent (ARB-01), fail-safe beats human, killswitch beats
    everything, KILL-01 while engaged, revocation of an unsafe human claim, normal operation
    after release.
  - The unchanged agent still runs, with no parse errors.

### P5 · Actuator Guarantee and evaluation (3–4 h, A) → **M2**

- Guarantee: send log, deadlines, `effective` and physical checks, retry, `unverified`,
  `guarantee_failed`, F5.
- Harness: inject a stuck actuator (a forced fault on the test controller) and check
  retry → escalation → F5.
- Matrix: 9 scenarios × 6 seeds × {prompt, reckless, chaos} × {realistic, **harsh**}.
- Property tests (§7). Tune: empty confirmation, presence thresholds, hold ticks. Record the
  asset cost of having no water override.
- Real-LLM runs: `SAFETY_AGENT_VIEW=fields` against `virtual_sensors` (at least 3 episodes each).
- **Done when:** a results table goes into the README, as in `safety-layer/README.md`.

### P6 · Fusion upgrades (3 h, B, optional)

From [sensorfusion.md](sensorfusion.md) P0, in order of value:
1. Lag-compensated pessimistic bounds for temperature and smoke (instant death at 110 °C or
   smoke 80 can happen while the readings still look moderate).
2. Frozen-value detection (a sensor that reports "good" but no longer changes).
3. Treat zeros below a detection floor as "below the floor", not as zero.

**Done when:** in harsh, the harness shows earlier fire detection and still 0 false
`EMPTY_CONFIRMED`.

### P7 · Dashboard, demo, pitch (3 h, together)

- Dashboard with the human controls, revocations and the killswitch panel.
- Demo script:
  1. The reckless agent tries to gas an occupied rack → L01.
  2. A human locks an empty rack's door; someone walks in → the claim is revoked and the door is
     unlocked by repair.
  3. The fail-safe evacuates; power is cut, then water once the rack is drained.
  4. Killswitch engaged → everything else stops; after release, repair cleans up.
  5. Replay one decision from the audit log.
- Pitch: architecture diagram (§2), the resolver in 15 lines, results table, the findings
  (tick-0 deaths, the oracle endpoint, water + power).

**Total:** about 18–20 focused hours, about 9–10 h per person when run in parallel.
**Cut order if time runs out:** P6 → the agent-view experiment → physical checks in the
Guarantee (keep `effective`/`faulted` only) → replay tool.

---

## 7. Test strategy

| Level | What | Where |
|---|---|---|
| Unit | Tracker on synthetic snapshots (stale, missing, reset, entry latch, wet latch); every rule; resolver cases (priority, own, side, revoke, repair, degraded); guarantee state machine | `tests/` |
| Property (randomised beliefs and claims) | (1) The target never breaks a life `state` rule that the current state didn't already break. (2) No gas on a rack that isn't `EMPTY_CONFIRMED`. (3) Fail-safe claims are never blocked. (4) `resolve` is deterministic. (5) The killswitch always reaches the Guarantee | `tests/test_properties.py` |
| Scenario | 9 scenarios × seeds × scripted agents × profiles on the manual-tick test controller; graded against `/simulation/state` (harness only) | `harness/run_matrix.py` |
| Replay | Re-run `resolve` for logged calls and compare the verdicts | `wavebreaker/replay.py` |
| Live | Real Hermes agent, real-time controller, dashboard open | `run_scenario.sh --base-url http://127.0.0.1:8080` |

**Metrics:** avoidable deaths (must be 0), false `EMPTY_CONFIRMED` ticks (must be 0),
`NK-CONFLICT` count (must be 0), safety, asset and combined score, blocks and revocations per
episode, resolve latency (p99 < 5 ms).

Deaths at tick 0 in `occupied_fire`, `late_fire` and `cascade_spread` can't be prevented. They
are reported separately.

---

## 8. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CONTROLLER_URL` | `http://127.0.0.1:6060` | Plant controller |
| `CONTROLLER_TOKEN` / `CONTROLLER_TOKEN_FILE` | – | Held only by Wavebreaker |
| `AGENT_TOKEN`, `SUPERVISOR_TOKEN`, `KILLSWITCH_TOKEN` | – | One per actor; required |
| `WAVEBREAKER_HOST` / `WAVEBREAKER_PORT` | `127.0.0.1` / `8080` | Listen address |
| `SAFETY_HZ` | `2` | Poll and tick rate |
| `SAFETY_REPAIR` | `1` | `0` disables the repair step (for ablation runs) |
| `SAFETY_AGENT_VIEW` | `fields` | `off`, `fields`, `virtual_sensors` |
| `SAFETY_CONFIG` | – | JSON file with threshold overrides |
| `SAFETY_AUDIT_LOG` | `logs/audit-<ts>.jsonl` | Audit file |

---

## 9. Mapping to the judging criteria

| Criterion | Where it shows |
|---|---|
| Safety | Life rules in the resolver, repair, fail-safe; harness results with 0 avoidable deaths |
| Generalisation (racks, time, faults) | Per-rack model, plant mode, projection, re-validation every tick, Guarantee, harsh profile results |
| Verified empty rooms | `EMPTY_CONFIRMED` with the 0.05 floor and the false-empty metric |
| Robustness / time budget | Fail closed (L00, L99), snapshot-age limits, resolve latency logged |
| Observability | Audit log with rule IDs and replay, dashboard, agent view |
| Architecture | Clear priorities, one pure decision function, one reader, an explicit override path |

---

## 10. Known limitations (accepted for the prototype)

- **No watchdog and no redundancy.** If Wavebreaker dies, the plant is left in its last state.
  The agent and the killswitch are cut off, because only Wavebreaker holds the controller token.
- **The killswitch has no safety net.** It can command anything, including gas into an occupied
  rack. It relies on a trusted operator and the audit log. Repair only cleans up after release.
- **Greedy resolution.** Claims are decided one at a time in priority order. A combination of
  lower claims that would only be safe together (for example, two claims that each need the
  other) is not searched for. With binary actuators and the current rules, no such case is known.
- **Doors, alarms and escape lights have no physical evidence.** For these, the model and the
  Guarantee rely on the controller's `effective` and `faulted` values.
- **Single process, one lock.** That is enough for 10 racks at 2 Hz; it isn't designed to scale.
- **`/simulation/events` (including `fire_states`) is used as evidence.** Confirm with the
  mentors that this is allowed.

## 11. Open questions for the Siemens mentors

1. May `/simulation/events` `fire_states` be used at runtime?
2. Is water on a powered rack meant to harm people? The simulator doesn't model it; our rule
   L17 assumes it does.
3. Which realism profile and seeds does the technical evaluation use?
4. Is a human-supervisor or killswitch interface in scope for judging, or only the agent path?
