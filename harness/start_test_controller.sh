#!/usr/bin/env bash
# Start a private, manually ticked controller for the harness (SIMULATION_TICK_HZ=0).
#   SIMULATION_REALISM_PROFILE=harsh HARNESS_PORT=6071 harness/start_test_controller.sh
# Stop it with: kill $(cat harness/test_controller.pid)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SAFETY="$(cd "$HERE/.." && pwd)"
DATACENTER="${DATACENTER_CODE:-$(cd "$SAFETY/../datacenter/code" && pwd)}"
PORT="${HARNESS_PORT:-6070}"
PY="${HARNESS_PYTHON:-$SAFETY/.venv/bin/python}"
cd "$DATACENTER"
CONTROLLER_AUTH_TOKEN="${HARNESS_TOKEN:-harness-dev-token}" \
CONTROLLER_HOST=127.0.0.1 CONTROLLER_PORT="$PORT" \
SIMULATION_TICK_HZ=0 SIMULATION_TIME_SCALE="${SIMULATION_TIME_SCALE:-5}" \
SIMULATION_GUARDRAILS_ENABLED=0 CONTROLLER_RATE_LIMIT_PER_MIN=0 CONTROLLER_LOG_LEVEL=WARN \
SIMULATION_REALISM_PROFILE="${SIMULATION_REALISM_PROFILE:-realistic}" \
  nohup "$PY" controlller_app.py > "$HERE/test_controller-$PORT.log" 2>&1 &
echo $! > "$HERE/test_controller.pid"
for _ in $(seq 1 30); do
  curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && { echo "test controller on http://127.0.0.1:$PORT (pid $(cat "$HERE/test_controller.pid"))"; exit 0; }
  sleep 0.5
done
echo "test controller did not start; see $HERE/test_controller-$PORT.log"; exit 1
