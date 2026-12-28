# handler reconciliation — standing handler chats, formalized

status: spec draft, 2026-12-14. oz's requirement, verbatim in substance:
"on startup, check to see if bidipoqo chat has a process running; if not,
start it." this doc turns that sentence into a mechanism that does not
depend on any agent remembering anything.

## the principle: level-triggered, not edge-triggered

"on startup, check X; if not running, start it" is a special case of a
general rule: **declare the desired state, reconcile continuously.**
startup is just the first reconcile pass. if the check runs every pass
forever, then vm replacement, a crashed watcher, a handler turn that
forgot to re-arm, and a cold boot are all the same event: observed state
differs from desired state, so the reconciler acts. nobody has to
remember to re-arm, because re-arming is not an agent's job anymore.

we already have one instance of this pattern, built as a bodge on
2026-12-11: `supervisor_check()` in `hooks/wake-spool.sh` checks the
bridge daemon's pidfile every pass and restarts it detached when dead
(proven: SIGKILL -> restarted in 2.22s). this spec generalizes that bodge
from one hardcoded daemon to a declared registry of handlers.

## desired state: the handler registry

one file, versioned in this repo, mirrored to the live hooks state dir.
each entry declares a standing handler:

```json
{
  "handlers": [
    {
      "id": "bidipoqo",
      "chat_id": "3c375b4e-ee7f-446b-b4a9-487150683e23",
      "origins": ["*"],
      "watcher": {
        "command": ["python3", "bridge/bridge.py", "daemon"],
        "pid_file": "~/hooks/state/wake-trigger/bridge-daemon.pid",
        "heartbeat_file": "~/hooks/state/wake-trigger/bridge-daemon.heartbeat",
        "heartbeat_max_age_secs": 60,
        "off_file": "~/hooks/state/wake-trigger/bridge-daemon.off"
      },
      "spool": "~/hooks/spool",
      "spool_max_age_secs": 900
    },
    {
      "id": "pair-terminal",
      "chat_id": "50300c97-d2f1-4ded-9365-48fa2c8bf484",
      "origins": ["pair-terminal"],
      "watcher": { "...": "paird / ping-file watcher, tbd in pair spec" },
      "spool": "~/hooks/spool",
      "spool_max_age_secs": 900
    }
  ]
}
```

fields that matter:

- `chat_id` — the standing handler chat. hook delivery targets it
  (hooks support `delivery: {surface: "side_chat", to: <chat_id>}`).
  today wake-spool delivers to main; routing by origin to handler chats
  is the change this spec exists to make safe.
- `origins` — which bidipoqo origins this handler owns. `*` is the
  default handler; specific origins win over `*`.
- `watcher` — the long-running process that must exist for this handler
  to be reachable. command, pid file, heartbeat file, kill switch.
- `spool_max_age_secs` — oldest unhandled spool item age that counts as
  "handler is not handling", distinct from "watcher is not running".

## observed state, checked every reconcile pass

the reconciler runs inside the existing wake-spool hook pass (5s poll,
blocking watch). per handler, per pass:

1. **watcher alive?** pid file exists, pid is running, and the running
   process's command matches the declared command (a recycled pid must
   not read as healthy).
2. **watcher sane?** heartbeat file younger than
   `heartbeat_max_age_secs`. alive-but-wedged is a different failure
   than dead, and pid checks alone cannot see it.
3. **handler handling?** oldest unhandled spool item for this handler's
   origins younger than `spool_max_age_secs`, or a handler wake already
   in flight for it.
4. **kill switch?** `off_file` present means desired state is *stopped*;
   the reconciler does nothing and says nothing. stopping a handler is
   a declared state, not a fight with the supervisor.

## actions, in order

- watcher dead or heartbeat stale -> start it detached (`nohup`, own
  session), bounded-wait for pid file + first heartbeat, log the
  restart with reason. crash-loop protection: exponential backoff per
  handler, and after N restarts in a window, stop restarting and alert
  instead — a flapping watcher is a bug report, not a restart contest.
