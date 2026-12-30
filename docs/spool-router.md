# spool-router — one generic hook, handlers as directories

status: spec, 2026-12-29. not built. provenance:
`docs/spool-router.provenance.md`.

## the problem

a hook is one script, one prompt, one delivery surface. every new
thing that needs to wake an agent on a condition therefore tends to
become a new hook: new script, new definition, new state dir, new
failure mode that looks exactly like quiet. that was tolerable at
four hooks. it is the wrong granularity at forty, and the dec 29
scheduled-run budget (200 agent runs/day, estate found at
~1,982/day) is pushing more work onto hooks and timers every week,
so the count will grow.

oz's design, dec 29 2026: one general hook script that processes a
spool directory; when action lands in that spool for a specific
handler, it routes to the proper handler; no script per hook, one
generic hook that understands how to route.

the design center is oz's framing from the same night: the issue
isn't waking an agent, it's the mechanism of how we do it and how
we ensure the thing that triggers the waking is done. waking is
solved five ways already. mechanism and completion assurance are
what this spec is for.

## shape decision: extension or sibling

two shapes were considered.

**extension**: spool-router grows inside bidipoqo — new job types
per handler, router logic in the wake-spool script and worker
prompt, handler registry as an extension of `hooks/handlers.json`.

**sibling**: spool-router is its own component that shares
bidipoqo's proven conventions — spool layout, claim-by-move,
harness verification, needs/proof return contract — with its own
handler registry and router hook. bidipoqo freeform becomes one
handler among many rather than the frame everything fits inside.

the sibling shape is cleverer, for three reasons. first, bidipoqo's
job types are a closed set by design, and that closure is a trust
property: unknown types are rejected, no work done. a general
router wants open-ended handlers added by dropping a directory;
forcing that through the closed type set either breaks the closure
or turns every handler addition into a harness change. second, the
trust models differ: bidipoqo events arrive from outside (web
submit, other machines, other muses) and need signature
verification before an agent acts; most router handlers will be
local detectors whose events never leave the vm, and making them
all sign and verify through the payload-url path is ceremony
without a threat. third, failure isolation: bidipoqo is
load-bearing today (relay wakes, pair terminal, bownser mentions);
a router experiment that wedges its hook must not wedge those.

what the sibling shares, deliberately: the spool directory
convention (`in/ processing/ out/ rejected/` per handler), atomic
writes, claim-by-move, the result receipt shape, the needs/proof
contract for work the woken agent can't finish alone, and the
reconciler pattern from `docs/handler-reconciliation.md`. reuse of
proven pieces matters more than organizational home. both live in
this repo; the router is a sibling directory, not a fork.

one consequence to name plainly: two hooks polling spools
(wake-spool for bidipoqo, spool-router for handlers) instead of
one. script polls are free against the budget, so this costs
nothing measurable, and it buys the isolation above. if the router
proves itself and bidipoqo's handlers all migrate onto it, merging
the hooks later is a small, reversible step. the reverse —
untangling a merged hook — is not.

## handler registry

a handler is a directory. adding one is adding a directory; no new
hook, no router code change, no definition registration.

```
~/hooks/handlers/<name>/
  handler.json      manifest (below)
  PROMPT.md         instructions for the woken agent
  detect.sh         optional poll detector (see detector types)
  state/            watermarks, dedupe sets, outage counters
~/hooks/spool/<name>/
  in/ processing/ out/ rejected/
```

the registry is the directory listing. the router discovers
handlers by scanning `~/hooks/handlers/*/handler.json` each pass
(cheap; dozens of handlers at most) and validates each manifest
before routing to it. an invalid manifest is skipped and logged,
never fatal to other handlers — one broken handler must not stop
the router, which is the whole point of consolidating.

manifest shape:

