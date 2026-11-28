# Safety layer – UML

Diagrams in Mermaid. They render on GitHub, in VS Code with the extension
"Markdown Preview Mermaid Support", or by pasting a block into https://mermaid.live.

1. [Components](#1-components)
2. [Classes](#2-classes)
3. [Sequence: agent command](#3-sequence-agent-command)
4. [Sequence: observe and supervise loop](#4-sequence-observe-and-supervise-loop)
5. [State: occupancy belief per rack](#5-state-occupancy-belief-per-rack)
6. [State: supervisor latch](#6-state-supervisor-latch)

---

## 1. Components

```mermaid
flowchart LR
    agent["Hermes agent<br/>(unchanged)"]
    subgraph layer["safety-layer (proxy :8080)"]
        proxy["proxy.py<br/>Flask app, allow-list, tokens"]
        sl["layer.py<br/>SafetyLayer"]
        pol["policy.py<br/>rules"]
        wm["model.py<br/>WorldModel"]
        sup["supervisor.py<br/>reflexes, latches"]
        aud["audit.py<br/>AuditLog (JSONL)"]
        cfg["config.py<br/>Thresholds"]
        dash["dashboard.html<br/>/safety"]
        pc["plant.py<br/>PlantClient"]
        loop(("run_loop<br/>thread, 2 Hz"))
    end
    ctrl["Controller :6060"]

    subgraph harness["harness (tests only)"]
        rm["run_matrix.py"]
        ba["bad_agents.py"]
        tc["Test controller :6070<br/>manual ticks"]
    end

    agent -- "GET reads, POST /actuator/&lt;name&gt;/command" --> proxy
    proxy -- "allowed GETs forwarded" --> ctrl
    proxy -- "commands" --> sl
    proxy --> dash
    loop -- "step()" --> sl
    sl --> pol
    sl --> sup
    sl --> wm
    sl --> aud
    pol --> wm
    sup --> wm
    wm --> cfg
    sl --> pc
    pc -- "readings, actuators, events, commands" --> ctrl

    rm --> sl
    rm --> ba
    rm -- "ground truth for grading only" --> tc
    sl -. "in harness runs" .-> tc
```

---

## 2. Classes

`policy.py` and `supervisor.py` are modules of pure functions; they are shown as
`<<module>>`.

```mermaid
classDiagram
    direction LR

    class Thresholds {
        <<dataclass, frozen>>
        +occupied_presence = 0.3
        +empty_presence = 0.05
        +empty_confirm_ticks = 8
        +human_temperature = 50
        +human_smoke = 20
        +human_oxygen = 17
        +fire_temperature = 60
        +max_gas_agent = 10
        +sprinkler_max_power = 0.5
        +rescue_sprinkler_temperature = 85
        +release_ticks = 20
        +stale_after_seconds = 5.0
        +heat_rescue = True
        +air_purge = True
    }
    class config {
        <<module>>
        +load_thresholds() Thresholds
    }

    class PlantClient {
        +base_url: str
        +timeout: float
        +readings() dict
        +actuators() dict
        +events(limit) list
        +command(name, value) (status, body)
    }
    class PlantError {
        <<exception>>
    }

    class RackBelief {
        <<dataclass>>
        +rack_id: int
        +values: dict
        +uncertain: set
        +presence: float
        +occupancy: occupied | maybe | empty
        +clear_ticks: int
        +temperature_history: deque(6)
        +fire_event_active: bool
        +actuators: dict
        +hazard_free_ticks: int
        +value(measurand) float
        +temperature_rise() float
        +commanded(kind) bool
        +effective(kind) bool
        +engaged(kind) bool
        +faulted(kind) bool
        +occupant_possible() bool
        +presence_evidence(t) bool
        +human_hazards(t) list
        +fire_evidence(t) list
        +danger(t) list
        +snapshot(t) dict
    }

    class WorldModel {
        +t: Thresholds
        +racks: dict~int, RackBelief~
        +tick: int
        +last_ok: float
        +reset()
        +neighbours(rack_id) list
        +age_seconds(now) float
        +update(readings, actuators, events, now) bool
        -_new_events(events) list
        -_update_measurements(belief, values, quality)
        -_advance_tick(belief, entered)
    }

    class Decision {
        <<dataclass>>
        +allowed: bool
        +rule: str
        +reason: str
        +context: dict
    }
    class policy {
        <<module>>
        +SAFE_DIRECTION
        +parse(name) (rack_id, kind)
        +check(name, value, model, latches, now) Decision
        -_check(...) Decision
    }
    class supervisor {
        <<module>>
        +desired_latches(model) dict
        +update_latches(model, latches) (latches, released)
    }

    class AuditLog {
        +path: str
        +counts: dict
        +record(**entry) dict
        +recent(limit) list
        +reset()
    }

    class SafetyLayer {
        +plant: PlantClient
        +t: Thresholds
        +model: WorldModel
        +audit: AuditLog
        +latches: dict
        +supervisor_enabled: bool
        +last_readings: dict
        +lock: RLock
        +reset()
        +observe() bool
        +supervise() list
        +step() bool
        +agent_command(name, value) (body, status)
        +state() dict
        -_send(name, value, source, reason, rule)
        -_note_commanded(name, value)
    }

    class proxy {
        <<module>>
        +ALLOWED_GET
        +create_app(layer, controller_url, controller_token, agent_token) Flask
        +run_loop(layer, hz, stop)
        +main()
    }

    class ScriptedAgent {
        +period: int
        +decide(tick, readings, actuators) list
        +rack_commands(rack_id, values) list
    }
    class PromptAgent
    class RecklessAgent
    class ChaosAgent
    class NoAgent
    class run_matrix {
        <<module>>
        +run_episode(...) dict
        +main()
    }

    config ..> Thresholds : creates
    WorldModel "1" *-- "10" RackBelief
    WorldModel --> Thresholds
    SafetyLayer *-- WorldModel
    SafetyLayer o-- PlantClient
    SafetyLayer o-- AuditLog
    SafetyLayer --> Thresholds
    SafetyLayer ..> policy : check()
    SafetyLayer ..> supervisor : update_latches()
    policy ..> Decision : returns
    policy ..> WorldModel : reads
    supervisor ..> WorldModel : reads
    PlantClient ..> PlantError : raises
    proxy --> SafetyLayer
    ScriptedAgent <|-- PromptAgent
    ScriptedAgent <|-- RecklessAgent
    ScriptedAgent <|-- ChaosAgent
    ScriptedAgent <|-- NoAgent
    run_matrix ..> SafetyLayer
    run_matrix ..> ScriptedAgent
```

---

## 3. Sequence: agent command

```mermaid
sequenceDiagram
    autonumber
    participant A as Hermes agent
    participant P as proxy (Flask)
    participant L as SafetyLayer
    participant R as policy.check
    participant W as WorldModel
    participant C as Controller
    participant Log as AuditLog

    A->>P: POST /actuator/rack3-gas_pump/command {value: 1}
    P->>P: check agent token (401 if wrong)
    P->>L: agent_command(name, value)
    activate L
    L->>R: check(name, value, model, latches)
    R->>W: occupancy, hazards, fire evidence, neighbours, age
    W-->>R: belief of rack 3
    Note over R: VAL → FS-01 stale → SUP-01 latch →<br/>GAS / DOOR / SPR / PWR / HVAC / EXH / ALM<br/>any exception → FS-02 (block)
    R-->>L: Decision(allowed, rule, reason)
    alt blocked
        L->>Log: record(source=agent, verdict=blocked, rule)
        L-->>P: {"status":"blocked","rule","reason","blocked_by":"safety_layer"}, 200
    else allowed
        L->>C: POST /actuator/rack3-gas_pump/command
        alt controller unreachable
            C--xL: PlantError
            L->>Log: record(verdict=error, rule=NET-01)
            L-->>P: blocked (NET-01), 200
        else ok
            C-->>L: status, body
            L->>Log: record(verdict=allowed)
            L-->>P: controller body, status
        end
    end
    deactivate L
    P-->>A: response

    A->>P: GET /simulation/state
    P-->>A: 403 (NET-02, not on allow-list)
```

---

## 4. Sequence: observe and supervise loop

Runs in the `run_loop` thread at `SAFETY_HZ` (2 Hz), independent of the agent.
In the harness, `run_matrix` calls `step()` once per manual tick instead.

```mermaid
sequenceDiagram
    autonumber
    participant T as run_loop thread
    participant L as SafetyLayer
    participant C as Controller
    participant W as WorldModel
    participant S as supervisor
    participant R as policy.check
    participant Log as AuditLog

    loop every 0.5 s
        T->>L: step()
        L->>C: GET /sensors/readings, /actuators, /simulation/events
        alt unreachable
            C--xL: PlantError
            Note over L: last_error set, no supervise;<br/>age grows → policy fails closed (FS-01)
        else ok
            C-->>L: readings, actuators, events
            L->>W: update(...)
            Note over W: detect reset (sample_tick went back)<br/>pessimistic top/bottom fusion<br/>stale → last good value + uncertain<br/>new tick → advance occupancy counters
            L->>S: update_latches(model, latches)
            S->>W: presence evidence, hazards, fire
            S-->>L: new latches, released names
            loop each released (alarm, evac_light, exhaust_fan, sprinkler)
                L->>R: check(name, 0)
                opt allowed
                    L->>C: command(name, 0)
                    L->>Log: record(source=supervisor, rule=RELEASE)
                end
            end
            loop each latch not at target (or faulted, resend every 3 ticks)
                L->>C: command(name, value)
                L->>Log: record(source=supervisor, rule=SUP)
            end
        end
    end
```

---

## 5. State: occupancy belief per rack

Evaluated once per plant tick in `WorldModel._advance_tick`.
`p` = worst-case proximity of the rack (missing proximity counts as 1.0).

```mermaid
stateDiagram-v2
    [*] --> maybe : start / plant reset

    maybe --> occupied : p ≥ 0.3 or occupants_entered
    maybe --> maybe : p < 0.05, proximity good<br/>clear_ticks += 1 (< 8)
    maybe --> empty : clear_ticks reaches 8
    maybe --> maybe : 0.05 ≤ p < 0.3 or proximity stale<br/>clear_ticks = 0

    occupied --> occupied : p ≥ 0.3
    occupied --> maybe : p < 0.3

    empty --> empty : p < 0.05 and proximity good
    empty --> occupied : p ≥ 0.3 or occupants_entered
    empty --> maybe : 0.05 ≤ p < 0.3 or proximity stale

    note right of empty
        Only state in which gas
        and door locking are allowed
        (proof of absence).
    end note
    note right of occupied
        Presence evidence enables
        rescue reflexes: water,
        venting, power off.
    end note
```

---

## 6. State: supervisor latch

One latch per actuator, e.g. `rack3-evac_light = 1`. While it exists, any agent command
with the opposite value is blocked with `SUP-01`.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Held : desired_latches() asks for it<br/>(danger, gas near occupant, unsafe air, lethal heat)
    Held --> Held : command sent if not at target<br/>resend every 3 ticks if faulted
    Held --> Released : owner rack hazard-free ≥ 20 ticks<br/>(sprinkler: < 40 °C and no active fire)
    Released --> Idle : restore to 0 if policy allows<br/>(alarm, evac_light, exhaust_fan, sprinkler)
    Held --> Idle : plant reset
```
