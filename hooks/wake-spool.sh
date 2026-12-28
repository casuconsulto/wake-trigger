#!/usr/bin/env bash
# wake-spool.sh — hook poll script for wake-trigger.
#
# detects work for the worker: chain turns waiting on needs (or
# failed by cap/deadline) found by chain-scan, and signed events in
# ~/hooks/spool/<handler>/in/. claims a job by moving it to
# ~/hooks/spool/<handler>/processing/ so it can't double-fire, then wakes the
# worker with the event as payload. chain needs wake once per
# chain+turn with the needs block + chain context, so the main
# agent can execute the needs block and submit a continuation. if
# there is no job and no chain needs, stays silent.
# verification is NOT done here — that is the harness's job, in the
# worker run. this script only claims and wakes.
#
# handler reconciliation (phase 0, dec 14, 2026; spec
# docs/handler-reconciliation.md): declared desired state in
# hooks/handlers.json, reconciled every pass by hooks/reconcile.py.
# generalizes the dec 11 supervisor bodge (this pass supervises the
# bridge daemon because the vm eats processes and a systemd user
# service's vm-replacement recovery is unverifiable; startup is
# just the first reconcile pass). phase 0 handler: the bridge
# daemon. behavior identical to the old supervisor except pid
# cmd-match and a restart budget (5/10min) whose exhaustion wakes
# once with a handler_alert payload instead of restarting
# unbounded. kill switches unchanged: WAKE_BRIDGE_DAEMON=off or
# ~/hooks/state/wake-trigger/bridge-daemon.off. never breaks the
# hook: an unhealthy daemon just means bridge sync runs this pass,
# the pre-push behavior.
#
# claim-first ordering + reconciliation cadence: supervisor check,
# chain-scan, spool claim, then conditional bridge sync. connector
# jobs no longer wait ~0.63s for a sync round trip before claiming.
# sync is reconciliation behind the daemon: it runs when the last
# sync is at least WAKE_BRIDGE_SYNC_SECONDS old (default 30) or the
# daemon is unhealthy; healthy daemon + fresh sync = skip. push
# replaces waiting, not state — a dead daemon degrades to poll
# latency, never stuck.
#
# why blocking: a shell script cannot wake the agent directly; the
# runtime wakes it on a cron clock or a hook's polled condition.
# the hook poll interval has a 5s floor, so a plain poll adds up
# to 5s of detection latency per hop. instead, one poll invocation
# blocks: it runs a detection pass, and if nothing is found it
# waits — checking the spool dirs every 0.25s and re-running the
# full pass every WAKE_POLL_PASS_SECONDS — for up to
# WAKE_POLL_BLOCK_SECONDS, waking the moment work appears.
# detection latency drops to ~0.25s for spool events. the 5s
# interval still applies between invocations, so each block cycle
# has a ~5s gap; at the default 240s block that gap is ~2% of the
# time. set WAKE_POLL_BLOCK_SECONDS=0 for the old single-pass poll.
# one job per wake, oldest first, so a burst drains in submission
# order across wakes instead of one worker turn juggling several
# events.
#
# interface: sourced runtime provides silent/wake; HATCH_HOOK_DRY_RUN=1
# reports without claiming and never blocks (single pass, no daemon
# start, no sync, no state writes). the claimed file in
# processing/ is what the worker hands to harness verify
# (hooks/PROMPT.md); on rejection the worker moves it to rejected/,
# on success the result lands in spool/out/<id>.json. this script
# never deletes anything.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

# phase 2 partition b: per-handler spool dirs, hook is per chat.
# WAKE_HOOK_HANDLERS = comma list this hook claims for (default the
# bidipoqo chat's handlers); WAKE_HOOK_OWNER=0 for the pair hook,
# which claims + chain-scans only (reconciler + bridge sync have
# exactly one owner, the bidipoqo hook).
SPOOL_ROOT="${WAKE_SPOOL_ROOT:-$HOME/hooks/spool}"
HOOK_HANDLERS="${WAKE_HOOK_HANDLERS:-bidipoqo,bownser-mention}"
HOOK_OWNER="${WAKE_HOOK_OWNER:-1}"
export WAKE_HOOK_HANDLERS="$HOOK_HANDLERS"
STATE_DIR="$HOME/hooks/state/wake-trigger"
LAST_SYNC_FILE="$STATE_DIR/bridge-last-sync"
BRIDGE_PY="$HOME/workspace/wake-trigger/bridge/bridge.py"
RECONCILE_PY="$HOME/workspace/wake-trigger/hooks/reconcile.py"
IFS=',' read -ra HANDLER_LIST <<< "$HOOK_HANDLERS"
for h in "${HANDLER_LIST[@]}"; do
  mkdir -p "$SPOOL_ROOT/$h/in" "$SPOOL_ROOT/$h/out" "$SPOOL_ROOT/$h/processing"
done

BLOCK_SECONDS="${WAKE_POLL_BLOCK_SECONDS:-240}"
PASS_SECONDS="${WAKE_POLL_PASS_SECONDS:-2}"
SYNC_SECONDS="${WAKE_BRIDGE_SYNC_SECONDS:-30}"
case "$BLOCK_SECONDS" in ''|*[!0-9]*) BLOCK_SECONDS=240 ;; esac
case "$PASS_SECONDS" in ''|*[!0-9]*|0) PASS_SECONDS=2 ;; esac
case "$SYNC_SECONDS" in ''|*[!0-9]*) SYNC_SECONDS=30 ;; esac

# set by supervisor_check each pass from reconcile.py output:
# 1 when the bridge daemon is (now) alive, 0 when it is
# off/dead/unstartable/budget-exhausted and sync must cover.
daemon_healthy=0

