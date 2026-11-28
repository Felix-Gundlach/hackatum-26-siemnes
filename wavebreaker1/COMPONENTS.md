# Wavebreaker – components

The component diagram of the first design (screenshot `../Screenshot 2026-11-28 at 15.40.04.png`),
updated to what is implemented. Renders in VS Code with "Markdown Preview Mermaid Support" or at
https://mermaid.live.

A simplified version for slides (dark and light, SVG and PNG) is in [diagrams/](diagrams/);
`python3 diagrams/make_slide_diagram.py` redraws it.

```mermaid
flowchart LR
    Agent["«component»<br/><b>Agent</b>"]
    Human["«component»<br/><b>Human Supervisor</b>"]
    Kill["«component»<br/><b>Killswitch</b>"]
    Plant["«component»<br/><b>Plant Controller</b>"]

    subgraph WB["«subsystem» Project: Wavebreaker"]
        API["«component»<br/><b>API + Agent View</b>"]
        Obs["«component»<br/><b>Observer</b>"]
        Model["«component»<br/><b>Model</b><br/>Tracker → Belief"]
        FS["«component»<br/><b>Fail-safe</b>"]
        subgraph STORE["«component» Claim Store"]
            Held["<b>Held claims</b><br/>human + fail-safe"]
            Pend["<b>Pending requests</b><br/>agent gas / water + preconditions"]
        end
        subgraph RES["«component» Resolver"]
            Hier["<b>Command Hierarchy</b><br/>fail-safe › human › agent"]
            NoKill["<b>no-kill protocol</b><br/>rules L / A / V + repair"]
        end
        Rec["«component»<br/><b>Reconciler</b>"]
        AG["«component»<br/><b>Actuator Guarantee</b>"]
        KS["«component»<br/><b>Killswitch Control</b>"]
        Audit["«component»<br/><b>Audit Log + Replay</b><br/>Dashboard"]
    end

    Agent -. "command" .-> API
    API -. "answer + safety fields" .-> Agent
    Human -. "hold / release" .-> API
    Kill -. "engage / direct command" .-> API

    Plant -. "readings, actuators, events" .-> Obs
    Obs -. "one snapshot per tick" .-> Model
    AG -. "unverified actuators" .-> Model
    Model -. "belief" .-> FS
    Model -. "belief" .-> NoKill

    FS -. "priority-2 claims" .-> Held
    API -. "human claim" .-> Held
    API -. "refused gas / water" .-> Pend
    Held -. "held claims" .-> Hier
    Pend -. "pending claims" .-> Hier
    API -. "agent claim (one-shot)" .-> Hier
    Hier -. "candidates in priority order" .-> NoKill
    NoKill -. "verdicts" .-> API
    NoKill -. "target state" .-> Rec
    Rec -. "differences only" .-> AG
    AG -. "commands" .-> Plant

    API -. "engage" .-> KS
    KS -. "bypass" .-> AG
    NoKill -. "every decision" .-> Audit
```

## What changed against the first diagram

| First diagram | Now | Why |
|---|---|---|
| no-kill protocol → Command Hierarchy | One **Resolver**: the hierarchy orders the claims first, then the no-kill rules check each one | Hierarchy before no-kill (team decision); one pure function is easy to test and replay |
| Model reads the plant | **Observer** is the only reader; the Model only interprets | One reader, so all parts see the same snapshot |
| Killswitch into the subsystem | Killswitch **bypasses** fail-safe, resolver and pending requests and sends directly through the Actuator Guarantee | The human must be able to override the layer itself |
| Actuator Guarantee → no-kill protocol | Actuator Guarantee → **Model** | An actuator that did not respond counts as "not on"; the model raises the egress-failure danger (F5) |
| Model → Agent | Agent answers come from the **API + Agent View** (verdict + safety fields from the model) | The agent sees why it was blocked and what it may do instead |
| – | New: **Claim Store** (held claims and pending requests), **Reconciler**, **Audit Log + Replay** | Held claims, waiting suppression, sending only differences, explainability |

## What each part does

**External actors**

All actors use the same API. Their role and priority come from their token, as listed in
`actors.yaml`; never from the request.

- **Agent:** the untrusted LLM operator. It sends one actuator command at a time and gets each
  answer with extra safety fields. Always ranks below every supervisor (default priority 0).
- **Human Supervisor:** holds an actuator at a value until they release it (default priority 10).
  Several supervisors can have different priorities; a higher one can take over or release a
  lower one's hold. Wavebreaker revokes a hold that would break a life rule.
- **Killswitch:** the emergency stop for the layer itself. Once engaged, Wavebreaker makes no decisions
  and only passes on the human's direct commands or a preset (for example "all safe").
- **Plant Controller:** the data-center simulator: 10 racks, sensors, 80 actuators.

**Inside Wavebreaker**