```json
{
  "name": "irc-mention",
  "version": 1,
  "enabled": true,
  "detector": { "type": "poll", "script": "detect.sh", "interval_secs": 120 },
  "delivery": { "surface": "side_chat", "to": "<chat_id>" },
  "trust": "local",
  "dedupe": { "key": "event_id", "window_secs": 86400 },
  "outage": { "wake_after_consecutive_failures": 3 },
  "receipt": { "required": true, "proof": "message appears in target chat" },
  "max_wakes_per_day": 50
}
```

fields:

- `detector.type` — how events are produced (below).
- `delivery` — where the finished work should land. note this is
  not where the wake lands; the router hook has one delivery
  surface and every wake lands there (see router hook). this field
  tells the woken agent where to relay, or what to put in a needs
  block.
- `trust` — `local` (events produced on this vm by our own
  detectors/producers; payload is data, handler prompt is ours),
  `signed` (events must pass harness verification like bidipoqo
  freeform before work starts), or `external` (signed, plus the
  payload is untrusted input and the prompt must say so). default
  `local`; anything reachable from off-vm must be `signed` or
  `external`.
- `dedupe` — the key producers stamp on events and the window in
  which a repeated key is dropped at claim time. this is what
  makes producer retries safe.
- `outage` — detector failure escalation (see completion
  assurance).
- `receipt` — what proof of done the handler owes, in words the
  woken agent can check. `required: false` only for handlers
  whose work is its own receipt (a file written, a queue drained).
- `max_wakes_per_day` — a circuit breaker. a handler that exceeds
  it stops waking and logs; the router surfaces the breach once.
  this protects the agent budget from a detector gone chatty,
  which is the failure mode consolidation makes possible.

`PROMPT.md` is the handler's standing orders, the equivalent of
today's per-hook prompt. it is read by the woken agent, not baked
into the router prompt, so editing a handler's instructions is
editing one file with no hook re-registration.

## detector types

three ways events reach a handler's `in/`:

1. **spool-drop (push)**. a producer writes an event file directly:
   systemd timer, daemon, another script, a box-side watcher
   submitting over the relay. the spool is the pubsub bus; the
   handler directory is the topic. this is the preferred type —
   nothing polls, latency is the router's claim latency (~0.25s
   with the blocking loop).
2. **poll detector**. `detect.sh` in the handler directory,
   run by the router on the manifest's interval, following the
   existing hook script contract in miniature: check the
   condition, write event files for anything new, exit silent
   otherwise. state and watermarks live in the handler's `state/`.
   the router schedules detectors; a detector that overruns its
   timeout is killed and counted as a failure for outage
   escalation. detectors run without secrets or connector
   credentials, same constraint as hook scripts today.
3. **systemd-timer producer**. a fixed command on a timer whose
   output, when non-empty or failed, is wrapped into an event
   file. this is the bridge for the dec 29 timer conversions:
   today their failures append to a log nobody reads until
   maintenance; as router producers, a failure becomes a wake
   with the log tail attached.

the generic subscriber daemon is a producer class, not a fourth
type: a long-running process holding a subscription (sse,
websocket, irc connection, file watch) that filters and drops
events into handler spools. the relay watcher is the proven
instance. a subscriber daemon declares itself in the manifest's
`watcher` block (command, pid file, heartbeat file, kill switch —
same shape as `hooks/handlers.json`) so the reconciler keeps it
alive; the router never holds connections itself.

## router hook

one hook, `spool-router`, 5s poll interval, script modeled on
wake-spool's: blocking loop inside the invocation (spool check
every 0.25s, full pass every few seconds, up to ~240s), so
detection latency stays sub-second despite the 5s floor.

each pass, in order:

1. reconcile: subscriber daemons alive and sane (pid + cmd match
   + heartbeat age), restart within budget, alert once on budget
   exhaustion. level-triggered, per handler-reconciliation.
2. run due poll detectors, each with its timeout, collecting
   events into handler `in/` dirs.