- spool backlog past max age with watcher healthy -> wake the handler
  chat (hook wake with delivery to `chat_id`), payload naming the
  backlog. dedupe: one outstanding handler wake per handler; the spool
  watermark, not the wake, is the source of truth.
- restart budget exhausted or backlog still rotting after a handler
  wake -> alert main chat. this is the only path that interrupts oz,
  and it means the automation already tried.

single-instance: the reconciler takes a flock per handler before
starting anything, so overlapping hook passes cannot double-start a
watcher. pid file writes are atomic (write tmp, rename).

## startup, specifically

there is no startup hook and none is needed. hooks are runtime-managed
and resume polling after vm replacement; the first pass after boot is a
reconcile pass like any other: pid files point at dead pids (or a fresh
vm has none), heartbeats are stale, so watchers get started and any
spool backlog wakes its handler. "on startup, check if the bidipoqo
chat has a process running; if not, start it" is satisfied by
construction, and also at every moment after startup, which is the
actual requirement wearing a startup costume.

recovery caveat, stated plainly: this reconciles processes on the vm.
it does not resurrect a handler *chat* (chats are runtime objects, they
persist), and it cannot start anything while the vm itself is down.
spool + sqlite remain the source of truth across the gap; events queue,
then drain on the first pass back.

## handler chat protocol

the chat side of the contract, same for every handler:

1. wake -> re-read spool/chain state. the handoff text is a hint, the
   spool is truth.
2. handle the batch for your origins. delegate real work out; the
   handler chat is an event loop and a log, not a workbench.
3. write results to the spool, advance the watermark.
4. verify your watcher is armed (pid + heartbeat) — belt and braces;
   the reconciler is the suspenders, this is the belt.
5. one terse log line. duplicates and no-ops get silence.
6. end turn. waiting is the default state; the reconciler owns
   noticing.

## phases

- **phase 0 — registry + reconciler for what exists.** declare the
  bridge daemon as the first handler entry; generalize
  `supervisor_check()` to read the registry. behavior identical to
  today, proven by the same kill test. no delivery change yet.
- **phase 1 — delivery flip, tested. done 2026-12-14.** needs
  execution from the bidipoqo chat was already proven live
  2026-12-11 (hardchats chains); baseline probe under delivery=main
  completed with its report still routing to the bidipoqo chat, so
  the flip made declared config match observed routing:
  delivery {surface: side_chat, to: bidipoqo chat}, prompt wording
  main agent -> handler agent in the same change, registered prompt
  == hooks/PROMPT.md modulo trailing newline, dry-run silent.
  post-flip needs chain bp-20261214-220012-47cf4d (origin
  delivery-probe): needs wake landed in the bidipoqo chat, handler
  delivered the exact line, continuation turn 2 verified it by
  reading the chat, done. flip back remains the rollback.
- **phase 2 — second handler.** pair-terminal handler (this spec's
  sibling: paird / ping watcher on the lenovo, origin pair-terminal,
  delivery to the pair chat). proves origin routing with a real second
  consumer.
- **phase 3 — alerting.** restart-budget and rotting-backlog alerts to
  main, flap detection, a status readout (`handlers` command or page)
  showing desired vs observed per handler.

## open calls for oz

- heartbeat: does the bridge daemon grow one, or is pid + spool-age
  enough for phase 0? (lean: pid + spool-age first, heartbeat when
  paird lands and needs it anyway.)
- restart budget numbers (lean: 5 restarts / 10 min, then alert).
- does main keep a copy of handler alerts only, or also a daily
  one-line handler health note? (lean: alerts only.)

## review amendments — 2026-12-14, bidipoqo chat

reviewed against the live hook/bridge surface. principle and phase 0
shape stand; three premises above are wrong or undefined and are
corrected here. where this section conflicts with the text above, this
section wins.

