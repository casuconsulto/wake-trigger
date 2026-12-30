# task-runner — directory of tasks, runner fires what's due

status: spec + refinements dec 29 2026; build authorized oz 22:17 cst. provenance:
`docs/task-runner.provenance.md`. sibling spec:
`docs/spool-router.md` (router routes events; this schedules work;
bidipoqo wakes agents — three layers, each one job).

## the problem

the dec 29 scheduled-run budget (200 agent runs/day) forced an
audit (`~/workspace/wake-surfaces/cron-split-audit.md`): ~79/day
of agent crons are fixed commands with deterministic report
conditions — script lane wearing an agent costume because cron
was the only scheduler we had. the hourly trio alone is 72/day
of mostly no-ops. systemd timers proved the conversion works
(1,344/day freed dec 29), but each timer is bespoke units +
wrapper + a failures.log nobody reads. that does not scale to
forty tasks, and it has no answer to "what's running, what's
done, what failed" short of journal archaeology.

oz's design, dec 29 2026: no hardcoded task list. a directory
full of task files; when the runner runs it fires everything
due, asynchronously, and ends. tasks that need to report back do
so through bidipoqo; tasks that don't are fire-and-forget. an
orchestrator keeps the records so oz can ask tacitus, tacitus
asks the system, and the answer comes from records, not memory.
the split rule from the same night: tasks involving judgment
inside muse require an agent; everything else automates on the
system itself. this spec is the system-itself half.

## shape

```
~/tasks.d/
  wiki-corpus-publish.json     task files (below)
  casu-maintenance.json
  ...
~/tasks.d/state/
  <task>.json                  last run, next due, counters
  runs/<task>/<run-id>.json    run records (receipts)
  runs/<task>/<run-id>.log     captured output tail
  locks/<task>.lock            overlap guard
  heartbeat.json               runner last tick
```

the registry is the directory listing. adding a task is adding
a file; removing is deleting it; no runner code change, no unit
files, no cron registration. the runner discovers tasks by
scanning `~/tasks.d/*.json` each tick and validates each before
considering it due. an invalid task file is skipped and
recorded, never fatal to other tasks — one broken task must not
stop the runner, which is the whole point of consolidating.

home, not workspace: tasks are estate infrastructure, not a
project; `~/tasks.d/` sits beside `~/hooks/` in the persistent
layer and survives vm replacement untouched. runner code lives
in this repo (`task-runner/` beside the spool-router), installed
to `~/.local/bin/task-runner` by the same reinstall pattern as
casu-shell.

## task file format

```json
{
  "name": "wiki-corpus-publish",
  "version": 1,
  "enabled": false,
  "owner": "living-wiki",
  "command": ["bun", "/home/hatch/workspace/living-wiki/publish.js"],
  "cwd": "/home/hatch/workspace/living-wiki",
  "env": {},
  "schedule": { "kind": "interval", "every_secs": 3600 },
  "timeout_secs": 600,
  "overlap": "skip",
  "report": "failure-only",
  "report_when": null,
  "max_runs_per_day": 30
}
```

fields:

- `name` — identity; state, records, locks key off it. must
  match filename stem.
- `enabled` — new tasks start disabled, mirroring hooks and
  router handlers. a task's first real run is never its first
  test: `casu tasks run <name> --dry` (validate + show command,
  no execute), then a manual `casu tasks run <name>`, then
  enable. half-written tasks never fire.
- `owner` — project/property the task serves, for status
  grouping and registry cross-reference. free text, casu
  registry name preferred.
- `command` — argv array, exec'd directly, no shell. a task
  that wants shell features names `["bash", "-lc", "..."]`
  explicitly; the runner never invents a shell. this keeps
  quoting and injection surface at zero: task files are ours,
  local directory trust, same argument as router manifests —
  anything that can write `~/tasks.d/` already has home write.
- `cwd`, `env` — explicit, default cwd `~`, env inherits
  runner's minus secrets. tasks run without connector
  credentials, same constraint as hook scripts; a task needing
  a credential gets it through its own project's established
  route, never through the task file.
