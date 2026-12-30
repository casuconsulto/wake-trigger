#!/usr/bin/env bash
# spool-router.sh — the one generic hook (spec docs/spool-router.md,
# oz dec 29 2026). handlers are directories under ~/hooks/handlers/;
# events land in ~/hooks/spool/<handler>/in/; this script runs the
# router core (router/spool-router.mjs: reconcile, detectors,
# claim-oldest, dedupe, circuit breaker, heartbeat) and translates
# its json decision to wake/silent. one event per wake.
#
# blocking loop modeled on wake-spool.sh: 5s hook poll floor, so one
# invocation blocks up to SPOOL_ROUTER_BLOCK_SECONDS (default 240),
# full pass every SPOOL_ROUTER_PASS_SECONDS (default 2), breaking
# early when a handler in/ dir gains a file (~0.25s claim latency).
# dry runs: single pass, no claims/state writes, never blocks.
# delivery: dedicated "spool router" handler chat, never main.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

ROUTER_MJS="${SPOOL_ROUTER_MJS:-$HOME/workspace/wake-trigger/router/spool-router.mjs}"
SPOOL_ROOT="${SPOOL_ROUTER_SPOOL:-$HOME/hooks/spool}"
BLOCK_SECONDS="${SPOOL_ROUTER_BLOCK_SECONDS:-240}"
PASS_SECONDS="${SPOOL_ROUTER_PASS_SECONDS:-2}"
case "$BLOCK_SECONDS" in ''|*[!0-9]*) BLOCK_SECONDS=240 ;; esac
case "$PASS_SECONDS" in ''|*[!0-9]*|0) PASS_SECONDS=2 ;; esac

# run one router pass; wake/silent + exit on a decision that ends
# the invocation, return 1 on plain silent (keep blocking).
router_pass() {
  local out decision reason payload
  out="$(bun "$ROUTER_MJS" 2>/dev/null || true)"
  if [ -z "$out" ]; then
    log "router core produced no output" '{}'
    return 1
  fi
  decision="$(printf '%s' "$out" | jq -r '.decision // "silent"')"
  reason="$(printf '%s' "$out" | jq -r '.reason // "spool-router"')"
  payload="$(printf '%s' "$out" | jq -c '.payload // {}')"
  if [ "$decision" = "wake" ]; then
    wake "$reason" "$payload"
    exit 0
  fi
  # dry-run would-wake arrives as silent with dry_run payload: end now.
  if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    silent "$reason" "$payload"
    exit 0
  fi
  return 1
}

spool_in_sig() {
  find "$SPOOL_ROOT" -mindepth 3 -maxdepth 3 -path '*/in/*.json' \
    -type f -printf '%p\n' 2>/dev/null | sort | cksum
}

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] || [ "$BLOCK_SECONDS" -le 0 ]; then
  router_pass || silent "no handler events" '{}'
  exit 0
fi

start=$SECONDS
sig="$(spool_in_sig)"
while [ $((SECONDS - start)) -lt "$BLOCK_SECONDS" ]; do
  router_pass || true
  ticks=$((PASS_SECONDS * 4))
  while [ "$ticks" -gt 0 ]; do
    [ "$(spool_in_sig)" != "$sig" ] && break
    sleep 0.25
    ticks=$((ticks - 1))
  done
  sig="$(spool_in_sig)"
done

silent "no handler events" '{}'
exit 0
