# Build Instructions

```bash
uv sync
CONTROLLER_URL=http://127.0.0.1:6000 uv run python proxy_example.py
```

## Agent (agent_hermes) via the proxy

The agent runs in Docker. Its config is in `agent/agent_hermes/docker-deploy/.env`:

```bash
AGENT_BASE_URL=http://host.docker.internal:8080   # the proxy; not 127.0.0.1 (that is the container itself)
AGENT_TOKEN=<AUTH_TOKEN from datacenter/code/docker-deploy/.env>
```

Start the proxy first, then (re)start the agent:

```bash
cd agent/agent_hermes/docker-deploy
docker compose up -d       # also applies .env changes (`docker compose restart` does not)
docker compose logs -f     # watch decisions
docker compose down        # stop
```

After changing agent code, rebuild: `docker compose up -d --build`.