- `schedule` — one of:
  - `interval`: `every_secs`, due when last start + interval
    ≤ now. minimum 60s; sub-minute pollers are hooks or
    dedicated timers, not tasks.
  - `daily`: `time` "HH:MM", `timezone` (default
    America/Chicago). due once per local day at/after time.
  - `weekly`: `dow` + `time` + `timezone`.
  - `on-boot`: due once per runner-host boot (vm replacement
    counts), for reconciler-shaped tasks.
  no cron-expression syntax. the audit's script lane needs
  interval/daily/weekly and nothing else; a task needing
  fancier timing is a sign it wants judgment or a real timer.
- `timeout_secs` — hard kill after this (process group, TERM
  then KILL after grace). default 600, max 3600. a hung task
  is a failed run with a record, never a wedged runner.
- `overlap` — what happens when due while previous run still
  going: `skip` (default; record skipped-due), `queue-one`
  (run once more immediately after), never `parallel` for the
  same task. different tasks always run concurrently.
- `report` — bidipoqo reporting mode:
  - `failure-only` (default): success is a receipt in state;
    failure/timeout submits a bidipoqo job with run record +
    output tail.
  - `always`: every completion submits a bidipoqo job. for
    tasks whose output is the point (counts, digests a script
    computed but an agent should relay).
  - `never`: fire-and-forget. receipt still written; silence
    even on failure. only for tasks whose failure is genuinely
    nobody's business — expect this to be rare and questioned.
- `report_when` — optional threshold predicate over the run's
  captured json stdout, for casu-maintenance-shaped tasks:
  report if named conditions hold even on exit 0. shape:
  list of `{path, op, value}` checks against parsed stdout
  json; unparseable stdout with `report_when` set is itself
  reportable. this is where the audit's "threshold checks on
  json" live, declared in the task file instead of an agent
  prompt.
- `max_runs_per_day` — circuit breaker, same as router
  handlers. a task exceeding it stops firing and reports once.
  protects against a task file with a typo'd interval becoming
  a fork bomb with receipts.

## runner tick

one tick does: scan + validate task files, compute due set,
fire each due task as a detached child process, write
started-records, reap finished children from previous ticks
(records for runs this tick didn't start are finalized by
whichever tick observes the exit), check missing receipts,
write heartbeat, exit. the tick itself is seconds; tasks run
async beyond it. oz's shape exactly: fire everything due, end.

tick mechanism: systemd timer, 60s, `task-runner tick`. not a
hook — the runner needs no agent wake to do its job, and
spending hook wakes on scheduling would re-couple the thing
we're decoupling. not an agent cron — that's the cost being
removed. the timer is the one bespoke unit left, and it is
reconciled like the others: units source in
`~/workspace/systemd-timers/`, `install.sh` re-applies after vm
replacement, and the casu-shell-retention hook already runs
that install on drift. worst case after replacement: tasks
pause until retention heals (≤5 min observed dec 29), then
missed-run policy applies. the runner also self-checks: a tick
that finds its own timer missing from systemd records that in
heartbeat for the watchdog, it does not try to reinstall
itself — healing is the retention hook's job, one healer.

concurrency: tick takes a global lock (flock on
`state/runner.lock`); a second tick while one runs exits
immediately. per-task lock files guard overlap across ticks
and manual runs. child processes are spawned detached with
output to the run log; the runner never waits on a task.

## due calculation and missed runs

state per task records last scheduled slot, last start, last
finish, last status. due means: now ≥ next slot computed from
schedule and last slot — slots are schedule-anchored, not
completion-anchored, so a slow run doesn't drift the cadence.

missed-run policy: **run once, late, never catch up in bulk.**
if the runner was down across three hourly slots, the task
fires once on recovery and the record says `missed_slots: 3`.
bulk catch-up is how a recovering system stampedes itself;
these are maintenance tasks, the latest run subsumes the
missed ones. a task where every slot matters (none in the
audit) doesn't belong here. daily/weekly tasks missed by more
than their period still run once late — a daily collect that
didn't happen yesterday is still worth doing today — unless
`skip_if_late_secs` is set in the task file.

clock: all slot math in the task's timezone via the runtime's
tz database; state stores epoch + iso. dst transitions produce
at most one early/late slot, recorded as such, not a special
case in code.

## run records and receipts