1. **delivery routing: premise already discharged, mechanism unknown.**
   `hooks.view wake-spool` shows delivery `{"surface":"main"}`, but
   empirically every wake-spool handoff lands in the bidipoqo chat, and
   needs blocks were executed end to end from that chat twice live on
   dec 11 (hardchats chain test + timing chain). so phase 1's proof
   obligation is done, and either the runtime routes by originating
   chat despite the config, or main relays invisibly. before flipping
   any config: probe job before/after to establish which mechanism
   actually routes — flipping a disconnected knob changes nothing,
   flipping a connected one could double-deliver. `hooks/PROMPT.md`
   also says "report to the main agent / main agent executes" in the
   chain-wake branch and return contract; a delivery flip without a
   prompt flip leaves the worker addressing the wrong agent.
2. **origin routing has no mechanism yet.** one hook has one delivery
   target; `wake()` takes no per-wake destination. phase 2 therefore
   means N hooks polling one spool, and the current claim (move
   `in/` -> `processing/`, origin inside the signed event) races
   between hooks, with shared chain-scan dedupe state. the partition
   must be named before phase 2: per-handler spool dirs, or
   origin-peek before claim (origin is self-reported pre-verify — fine
   for routing, not for trust), plus per-origin chain-scan ownership.
   as originally written, phase 2 would break claim-first
   exactly-once-ish behavior.
3. **"oldest unhandled spool item" does not exist.** `processing/`
   retains claimed events after completion and `out/` accumulates
   results forever (no pruning), so raw spool age reads as permanent
   backlog. handling-health is two separate signals: items sitting in
   `in/` past age X, and chains in `waiting-on-needs` past age Y
   (chain-scan state). backlog alerting keys off needs-wait age
   against the 3600s chain deadline, not a flat 900s — a healthy slow
   chain legitimately waits, and alerting on correct behavior trains
   everyone to ignore alerts.

smaller corrections, all adopted:

- handler protocol step 2: delegate other work, but **needs execution
  stays in the handler chat's own turn** — `chat.send_message` and the
  live browser are exactly what workers/subagents may lack (worker
  provably lacks `chat.send_message`). delegating needs stalls chains
  to deadline.
- registry mirroring: no manual repo -> state-dir mirror (remembered
  steps are the failure this spec exists to kill). the reconciler
  reads the repo file directly, or mirrors in-pass with a hash check.
- watcher command entries carry cwd, env, and absolute paths;
  pid cmd-match matches the real cmdline. the current supervisor
  starts the daemon with absolute paths and config/state env.
- kill switch keeps both existing forms: off-file **and**
  `WAKE_BRIDGE_DAEMON=off` env, or phase 0 is not behavior-identical.
- restart budget and minimal alert (wake main) ship in the same phase.
  today the supervisor restarts unbounded; a budget without alerting
  is silent death. phase 3 keeps flap detection and the status
  readout, not the first alert.
- bounded-wait is capped across all handlers per pass, not per
  handler, so claim latency stays where push phase 1 put it (~0.26s).
- registry entries declare **locality**. the pair-terminal watcher
  lives on the lenovo; a vm reconciler can only ssh-ensure it, and
  lenovo-asleep must read as unreachable-is-normal, not burn restart
  budget and alert. required before phase 2.
- handler protocol step 3 names real state: no handler watermark
  exists today; the chain-scan dedupe file is the closest thing.
  name actual files per handler in the registry.
- registry in the public repo carries chat_ids. not secrets, but it
  needs a conscious yes from oz.

open calls, answered in review: pid + properly-defined spool-age for
phase 0, heartbeat when paird needs it; 5 restarts / 10 min with the
alert in the same phase; alerts only, no daily health note.

revised phase 1: probe the actual delivery mechanism, flip prompt
wording with any config flip, no needs proof owed. net: with these
amendments, phase 0 is safe to build on oz's word.

## phase 0 as built — 2026-12-14