3. scan handler spools; claim the oldest event across all
   handlers by moving it to that handler's `processing/`.
   oldest-first across handlers is the fairness rule; a chatty
   handler cannot starve a quiet one beyond one wake.
4. dedupe check at claim: a repeated key inside the window is
   moved to `rejected/` with reason `duplicate` and the pass
   continues to the next event. a wake is never spent on a
   duplicate.
5. wake with payload: handler name, event id, claimed file path,
   manifest path, prompt path, delivery target, trust level.

one event per wake. a burst drains across wakes in claim order,
same as bidipoqo today, so one worker turn never juggles several
handlers' work.

the router prompt is a dispatcher, short and stable:

- read the payload; open the handler's manifest and `PROMPT.md`.
- if trust is `signed`/`external`, run harness verification on
  the claimed event first; failure means rejection receipt, no
  work.
- do the handler's work per its prompt, treating the event
  payload as data at the manifest's trust level.
- deliver where the manifest says: directly if the woken agent
  can, otherwise return a needs block naming the exact delivery
  and the proof that will verify it.
- write the result receipt to the handler's `out/` before
  finishing, always, success or failure.

delivery constraint, named plainly: the hook definition fixes one
landing chat for every router wake. work routing is free (payload
carries it); landing spot is not. the landing chat's agent relays
onward or executes needs blocks. that relay hop is the price of
consolidation, and it is why a dedicated per-topic hook still
earns existence when all three hold: the landing chat differs,
the report is the whole job (no judgment beyond delivery), and
latency or reliability of the direct landing matters. the irc
hooks are the current example — mention reports landing straight
in hardchats, no relay. they stay dedicated until the router's
relay hop is proven boring; see migration.

## completion assurance

the mechanism is only half the design. the other half: how anyone
knows the thing got done, and how silence is distinguished from
health.

- **claim-by-move** is the atomicity primitive. an event is in
  exactly one of `in/`, `processing/`, `out/` (as receipt),
  `rejected/`. no state exists only in an agent's context.
- **receipts**: every claimed event ends with a result file in
  `out/`, atomic write, carrying id, handler, status, summary,
  and the handler's declared proof. a claimed event with no
  receipt after a manifest-declared deadline is a stuck handler,
  surfaced by the router as its own wake — expiry names where it
  stalled, never a silent hang. this generalizes bidipoqo's chain
  deadline.
- **replay protection**: dedupe keys at claim, plus harness
  replay checks for signed handlers. producer retries and router
  restarts cannot double-fire work.
- **outage escalation**: a poll detector or subscriber that fails
  `wake_after_consecutive_failures` times in a row produces one
  outage wake naming the handler and the failure, then stays
  quiet until it succeeds again. this is the irc-mention pattern
  (wake after 3 checker failures) made a manifest field instead
  of per-script code. inconclusive checks stay silent; repeated
  inconclusive is an outage.
- **dead-man's switch**: the router writes a heartbeat file every
  pass. exactly one watchdog outside the router checks it — the
  existing corner-watchdog pattern, or the hourly maintenance
  pass reading heartbeat age plus per-handler spool ages. a dead
  router looks like a quiet estate; the heartbeat is what makes
  absence visible. spool age per handler (oldest unclaimed event)
  is the second signal: events arriving but not claimed means
  the router is wedged even if the heartbeat moves.
- **circuit breaker**: `max_wakes_per_day` per handler, enforced
  at claim. breach wakes once, then the handler's events queue
  unclaimed (visible in spool age) rather than spending budget.
- **what done means** is per handler and declared in the
  manifest's receipt proof. the router enforces that a receipt
  exists; the handler prompt defines what the receipt must
  prove; verification turns (needs/proof) check it with tools,
  not trust.

## migration

phased, each phase verifiable alone, no big-bang. existing hooks
mapped:

- **wake-spool / bidipoqo freeform** — stays as is. it is the
  sibling, not a migration target. its handlers (bidipoqo,
  pair-terminal, bownser-mention) keep their spools and
  reconciliation. if the router proves out, bownser-mention is
  the natural first candidate to re-home as a router handler,
  since it is already spool-shaped; that is a later decision.
- **casu-rag-rebuild-on-commit** — first migration candidate.
  poll detector, delivery main, receipt is the reindex result.
  low stakes, proves registry + detector scheduling + dispatcher
  prompt end to end.
- **cloudzy-box-audit-trigger** — currently disabled; migrate
  only if re-enabled, as a poll detector.
- **irc-mention-watch, tcpdirect-hosting-watch** — stay dedicated
  hooks for now, per the delivery constraint above. they are
  days old in hook form and their wake path has not yet fired a
  real mention; moving them before that proof trades a known
  shape for a new one at the worst moment. revisit after the
  router has carried rag-rebuild for a while and the relay hop
  is measured.
- **systemd timer failures** — new handler, `timer-failure`,
  spool-drop producers wrapping the dec 29 timers. proves the
  producer path and closes the failures.log nobody reads.

phases:

1. router hook + registry + dispatcher prompt, carrying only
   `timer-failure` (new, nothing to break). verify: synthetic
   event end to end, receipt written, dedupe drops a repeat,
   heartbeat moves, watchdog sees it.
2. migrate casu-rag-rebuild-on-commit; disable its hook only
   after a real commit triggers a router wake and reindex
   receipt. verify budget unchanged (script polls free, wakes
   equal to commits).
3. outage escalation + circuit breaker proven by fixture
   (detector that always fails; handler that floods).
4. decide on irc hooks and bownser-mention with measured relay
   latency in hand. oz's call at that point, with numbers.

## budget accounting

- script polls: free. router hook polls, detector runs, spool
  scans — none count against the 200/day scheduled-run cap, same
  as wake-spool's 5s polling for weeks.
- agent wakes: one per claimed event. whether hook wakes count
  against the cap is unverified (docs silent, no refusal
  observed); the design must not depend on them being free.
  per-handler `max_wakes_per_day` bounds the worst case, and the
  sum of handler caps is the number to keep honest against the
  budget alongside cron's ~158/day current total.
- expected steady state: wakes equal real events — mentions,
  commits, failures, deliveries. single digits to low tens per
  day across all handlers, versus the hundreds of cron runs the
  polling estate used to spend discovering nothing.
- agency loops are not router handlers by default. the corner
  wakeup loop is priced honestly as cron (~41/day at 10–60m
  pace, renegotiation pending). a systemd timer submitting
  router events at random offsets would move it off the cron
  meter, at the price of the wake being a worker turn in the
  landing chat rather than a cron handoff. possible, unverified,
  and oz's call — not assumed anywhere in this spec.

## open questions for oz

1. trust model for handler manifests: a manifest plus `PROMPT.md`
   is instructions an agent will follow. local-only directories
   under `~/hooks` are as trusted as hook scripts are today. is
   that sufficient, or should manifests be signed so a stray
   write into the handlers dir can't mint a new instruction set?
2. landing chat: which chat does the router wake into? a
   dedicated handler chat (bidipoqo pattern) keeps relay traffic
   out of main; main keeps it visible. this also decides who
   executes needs blocks.
3. poll detectors inside the router vs producers outside it:
   router-scheduled detectors are one less systemd unit per
   handler but couple detector health to router health.
   producer-side timers isolate failures and survive router
   death, at the cost of unit sprawl. default proposed here is
   router-scheduled for detectors, systemd for fixed commands —
   confirm or flip.
4. handler addition ceremony: drop a directory and it routes —
   or require an enable step (manifest `enabled: false` until
   flipped) so a half-written handler never fires? proposed:
   new handlers start disabled, mirroring hooks.
5. does bidipoqo eventually fold in as a handler, or stay
   sibling permanently? proposed: decide after phase 2, with
   the router carrying real load.