every run ends with a record, atomic write:

```json
{
  "task": "wiki-corpus-publish",
  "run_id": "20261229T213000-8f3a",
  "slot": "2026-12-29T21:00:00-06:00",
  "started_at": "...", "finished_at": "...",
  "duration_secs": 4.2,
  "status": "ok | failed | timeout | skipped-overlap | killed",
  "exit_code": 0,
  "missed_slots": 0,
  "output_tail": "last ~4kb of stdout+stderr",
  "reported": "none | bidipoqo:<job-id>"
}
```

records are the orchestrator's memory. retention: last 200
records per task or 30 days, whichever larger; logs pruned
with records. failures.log from the dec 29 timers folds in
here: those timers become tasks (or stay timers with their
failures wrapped as spool-drop events to the router's
`timer-failure` handler — migration decides per timer), and
either way failure surfacing stops being a log nobody reads.

missing-receipt detection: a started-record with no finish
after `timeout_secs` + grace means the child died unobserved
or the vm replaced mid-run. next tick finalizes it as
`killed`, reports per task's report mode. silence is
distinguishable from health because every start owes a finish.

## orchestrator status and casu verb

the runner is queryable without an agent in the loop:

- `task-runner status [--json]` — every task: enabled, next
  due, last run status/duration, running now?, failure streak.
- `task-runner list`, `task-runner run <name> [--dry]`,
  `task-runner enable|disable <name>`,
  `task-runner history <name> [-n 20]`.
- casu verb wrapping it, per estate rule that anything wired
  into a property gets a casu verb: `casu tasks status|list|
  run|history`. oz asks tacitus, tacitus runs `casu tasks
  status`, answer from records.

status also feeds doctor: runner heartbeat age, tasks in
failure streak ≥3, circuit breakers tripped. a dead runner
looks like a quiet estate; heartbeat in doctor is what makes
absence visible, same dead-man's switch as the router. exactly
one watchdog reads it — doctor/maintenance, not a new poller.

## bidipoqo reporting contract

report submission is a bidipoqo freeform job through its
existing signed front door (local publisher, per
custom.bidipoqo connector): message names task, status, slot,
duration, exit code, output tail, record path, and what the
woken agent should do — default: relay failure to the task
owner's chat surface / main if none, attempt no fix beyond
what the task file declares. tasks may declare `report_to`
(chat id or surface name) and `report_prompt` (extra standing
instructions) in the task file; absent those, defaults apply.

reporting is itself receipted: `reported: bidipoqo:<job-id>`
in the run record. a report submission that fails (bidipoqo
down) retries next tick up to 3 times, then records
`report_failed` — which doctor surfaces, since a failure
nobody heard about is the failure mode this whole design
exists to kill. `always` mode tasks are bounded by
`max_runs_per_day` like everything else; bidipoqo wakes are
agent runs and count honestly against the budget whether or
not the cap meters them.

## failure escalation

- failure streak per task in state. streak ≥3: report
  escalates wording (third consecutive failure, first failure
  time, last success) even in `failure-only` mode — actually
  especially there.
- circuit breaker (`max_runs_per_day`) trip: one report, task
  stops firing until next day or manual enable. never silent.
- runner-level: heartbeat stale >5 min in doctor = runner or
  timer dead; retention hook heals units, doctor names it.
- no auto-retry of failed tasks beyond next scheduled slot.
  retry logic belongs in the task command if it belongs
  anywhere; the runner's job is records and reporting, not
  making flaky tasks look reliable.

## migration

from the audit, safest first, each step verifiable, agent cron
removed only after the task version has run clean on schedule
and a synthetic failure has produced its bidipoqo report:

1. **first entries** (~27/day freed): wiki-corpus-publish
   (hourly), lyric-video-timings-ci, tunes-add-rebuild,
   hn/lyrics artifact-action invocations. pure fixed commands.
   proves runner + receipts + failure reporting + status verb.
2. **casu-maintenance-hourly** (24/day): port report conditions
   to `report_when` thresholds + snapshot-commit rule into the
   command script. biggest win, done after runner proven.
   note: maintenance currently also surfaces other things
   (failures.log check was proposed); those become doctor
   inputs or their own tasks, not hidden passengers.