- **API + Agent View** (`api.py`, `agent_view.py`, `actors.py`): the single entry point on port 8080, one
  interface for every actor.
  - **Authentication:** looks the token up in the actor list (`actors.yaml`) to find the name,
    role and priority. The list is checked at startup: agents below supervisors, nothing up to
    the fail-safe, the killswitch without a priority, unique tokens.
  - **Commands:** `POST /safety/command` (or the controller-compatible `/actuator/<name>/command`)
    means a one-shot request for an agent, a held claim for a supervisor and a direct command for
    an engaged killswitch. `/safety/release` and `/safety/killswitch` cover the rest.
  - **Reads:** forwarded with safety fields added, such as rack mode, occupancy, what is blocked
    now and safe alternatives.
  - **Answers:** verdicts become "applied", or "blocked" with rule, reason and the holding actor,
    plus `pending` if the request was kept.
- **Observer** (`observer.py`): the only component that reads the controller: sensors,
  actuators and events, once per tick, as one snapshot. It never uses the simulator's hidden
  truth (`/simulation/state`, `/evaluation`).
- **Model** (`model/`): turns the snapshot into a belief per rack:
  - **Occupancy:** "empty" only after 8 clean samples (proof of absence).
  - **Atmosphere and fire:** the worst value of top and bottom, projected a few ticks ahead.
  - **Power and water:** whether the rack is energised or wet, how long the breaker has been open,
    and whether the power failed to drain.
  - **Danger list and rack mode.**

  `RackView` combines this belief with a candidate actuator state, so the rules can ask "what if".
- **Fail-safe** (`failsafe.py`): life-saving reflexes that need no request, issued as
  priority-2 claims every tick:
  - **F1:** alarm, escape light and doors open around danger.
  - **F3:** exhaust on and gas off around people in bad air; released once the rack is proven empty.
  - **F4:** power cut, then water, for people in a burning rack. Water waits for the power to drain;
    if the breaker can't drain it, the water starts anyway (`water_on_live=adaptive`).
  - **F5:** wider alarm when an egress actuator fails.

  Reflexes are held until the rack has been safe for a while. They then step back with soft
  release claims. These include ending a water burst: once the fire is out, the sprinkler closes
  after 10 ticks, but never while someone may be in a rack that is still warm.
- **Claim Store** (`claims.py` for the data, `intents.py` for the pending policy): everything the
  resolver has to keep deciding on, tick after tick.
  - **Held claims:** the human's holds and the fail-safe's reflexes. They stay until they are
    released or revoked.
  - **Pending requests:** when the agent's gas or water is refused for a reason that will clear by
    itself (not confirmed empty *yet*, alarm not yet effective, power still on), the request is kept
    for 30 ticks. Its safe preconditions are added next to it: exhaust off, alarm and escape light
    on and door open for gas, power cut for water. The request is carried out once every rule agrees.
    It is dropped when it expires, when the fire is out, or when the agent contradicts it.
    `intents.py` decides which refusals are worth waiting for. It is kept apart from the data
    because it depends on the rule IDs.

  Other agent commands are never stored. They are judged once, so a refused command cannot take
  effect later by accident; only the pending requests wait, on purpose.
- **Resolver** (`resolver.py`, `rules.py`): one pure function from claims, belief and current
  state to a target state plus a verdict per claim.
  - **Command Hierarchy:** orders the claims. The fail-safe comes before the human, who comes before
    the agent; within a level, the older claim comes first.
  - **no-kill protocol:** checks each claim against the rules for that state:
    - **Life rules (L)**, for example no gas unless the rack is confirmed empty, no locked doors with
      people inside, and no water on a powered rack. How strictly that last rule applies is set by
      `water_on_live`. Nobody can override a life rule except the killswitch.
    - **Asset rules (A)**, for example no water or gas without fire evidence.
    - **Availability rules (V)**, for example no power cut on a normal rack.

    Asset and availability rules bind only the agent and the human. A claim is accepted only if it
    breaks no rule and creates no new violation on its rack.
  - **Repair:** fixes situations that were legal before and are not any more. Example: gas is
    discharging and someone walks in, so the gas is switched off.
  - **Degraded mode (L00):** while the layer is blind, only safe-direction commands are allowed.
- **Reconciler** (`reconciler.py`): compares the target state with what is commanded now and
  sends only the differences.
- **Actuator Guarantee** (`guarantee.py`): sends each command, then checks in the next snapshots
  that the actuator really responded. It retries, and if the actuator still fails it marks it
  unverified, which the model treats as "not on" and which can trigger F5.
- **Killswitch Control** (`killswitch.py`): records engage and release, clears pending requests,
  and sends presets or direct commands straight to the Actuator Guarantee, past every other part.
- **Audit Log + Replay + Dashboard** (`audit.py`, `replay.py`, `dashboard.html`): every
  request, decision, send, check and pending event goes to a JSONL log. `replay` re-runs each
  logged decision and confirms it comes out the same. The dashboard on `/safety` shows racks, held
  claims, pending requests, verdicts and conflicts live.
- **Core** (`core.py`, not drawn): wires the parts together under one lock. Each tick runs observe →
  check sends → belief → fail-safe → resolve → reconcile. An agent command runs claim → resolve →
  answer → reconcile.
