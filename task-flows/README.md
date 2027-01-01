# task flows — scheduler, queue, subscriber, agent nodes

spec: `~/workspace/specs/task-flows.md` items 5,7,8, criteria 6,7,10.
language: javascript (bun).

## pieces

- `graph.mjs` — shared graph semantics (depends_on, watermark /
  per-settlement, capability outputs, offsets). vm task-runner
  (slice 1) and this scheduler both import it; one semantics.
- `scheduler.mjs` — core state machine: persisted store (units,
  unit state/watermarks, settlements, events, subscribers,
  duplicates), due-slot computation with declared or name-derived
  offsets, missed-run fires once, durable ack queue, lease =
  2x declared expected duration, heartbeat extends, expiry
  redelivers, ack settles exactly once (duplicate recorded,
  ignored), capability-routed claim, no-advertiser blocked visible
  in status, payload trust (registered unit + validated args;
  command/shell/argv refused in declarations and args).
- `server.mjs` — resident bun service. blocks to earliest deadline
  (monotonic timer), watchdog poll (60s cap) recomputes from
  persisted store. transport is long-poll claim: subscriber holds
  outbound connection, publish wakes it, reconnect replays unacked
  from queue. chosen over SSE/websocket because it survives
  buffering proxies and needs no upgrade path; queue is truth,
  connection is fast path. bearer `TASK_FLOWS_TOKEN`, fails closed.
  routes under `/task-flows`: `GET /health`, `GET /status`,
  `POST /units`, `POST /enqueue`, `GET /claim?subscriber=&caps=&wait_ms=`,
  `POST /events/:id/heartbeat|ack`, `POST /tick`.
- `subscriber.mjs` — vm side. outbound long-poll, advertises caps
  (`TASK_FLOWS_CAPS`), runs script units via task-runner `run-one`
  (consumed/stale passed through, args in `TASK_FLOWS_ARGS_JSON`),
  heartbeats at lease/3, acks with receipt. status file
  `~/.local/state/task-flows/subscriber.json`, `--status` reads it.
  token from `TASK_FLOWS_TOKEN` or `~/.config/task-flows/token`.
- `systemd/` + `install-subscriber.sh` — vm user units + watchdog
  timer (5m) that reinstalls unit files and restarts subscriber.
  platform on-boot units feedback filed 2027-01-01; not assumed —
  something must run the installer once after vm replacement
  until platform support exists.

## deploy

promoted and deployed 2027-01-01 (oz approved): registry project
`task-flows` in deploy-budget, ec2 unit `task-flows-scheduler`
127.0.0.1:8477, route `api.casuconsulto.click/task-flows/`,
driver service channel, deploy token verified live at
`/task-flows/.deploy-token`, health + authed status verified,
synthetic enqueue/claim/heartbeat/ack roundtrip acked.
token: `~/.config/task-flows/token` mode 600, same file the vm
subscriber reads; ec2 `.env` assembled by driver mode 600.
store `/home/ubuntu/task-flows/store.json`, never in sync set.
rollback: stop unit + remove caddy handle; store survives, vm
slice 1 runner unaffected. vm subscriber: user units installed;
where no systemd user bus exists, run `subscriber.mjs` detached
with `~/.config/task-flows/subscriber.env` — watchdog timer
reinstalls units, platform on-boot support still owed.

## tests

`bun test task-flows/tests/` — offsets, deadline exactness,
missed-run once, ack exactly-once + duplicate, lease/heartbeat/
expiry redelivery (killed subscriber), capability no-advertiser
blocked, payload validation, watermark subsumption, missing
output rejection, http auth fail-closed + long-poll wake,
scheduler loop. slice 1 suite still green against shared graph.

## slice 3: agent nodes + proving edge (local ratification)

- `agent.mjs` — vm agent dispatcher. claims `kind:"agent"` events,
  wakes an agent via bidipoqo submit (origin `task-flows`) with a
  payload naming unit, run id, consumed settlements/receipts,
  required output capabilities, and a receipt file path; agent
  writes receipt there, dispatcher acks it into the scheduler —
  receipt settles the node, downstreams ready. no token in
  payload. budget counted at dispatch (`recordDispatch` after
  submit succeeds): status `budget` totals agent runs by
  day/unit including retries; submit failure releases the event
  uncounted. agent receipt `run_id` must match dispatched run.
  `--once` for one round, default loop; also delivers pending
  escalation pings via bidipoqo once each.
- unit declaration `kind:"agent"` requires `agent.instructions`
  (registered definition, not wire payload) and
  `expected_duration_secs` (lease = 2x). needs auto-include
  `agent`; script subscriber claims `kind=script`, dispatcher
  claims `kind=agent`.
- `units/proving-edge.json` — chat-backup root daily 05:27
  america/chicago, outputs `backup.manifest@1` +
  `backup.watermark@1`; wiki-candidates-scan pure downstream
  requiring both caps, decrypt-per-run + delete plaintext +
  deliver to wiki candidates chat instructions in definition.
  definitions only: existing `chat-backup-daily` /
  `wiki-candidates-daily` crons untouched until slice 5
  migration after live scheduler proof.
- scheduler retry re-enqueue: rejected settlement with declared
  `retry` re-enqueues per attempts/backoff/failure class
  (`not_before`), counted in budget; undeclared/permanent do not.
- escalation: blocked past deadline (24h daily, else 2x period,
  `deadline_secs` override) records one escalation per blocked
  episode naming upstream; `GET /escalations?pending=1`,
  `POST /escalations/:id/ack`; dispatcher pings via bidipoqo.
- routes added: `GET /units/:name/definition`,
  `POST /events/:id/dispatch|release`, claim `kind=` filter.