oz said go dec 14 ~14:50 cst, leans adopted (pid + properly-defined
spool-age, heartbeat later; budget 5 restarts / 10 min with the
minimal alert in phase 0; alerts only, no daily health note).
chat_ids in the public registry: oz delegated the pick, registry
stays public with chat_ids — conscious yes, recorded here.

shipped: `hooks/handlers.json` (bridge daemon first handler,
locality vm, absolute paths + cwd/env, both kill switches,
requires_file for the bridge config) read from the repo directly
each pass; `hooks/reconcile.py` invoked from the wake-spool pass
in the old supervisor slot (pass order unchanged), flock per
handler, atomic state writes, pid cmd-match against
/proc/<pid>/cmdline, bounded wait capped across handlers at the
old 300ms. alert path: budget exhaustion emits one
`handler_alert` wake payload (deduped in handler state until
healthy or declared stopped); that pass's claim defers to the
next invocation. `hooks/PROMPT.md` step 0 carries the
handler_alert branch; hook re-registered, delivery still main,
prompt verified byte-identical modulo trailing newline.
handling-health computed log-only into handler state at most once
a minute: spool `in/` oldest age, waiting-on-needs as latest
turn per chain vs deadline. no exponential backoff in phase 0 —
budget + alert is the only deviation from prior supervisor
behavior. phases 1+ untouched, each needs its own go; phase 1
starts with the delivery-mechanism probe.

## phase 2 as built — 2026-12-28, partition b

decision record: oz chose partition b (per-handler spool dirs now)
over the recommended partition a (origin-peek shared spool), after
the design conversation in the bidipoqo chat. heartbeat transport
deferred; lenovo-side ensure is owned lenovo-side (casu-deck
supervisor when cut over, wsl unit / scheduled task until then).
no heartbeat that wakes a worker; liveness later is an api endpoint
paird posts to and the reconciler reads.

shipped shape:

- layout `~/hooks/spool/<handler>/{in,processing,out,rejected}`.
  registry entries carry `spool`; handlers: bidipoqo (`*`, bidipoqo
  chat), bownser-mention (own dir, same chat), pair-terminal
  (pair chat, locality lenovo, no vm watcher — reconciler computes
  health log-only, unreachable-is-normal, no budget burn, no alert).
- hook is per chat: `wake-spool` claims bidipoqo + bownser-mention
  dirs and owns reconciler + bridge sync; `wake-spool-pair`
  (wrapper baking `WAKE_HOOK_HANDLERS=pair-terminal`,
  `WAKE_HOOK_OWNER=0`, since hook registration carries no env)
  claims + chain-scans pair-terminal only, delivery to the pair
  chat. claim stays inside the handler dir the job came from.
- writers route by origin at write time via `hooks/spool_layout.py`
  reading the registry: specific origin wins, `*` default,
  absent/malformed origin goes default. bridge pull (daemon + sync)
  and connector submit/continue (continuation inherits chain
  origin) are the writers. origin peek pre-verify is routing only;
  the worker still harness-verifies before acting.
- readers scan every handler dir plus the legacy flat dirs (old
  files stay findable; writers never write flat): bridge result
  push + chain-turn report + watcher signature, connector
  result/wait/list/chain-status. chain-scan runs per hook over its
  own handlers' dirs with per-handler-set dedupe state, so a needs
  wake lands in the owning chat by construction.
- worker prompt: claimed file located via
  `~/hooks/spool/*/processing/<id>.json`; result to that handler's
  `out/`, rejection to its `rejected/`. api manifest outputs name
  the handler dir too (dec 28 follow-up: service routing table
  mirrors the registry origins, `BIDIPOQO_HANDLER_ORIGINS` merges
  over defaults; deployed surgically to ec2 without the undeployed
  passkey code, whose prod flip remains oz's call).
- migration: flat `spool/{in,processing,out,rejected}` moved to
  `spool/bidipoqo/*`, `archive/` moved with it to
  `spool/bidipoqo/archive/`. rollback is the reverse move plus
  reverting the hook scripts. bridge daemon paused via off-file
  during the move so nothing writes the old path mid-migration.
