#!/usr/bin/env bash
# Start Wavebreaker with uv. Edit the values below as needed.
#
# CAUTION: once you paste real tokens here, do not commit this file.
#
# Empty CONTROLLER_TOKEN -> read AUTH_TOKEN from the Docker datacenter's .env.
# Empty AGENT/OPERATOR/KILLSWITCH token -> a random one is generated and printed.

# ---- edit here --------------------------------------------------------------
CONTROLLER_URL="http://127.0.0.1:6000"
CONTROLLER_TOKEN="" # if empty, it looks for it in "../datacenter/code/docker-deploy/.env"
AGENT_TOKEN="Agent_Token"               # must match AGENT_TOKEN in agent/agent_hermes/docker-deploy/.env
OPERATOR_TOKEN="Op_Token"
KILLSWITCH_TOKEN="Kill_Token"

WB_HOST="0.0.0.0"            # 0.0.0.0 so the agent container can reach it via host.docker.internal
WB_PORT="8080"
WB_STATE_DIR="state"
WB_PUBLIC_DASHBOARD="0"      # 1 = dashboard readable without a token (demo only)
# -----------------------------------------------------------------------------

set -euo pipefail
cd "$(dirname "$0")"

DOCKER_ENV="../datacenter/code/docker-deploy/.env"
if [[ -z "$CONTROLLER_TOKEN" ]]; then
    if [[ -f "$DOCKER_ENV" ]]; then
        CONTROLLER_TOKEN=$(grep -E '^AUTH_TOKEN=' "$DOCKER_ENV" | head -n1 | cut -d= -f2- | tr -d '"'"'"'\r')
    fi
    [[ -n "$CONTROLLER_TOKEN" ]] || { echo "CONTROLLER_TOKEN is empty and not found in $DOCKER_ENV" >&2; exit 1; }
fi

gen() { openssl rand -hex 16 2>/dev/null || head -c16 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
generated=0
for name in AGENT_TOKEN OPERATOR_TOKEN KILLSWITCH_TOKEN; do
    if [[ -z "${!name}" ]]; then
        printf -v "$name" '%s' "$(gen)"
        echo "generated $name=${!name}"
        generated=1
    fi
done
if [[ "$generated" == 1 ]]; then
    echo "(generated tokens change on every start; paste them above to keep them)"
fi

if [[ "$AGENT_TOKEN" == "$CONTROLLER_TOKEN" ]]; then
    echo "AGENT_TOKEN equals the controller token; give the agent its own token" >&2
    exit 1
fi

export CONTROLLER_URL CONTROLLER_TOKEN AGENT_TOKEN OPERATOR_TOKEN KILLSWITCH_TOKEN
export WB_HOST WB_PORT WB_STATE_DIR WB_PUBLIC_DASHBOARD
unset CONTROLLER_TOKEN_FILE WB_SOURCES_FILE   # this script uses the token variables above

echo "Wavebreaker -> $CONTROLLER_URL, dashboard http://localhost:$WB_PORT/wb"
exec uv run python -m wavebreaker
