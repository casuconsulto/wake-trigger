# task flows slice 2 — ec2 scheduler, durable queue, subscriber

spec: `~/workspace/specs/task-flows.md` item 7/8, criterion 10.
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