3. **queue-card-refresh** (24/day): not a task — detector hook
   per audit, wake on drive change only. listed here so the
   trio's third leg isn't lost; it belongs to spool-router
   migration, not this runner.
4. **daily script lane**: aws-budget-collect (report_when
   problem-diff), wanderlust-sync, casu-export-weekly.
   muse-dash-refresh: verify residue first, retire or task.
5. **dec 29 systemd timers**: panel-actions (2m) and watchdogs
   (5m) stay timers — cadence below task minimum and they're
   proven; their failures route via router `timer-failure`.
   stems-ingest (30m) may become a task for the receipts.
   casu-shell-ensure stays timer+hook; it is the healer, it
   does not get healed by the thing it heals.

end state per audit: scheduled agent runs ~110.8 → ~32/day,
agent load = corner + judgment. script lane runs on the
system, reporting through bidipoqo only when a human-shaped
decision or relay is needed.

## budget accounting

- runner ticks: systemd, free. task executions: system
  processes, free. status queries: local, free.
- bidipoqo reports: agent wakes. `failure-only` steady state
  is near zero; `always` tasks are priced at their cadence and
  capped by `max_runs_per_day`. sum of `always` cadences +
  expected failures is the number to keep honest against the
  200/day cap alongside agent lane ~24 + corner ~41.
- the runner must never become a way to launder agent work
  off the meter: a task whose command spawns an agent is an
  agent cron with extra steps and belongs in the agent lane,
  priced. task files declare `spawns_agent: true` if they do,
  and status counts those runs against budget visibly.

## language

javascript (bun), per estate rule: js runtime where possible,
go only where compiled-binary benefits are the point. the
runner is file scanning, process spawning, json state — no
binary benefit; bun is already the casu runtime, so the casu
verb and runner share code. single file plus tests, no
dependencies beyond bun stdlib.

## rollback

per task: re-enable the agent cron (kept disabled, not
deleted, until task version proven a week), disable task file.
whole runner: disable timer; tasks stop, records remain,
nothing else depends on it until migration step 2. no task
migration deletes its cron body until proven — bodies are the
rollback.

## open questions

- task file format: json (this spec) vs js modules
  (programmatic, hyperlane-style, like essay-builder
  manifests). json is dumber and inspectable; js allows
  computed schedules. proposed json until a task needs more.
- `report_when` predicate richness: path/op/value checks vs a
  small js expression. proposed checks only; expressions are
  code hiding in config.
- tick cadence 60s vs 30s: due latency vs noise. proposed 60s;
  nothing in script lane is latency-sensitive.
- does `casu tasks` live in casu core or as a vendored module
  from this repo? proposed vendored, per casu plug-in shape.

## refinements (oz, dec 29 2026 evening seq)

- **composition**: a task's run section may reference other tasks.
  composite = orchestration: children parallel or sequence,
  composite receipt pending until children settle, Promise.all
  rollup (resolve all-ok, reject on any failure with child
  receipts attached). cycle detection at load, depth cap 5.
  cadence may live on composite with children unscheduled
  (reachable only via reference), or children standalone.
- **dynamic dispatch**: core schema strict (name, schedule,
  report, timeout, receipts — runner-owned, validated), edges
  free (task-private metadata passed through untouched). no task
  types, no dispatch table in runner code. a task is a script
  (the task is the code) or a manifest referencing a directory
  whose metadata names scripts to run. new kinds = new
  directories, not runner edits.
- **promise receipts**: receipt written pending at start with
  detail available then; partial updates as async work reports;
  resolved on success, rejected on failure/timeout. status reads
  current promise state. bidipoqo reporting = then/catch
  handlers declared in task file. summary required.
- **signal/witness layers**: task traps TERM/INT/HUP, settles
  gracefully, cleans up. KILL/segfault uncatchable inside —
  runner parent waitpid reaps and settles with cause. runner
  itself dying: next incarnation tick-scans pending receipts
  with dead pids and rejects them. every death has a witness.
- **dumb supervisor**: runner has no state of its own; it records
  state of things it handles, routes, reaps, fires due. restart
  plain (systemd), re-reads records, resumes. judgment lives in
  tasks and report handlers, never supervisor.
