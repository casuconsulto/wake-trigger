#!/usr/bin/env bash
# wake-spool-pair.sh — pair-terminal hook (phase 2 partition b).
# hook registration carries no env, so this wrapper bakes the
# handler set: claim + chain-scan for pair-terminal only, delivery
# to the pair chat. reconciler + bridge sync stay with wake-spool.
export WAKE_HOOK_HANDLERS="pair-terminal"
export WAKE_HOOK_OWNER="0"
exec bash "$HOME/hooks/scripts/wake-spool.sh"
