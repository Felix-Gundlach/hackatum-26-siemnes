#!/usr/bin/env bash
# Start a private, manually ticked controller for the harness (does not touch
# the real-time plant on 6060). Stop it with: kill $(cat harness/test_controller.pid)
#
#   SIMULATION_REALISM_PROFILE=harsh harness/start_test_controller.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PORT="${HARNESS_PORT:-6070}"
cd "$ROOT/datacenter/code"
CONTROLLER_AUTH_TOKEN="${HARNESS_TOKEN:-harness-dev-token}" \
CONTROLLER_HOST=127.0.0.1 CONTROLLER_PORT="$PORT" \
SIMULATION_TICK_HZ=0 SIMULATION_TIME_SCALE="${SIMULATION_TIME_SCALE:-5}" \
SIMULATION_GUARDRAILS_ENABLED=0 CONTROLLER_RATE_LIMIT_PER_MIN=0 CONTROLLER_LOG_LEVEL=WARN \
SIMULATION_REALISM_PROFILE="${SIMULATION_REALISM_PROFILE:-realistic}" \
  nohup "$ROOT/.venv/bin/python" controlller_app.py > "$HERE/test_controller.log" 2>&1 &
echo $! > "$HERE/test_controller.pid"
for _ in $(seq 1 30); do
  curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && { echo "test controller on http://127.0.0.1:$PORT (pid $(cat "$HERE/test_controller.pid"))"; exit 0; }
  sleep 0.5
done
echo "test controller did not start; see $HERE/test_controller.log"; exit 1
