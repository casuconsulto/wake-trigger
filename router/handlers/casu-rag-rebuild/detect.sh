#!/usr/bin/env bash
# casu-rag-rebuild poll detector (spool-router phase 2).
# repo git hooks never run on this vm (hatch-git
# core.hooksPath=/dev/null), so poll HEAD of casu + living-wiki;
# on change drop one event into $SPOOL_IN for the router to claim.
# baseline first run: record heads, no event. state advances only
# after the event file is written (atomic tmp+rename), so a crash
# re-detects instead of losing a commit; router dedupe on
# event_id=rag:<casu>:<wiki> makes re-detection safe.
# env from router: HANDLER_DIR SPOOL_IN STATE_DIR. standalone
# defaults match the installed layout.
set -euo pipefail
STATE_DIR="${STATE_DIR:-$HOME/hooks/handlers/casu-rag-rebuild/state}"
SPOOL_IN="${SPOOL_IN:-$HOME/hooks/spool/casu-rag-rebuild/in}"
CASU_REPO="${CASU_REPO:-$HOME/workspace/casu}"
WIKI_REPO="${WIKI_REPO:-$HOME/workspace/living-wiki}"
mkdir -p "$STATE_DIR" "$SPOOL_IN"

casu_head="$(git -C "$CASU_REPO" rev-parse HEAD 2>/dev/null || echo unknown)"
wiki_head="$(git -C "$WIKI_REPO" rev-parse HEAD 2>/dev/null || echo unknown)"
if [ "$casu_head" = "unknown" ] && [ "$wiki_head" = "unknown" ]; then
  echo "both repos unreadable" >&2
  exit 1
fi
current="casu=$casu_head wiki=$wiki_head"
state_file="$STATE_DIR/heads.txt"
previous=""
[ -f "$state_file" ] && previous="$(cat "$state_file")"

if [ -z "$previous" ]; then
  printf '%s' "$current" > "$state_file"
  exit 0
fi
[ "$current" = "$previous" ] && exit 0

ts="$(date +%s)"
id="rag-rebuild-$ts-$$"
event_id="rag:$casu_head:$wiki_head"
tmp="$SPOOL_IN/.$id.tmp"
jq -n --arg id "$id" --arg event_id "$event_id" --argjson ts "$ts" \
  --arg from "$previous" --arg to "$current" \
  --arg casu_head "$casu_head" --arg wiki_head "$wiki_head" \
  '{id:$id, event_id:$event_id, kind:"rag_rebuild_due", ts:$ts,
    source:"casu-rag-rebuild/detect.sh",
    payload:{from:$from, to:$to, casu_head:$casu_head,
             wiki_head:$wiki_head}}' > "$tmp"
mv "$tmp" "$SPOOL_IN/$id.json"
printf '%s' "$current" > "$state_file"
exit 0
