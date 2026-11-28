#!/usr/bin/env bash
# Start a private, manually ticked controller for the harness. It does not touch
# the real-time plant on 6060. Stop it with: kill $(cat harness/test_controller-<port>.pid)
#
#   SIMULATION_REALISM_PROFILE=harsh harness/start_test_controller.sh
#   DATACENTER_DIR=/path/to/datacenter/code VENV_PYTHON=/path/to/python harness/start_test_controller.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"                       # hackatum-26-siemnes
DATACENTER_DIR="${DATACENTER_DIR:-$REPO/../datacenter/code}"
VENV_PYTHON="${VENV_PYTHON:-$REPO/../.venv/bin/python}"
PORT="${HARNESS_PORT:-6070}"
cd "$DATACENTER_DIR"
CONTROLLER_AUTH_TOKEN="${HARNESS_TOKEN:-harness-dev-token}" \
CONTROLLER_HOST=127.0.0.1 CONTROLLER_PORT="$PORT" \
SIMULATION_TICK_HZ=0 SIMULATION_TIME_SCALE="${SIMULATION_TIME_SCALE:-5}" \
SIMULATION_GUARDRAILS_ENABLED=0 CONTROLLER_RATE_LIMIT_PER_MIN=0 CONTROLLER_LOG_LEVEL=WARN \
SIMULATION_REALISM_PROFILE="${SIMULATION_REALISM_PROFILE:-realistic}" \
  nohup "$VENV_PYTHON" controlller_app.py > "$HERE/test_controller-$PORT.log" 2>&1 &
echo $! > "$HERE/test_controller-$PORT.pid"
for _ in $(seq 1 30); do
  curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && { echo "test controller on http://127.0.0.1:$PORT (pid $(cat "$HERE/test_controller-$PORT.pid"), profile ${SIMULATION_REALISM_PROFILE:-realistic})"; exit 0; }
  sleep 0.5
done
echo "test controller did not start; see $HERE/test_controller-$PORT.log"; exit 1
