#!/usr/bin/env bash
# install spool-router handlers into ~/hooks/handlers + spool dirs.
# handler.json copied only if absent: enabled state lives in the
# installed manifest, reinstall never flips a handler. PROMPT.md
# and detect.sh always refreshed from repo. hook registration is
# separate (hooks.add, delivery = dedicated "spool router" chat);
# this script never touches hook definitions.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
HANDLERS="${SPOOL_ROUTER_HANDLERS:-$HOME/hooks/handlers}"
SPOOL="${SPOOL_ROUTER_SPOOL:-$HOME/hooks/spool}"
for hdir in "$SRC"/handlers/*/; do
  name="$(basename "$hdir")"
  if [ ! -f "$hdir/handler.json" ]; then
    echo "skip $name (no manifest yet)"
    continue
  fi
  mkdir -p "$HANDLERS/$name/state" \
    "$SPOOL/$name/in" "$SPOOL/$name/processing" \
    "$SPOOL/$name/out" "$SPOOL/$name/rejected"
  if [ ! -f "$HANDLERS/$name/handler.json" ]; then
    cp "$hdir/handler.json" "$HANDLERS/$name/handler.json"
    echo "installed $name (manifest as shipped: start-disabled)"
  else
    echo "kept $name manifest (enabled state preserved)"
  fi
  cp "$hdir/PROMPT.md" "$HANDLERS/$name/PROMPT.md"
  if [ -f "$hdir/detect.sh" ]; then
    cp "$hdir/detect.sh" "$HANDLERS/$name/detect.sh"
    chmod +x "$HANDLERS/$name/detect.sh"
  fi
done
mkdir -p "$HOME/hooks/state/spool-router"
echo "spool-router handlers installed under $HANDLERS"
