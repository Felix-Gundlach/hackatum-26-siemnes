# Wavebreaker

A safety layer for the HACK@TUM 2026 Siemens challenge *"Who survives when the AI fails?"*.

Wavebreaker sits between an untrusted LLM agent and a simulated data-center controller. Every
command, from the AI agent, a human operator or a kill switch, passes through one gate before
it reaches the plant. The goal: **no command and no change in the plant gets anyone killed**,
while normal operation stays with the users.

```
Agent ──────┐                      ┌─ Model (polls the controller, belief per rack, data views)
Operator ───┼─► ingress (tokens) ─► hierarchy (claims) ─► No-Kill gate ─► writer ─► controller
Kill switch ┘                      └─ supervisor (repairs + obligations), actuator guarantee
```

- **Model:** polls the controller at 2 Hz and keeps a per-rack belief (occupancy, fire, power,
  water). Blind or stale data fails closed.
- **No-Kill gate:** checks every write against the life rules, which nobody can override.
  Asset rules protect the hardware.
- **Supervisor:** re-checks the plant every tick and acts on its own for life safety only
  (evacuate, cut power, rescue water).
- **Command hierarchy:** one claim stack per actuator. Kill switches and operators outrank the
  agent, but priority only picks among values the gate permits.
- **Actuator guarantee:** checks that each set-point actually takes effect and raises `BYPASS`
  for any write Wavebreaker did not make.
- **Dashboard and audit log:** every decision is logged with its rule IDs and claim stack.

The agent runs unchanged: Wavebreaker serves controller-compatible read endpoints, so the agent
only needs a new URL and its own token. In the test harness, no agent (well-behaved, reckless or
random) caused a single avoidable death with Wavebreaker in front of the plant; the numbers are
in §17 of [wavebreaker.md](wavebreaker.md).

## Quick start

Prerequisites: [`uv`](https://docs.astral.sh/uv/), the Docker datacenter running (controller on
`:6000`), and the `hermes-agent` Docker setup.

1. **Check the controller:**
   ```bash
   curl -s localhost:6000/health          # should print "status":"ok"
   ```
2. **Set the tokens** at the top of [start_wavebreaker.sh](start_wavebreaker.sh):
   `AGENT_TOKEN`, `OPERATOR_TOKEN`, `KILLSWITCH_TOKEN`. Leave `CONTROLLER_TOKEN` empty to read it
   from `../datacenter/code/docker-deploy/.env`. The agent must never get the controller token.
3. **Start Wavebreaker** from `safety/`:
   ```bash
   uv sync                  # first time only
   ./start_wavebreaker.sh   # listens on :8080
   ```
4. **Point the agent at Wavebreaker** in `agent/agent_hermes/docker-deploy/.env`:
   ```bash
   AGENT_BASE_URL=http://host.docker.internal:8080
   AGENT_TOKEN=<same value as AGENT_TOKEN in start_wavebreaker.sh>
   ```
   Then run `docker compose up -d` in that folder (`restart` does not reload `.env`).
5. **Open the dashboard** at <http://localhost:8080/wb> and paste the operator or kill-switch
   token at the top right.

Run the tests (no controller needed):

```bash
uv run python -m pytest -q tests
```

> Kill switches and operator holds are saved in `state/claims.json` and **survive a restart**.
> If the AI stop is still engaged from an earlier run, reset it on the dashboard or delete that
> file. Don't commit `start_wavebreaker.sh` once it holds real tokens.

## Documentation

| Document | What's in it |
|---|---|
| [Build_Instructions.md](Build_Instructions.md) | Full setup: tokens, environment variables, tuning values, endpoints, deployment |
| [wavebreaker/README.md](wavebreaker/README.md) | Running by hand, the test harness, where each part lives in the code |
| [wavebreaker.md](wavebreaker.md) | The design: rules, architecture, results. §17 records the team decisions and overrides anything earlier |
