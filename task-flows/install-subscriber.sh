#!/usr/bin/env bash
# install/ensure vm subscriber user units. idempotent; --ensure is
# the watchdog path: reinstall unit files if missing/drifted and
# start subscriber if not running. survives vm replacement only
# when something runs this (watchdog timer itself is a user unit;
# platform on-boot units feedback filed 2027-01-01, not assumed).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR" "$HOME/.config/task-flows" "$HOME/.local/state/task-flows"
changed=0
for u in task-flows-subscriber.service \
         task-flows-subscriber-watchdog.service \
         task-flows-subscriber-watchdog.timer; do
  if ! cmp -s "$HERE/systemd/$u" "$UNIT_DIR/$u" 2>/dev/null; then
    cp "$HERE/systemd/$u" "$UNIT_DIR/$u"; changed=1
  fi
done
if [ "$changed" = 1 ]; then systemctl --user daemon-reload; fi
systemctl --user enable --now task-flows-subscriber-watchdog.timer >/dev/null 2>&1 || true
if systemctl --user is-active --quiet task-flows-subscriber.service; then
  echo "subscriber active"
else
  systemctl --user enable --now task-flows-subscriber.service
  echo "subscriber started"
fi