# cheap signature of spool/out so the wait loop notices a new or
# updated result (a chain turn landing in needs) without running
# chain-scan four times a second.
spool_out_sig() {
  local dirs=() h
  for h in "${HANDLER_LIST[@]}"; do dirs+=("$SPOOL_ROOT/$h/out"); done
  find "${dirs[@]}" -maxdepth 1 -name '*.json' -type f \
    -printf '%p %T@\n' 2>/dev/null | sort | cksum
}

spool_in_present() {
  local h
  for h in "${HANDLER_LIST[@]}"; do
    compgen -G "$SPOOL_ROOT/$h/in/*.json" >/dev/null && return 0
  done
  return 1
}

# reconcile declared handlers (phase 0: bridge daemon). the
# reconciler starts a dead watcher detached with a bounded wait
# capped across handlers, enforces the restart budget, and emits
# at most one alert line per budget exhaustion. an alert wakes
# immediately and exits, deferring this pass's claim to the next
# invocation (~5s, once per exhaustion). every failure is
# swallowed: unhealthy just means sync covers this pass.
supervisor_check() {
  daemon_healthy=0
  local out="" line=""
  out="$(python3 "$RECONCILE_PY" 2>/dev/null || true)"
  while IFS= read -r line; do
    case "$line" in
      daemon_healthy=1) daemon_healthy=1 ;;
      alert=*)
        wake "handler alert" "${line#alert=}"
        exit 0
        ;;
    esac
  done <<EOF
$out
EOF
  return 0
}

# reconciliation sync: pull bridged events down, post results up.
# skipped when the daemon is healthy and the last sync is fresh;
# runs every pass while the daemon is unhealthy (pre-push behavior).
# best effort, never breaks the hook.
maybe_sync() {
  if [ "$daemon_healthy" = "1" ]; then
    local last=0 now
    now="$(date +%s)"
    if [ -f "$LAST_SYNC_FILE" ]; then
      last="$(cat "$LAST_SYNC_FILE" 2>/dev/null || echo 0)"
      case "$last" in ''|*[!0-9]*) last=0 ;; esac
    fi
    if [ $((now - last)) -lt "$SYNC_SECONDS" ]; then
      return 0
    fi
  fi
  python3 "$BRIDGE_PY" sync 2>/dev/null || true
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  date +%s > "$LAST_SYNC_FILE" 2>/dev/null || true
}

# claim the oldest spool job and wake. returns 1 when spool/in is
# empty (or the claim raced away); exits the script on wake/silent.
try_claim() {
  local oldest="" dirs=() h
  for h in "${HANDLER_LIST[@]}"; do dirs+=("$SPOOL_ROOT/$h/in"); done
  oldest="$(find "${dirs[@]}" -maxdepth 1 -name '*.json' -type f -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n 1 | cut -d' ' -f2- || true)"
  if [ -z "$oldest" ]; then
    return 1
  fi

  local id dest payload
  id="$(basename "$oldest" .json)"
  # claim stays inside the handler dir it came from
  dest="$(dirname "$(dirname "$oldest")")/processing/$id.json"
  mkdir -p "$(dirname "$dest")"

  # dry runs must not consume a job: report, move nothing.
  if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    silent "would wake for job $id" "{\"id\":\"$id\",\"dry_run\":true}"
    exit 0
  fi

  # claim. if the move fails the job was raced away; report
  # nothing and let the next pass sort it out.
  mv "$oldest" "$dest" 2>/dev/null || return 1
  payload="$(cat "$dest" 2>/dev/null || true)"
  wake "wake-trigger job $id" "$payload"
  exit 0
}

# one detection pass. wakes and exits on a hit; returns 1 when
# there is nothing to do. every fallible step is guarded: called
# in a conditional context, set -e does not apply inside here.
# order is claim-first: supervisor, chain-scan, claim, then
# conditional reconciliation sync, then one more claim check so a
# sync-pulled event is claimed this pass, not the next.
pass() {
  if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ] && [ "$HOOK_OWNER" = "1" ]; then
    supervisor_check
  fi

  # chain needs wake: deduped once per chain+turn by chain-scan
  # state. dry runs report without marking state or waking.
  local chain_payload=""
  if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    chain_payload="$(python3 "$HOME/workspace/wake-trigger/hooks/chain-scan.py" --dry-run 2>/dev/null || true)"
    if [ -n "$chain_payload" ]; then
      silent "would wake for chain needs" "$chain_payload"
      exit 0
    fi
  else
    chain_payload="$(python3 "$HOME/workspace/wake-trigger/hooks/chain-scan.py" 2>/dev/null || true)"
    if [ -n "$chain_payload" ]; then
      wake "bidipoqo chain needs" "$chain_payload"
      exit 0
    fi
  fi

  try_claim || true

  if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ] && [ "$HOOK_OWNER" = "1" ]; then
    maybe_sync
    try_claim || true
  fi
  return 1
}

# dry runs and block-disabled: single pass, the old behavior.
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] || [ "$BLOCK_SECONDS" -le 0 ]; then
  pass || silent "no spool jobs"
  exit 0
fi

# blocking wait: pass, then wait up to PASS_SECONDS — breaking
# early the moment the spool changes — until the block budget
# runs out. pass exits the script itself on a wake.
start=$SECONDS
out_sig="$(spool_out_sig)"
while [ $((SECONDS - start)) -lt "$BLOCK_SECONDS" ]; do
  pass || true
  ticks=$((PASS_SECONDS * 4))
  while [ "$ticks" -gt 0 ]; do
    if spool_in_present \
       || [ "$(spool_out_sig)" != "$out_sig" ]; then
      break
    fi
    sleep 0.25
    ticks=$((ticks - 1))
  done
  out_sig="$(spool_out_sig)"
done

silent "no spool jobs"
exit 0