- tests `tests/agent.test.mjs`: proving-edge e2e with stub agent
  over real handler seam, budget, run-id authenticity, retry
  backoff/class/undeclared, escalation once + ping delivery,
  dispatch-failure release. no real backup/scan/bidipoqo wake in
  tests; real edge activation is slice 5.

## slice 5: migration, rollback, doctor (2027-01-01)

live state: slice 3 scheduler/server deployed through driver
(token verified live, health + authed status, unauthed 401,
synthetic-probe state preserved). proving-edge units registered
on live scheduler **disabled** (`chat-backup` daily 05:27
america/chicago, `wiki-candidates-scan` pure downstream blocked
on disabled dependency) — no double-fire with existing crons.
agent dispatcher installed on vm detached (no systemd user bus):
`install-agent-dispatcher.sh --ensure`, unit file in `systemd/`,
status `agent.mjs --status`, subscriber id `vm-agent-dispatcher`
caps agent,muse-data. script subscriber `vm` also live.

### activation flip (done 2027-01-01, oz approved same-day run)

crons `chat-backup-daily` (daily@05:27:17 america/chicago) and
`wiki-candidates-daily` (daily@13:52:43) disabled, not deleted.
graph units enabled; root fired immediately on missed-run
collapse for that day's 05:27 (event cab5c983, reason schedule),
backup seq 1 resolved manifest
chat-backup-2027-01-01t18-32-29-tgz-faa248e1f7b6 watermark
1798827922, scan event a2d40cea reason dependency seq 1
resolved scan.manifest_consumed@1 equal, candidates delivered
(19) to wiki candidates chat, plaintext deleted per receipts,
budget agent_runs_total 2 (1 per unit). next root fire
2027-01-02 05:27 america/chicago.
shape used: pre-inversion agent-unit chat-backup -> scan.
inverted fetch-backup-content -> chat-backup -> scan graph
(c138937) landed in repo during the run but was not registered;
migration owed before a scheduled fire would double shapes —
swap registration in one move, never both firing.
inverted activation done 2027-01-01 (oz tap): units enabled in
repo + live scheduler (fetch registered disabled, chat-backup
re-registered script shape, fetch enabled last), old crons
chat-backup-daily + wiki-candidates-daily already disabled,
fetch fired missed-slot collapse same day, next_due
2027-01-02T11:27Z (05:27 america/chicago), manual enqueue
targets fetch-backup-content. subscriber caps gained
agent-content; subscriber + dispatcher restarted detached
(no systemd user bus).

### activation flip runbook (as executed)

order matters, no silent double agent spend:

1. verify `casu flows list`: both units present disabled, scan
   blocked reason `dependency disabled: chat-backup`, dispatcher
   + subscriber last_seen fresh, doctor findings empty except
   known stale synthetic probe (prunes after 1h unseen).
2. disable agent crons `chat-backup-daily` and
   `wiki-candidates-daily` (disable, do not delete — rollback
   re-enables). do this after that day's backup+scan have run,
   before next 05:27 america/chicago.
3. enable graph units: re-register both definitions from
   `units/proving-edge.json` with `enabled:true` (POST /units or
   casu flows define per unit). root next fires 05:27, scan fires
   on settlement, no 13:52 clock.
4. next morning verify: backup receipt outputs
   backup.manifest@1/backup.watermark@1, scan receipt
   scan.manifest_consumed@1 equals it, candidates delivered,
   plaintext deleted, budget counted both runs. if any step
   fails, rollback below before next 05:27.

### rollback runbook

one move, in order: re-register proving-edge units
`enabled:false` (or remove edge + restore scan daily 13:52
schedule — proven in tests/slice5.test.mjs), re-enable
`chat-backup-daily` + `wiki-candidates-daily` crons, verify next
cron runs. full graph rollback: stop ec2 unit
`task-flows-scheduler`, remove caddy `/task-flows*` handle +
reload, stop vm subscriber/dispatcher processes; store
`/home/ubuntu/task-flows/store.json` survives, slice 1 vm runner
and five script units unaffected.

### doctor checks

`doctor.mjs` (also casu doctor `flows` check, non-blocking):
scheduler-wedged (progress tick counter/last_tick_at stale or
next_deadline past — progress, not health green),
blocked-past-deadline, unacked-events-aging (>1h queued/leased),
subscriber-stale (>300s last_seen; subscribers prune after 1h
unseen). progress counters in status/health: ticks,
last_tick_at, events_created, acks, redeliveries, escalations
(counters start at slice 5 deploy; earlier synthetic ack not
counted). tests: tests/slice5.test.mjs synthetic bad state each
check + rollback proof; casu flowsDoctorFindings test.

### criteria audit (1-12)

1 graph loads/validates: slice1 suite 43/43. 2 downstream on
settlement: slice1 + slice3 agent e2e stub. 3 no settlement no
fire blocked reason: slice1, live scan blocked disabled. 4
failure block/stale/skip + escalation: slice1/slice3 tests,
escalation ping once. 5 freshness watermark/per-settlement:
slice1 tests. 6 proving edge real end-to-end: live 2027-01-01 run above,
manifest consumed equal, candidates delivered. 7 budget
honesty: slice3 tests + live agent_runs_total 2. 8 casu answers graph:
casu flows list/show live. 9 existing units untouched: five
script units unchanged, suites green. 10 scheduler/queue
honesty: slice2 tests + live synthetic roundtrip preserved,
lease/redelivery tests. 11 management surface: casu flows
define/list/show live-verified slice4. 12 rollback one move:
slice5 test edge removed + clock restored fires; runbook above.
