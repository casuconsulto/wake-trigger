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
- **phase 1 — delivery flip, tested.** wake-spool delivery main ->
  bidipoqo chat, after proving that chat can execute a needs block
  end to end (the thing main currently does). flip is one config
  change; flip back is the rollback.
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
