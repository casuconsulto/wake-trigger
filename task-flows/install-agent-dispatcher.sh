#!/usr/bin/env bash
# install/ensure vm agent dispatcher. systemd user unit where a
# user bus exists; detached process with pidfile where it does
# not (current vm: no user bus). idempotent --ensure: start if
# not running, report state either way. token never in repo:
# ~/.config/task-flows/token mode 600, url in env file mode 600.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
STATE="$HOME/.local/state/task-flows"
mkdir -p "$HOME/.config/task-flows" "$STATE"
ENV_FILE="$HOME/.config/task-flows/agent-dispatcher.env"
if [ ! -f "$ENV_FILE" ]; then
  printf 'TASK_FLOWS_URL=https://api.casuconsulto.click/task-flows\nTASK_FLOWS_AGENT_CAPS=agent,muse-data\n' > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR"
cp "$HERE/systemd/task-flows-agent-dispatcher.service" \
   "$UNIT_DIR/task-flows-agent-dispatcher.service" 2>/dev/null || true
if systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now task-flows-agent-dispatcher.service
  echo "agent dispatcher active (systemd user)"
  exit 0
fi
PID_FILE="$STATE/agent-dispatcher.pid"
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "agent dispatcher running detached pid $(cat "$PID_FILE")"
  exit 0
fi
set -a; . "$ENV_FILE"; set +a
nohup /opt/hatch-image/bin/bun "$HERE/agent.mjs" \
  >> "$STATE/agent-dispatcher.log" 2>&1 &
echo $! > "$PID_FILE"
echo "agent dispatcher started detached pid $! (no systemd user bus)"
