// task flows slice 2: ec2 scheduler + durable ack queue.
// resident process blocks to earliest deadline (server.mjs owns
// the timer); this core is pure-ish state machine over a persisted
// JSON store, clock injected for tests. semantics from graph.mjs,
// shared with vm task-runner — no second semantics.
import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { dirname } from "node:path";
import { randomUUID } from "node:crypto";
import { depsOf, validateFlowDecl, graphErrors, assess, applyConsumed,
  outputProblems, offsetSecs, typeOk } from "./graph.mjs";

const iso = (t) => new Date(t).toISOString();
export const DEFAULT_EXPECTED_SECS = 300;
export const WATCHDOG_SECS = 60;

export function emptyStore() {
  return { version: 1, units: {}, unit_state: {}, settlements: {},
    events: [], subscribers: {}, duplicates: [], escalations: [],
    budget: { agent_runs_total: 0, agent_retries_total: 0,
      by_day: {}, by_unit: {} },
    progress: { ticks: 0, last_tick_at: null, events_created: 0,
      acks: 0, redeliveries: 0, escalations: 0 } };
}
export function loadStore(path) {
  if (!path || !existsSync(path)) return emptyStore();
  return { ...emptyStore(), ...JSON.parse(readFileSync(path, "utf8")) };
}
export function saveStore(path, store) {
  if (!path) return;
  mkdirSync(dirname(path), { recursive: true });
  const tmp = path + ".tmp";
  writeFileSync(tmp, JSON.stringify(store, null, 2));
  renameSync(tmp, path);
}

export function validateUnitDecl(u) {
  if (!u || typeof u !== "object" || Array.isArray(u)) return "unit must be an object";
  if (!u.name || typeof u.name !== "string" || !/^[a-z0-9][a-z0-9-]*$/.test(u.name)) return "unit name slug required";
  // payload trust: registered unit + validated args only. a unit
  // declaration never carries executable payload from the wire.
  for (const k of ["command", "shell", "script", "run", "exec", "argv"])
    if (k in u) return `unit declaration must not carry ${k}: registered unit + validated args only`;
  if (u.schedule) {
    const k = u.schedule.kind;
    if (!["interval", "daily", "weekly"].includes(k)) return "bad schedule kind";
    if (k === "interval" && !(u.schedule.every_secs >= 1)) return "interval every_secs >= 1";
    if ((k === "daily" || k === "weekly") && !/^\d{2}:\d{2}/.test(u.schedule.time || "")) return "schedule time HH:MM";
  }
  return validateFlowDecl(u);
}

export function validateArgs(unit, args) {
  args = args || {};
  if (typeof args !== "object" || Array.isArray(args)) return "args must be an object";
  for (const k of Object.keys(args)) {
    if (["command", "shell", "script", "exec", "argv"].includes(k))
      return `arg ${k} refused: arbitrary payloads are not a dispatch mode`;
    if (!unit.args || !(k in unit.args)) return `unknown arg: ${k}`;
    if (!typeOk(args[k], unit.args[k].type)) return `arg ${k} wrong type: expected ${unit.args[k].type}`;
  }
  for (const [k, decl] of Object.entries(unit.args || {}))
    if (decl.required && args[k] === undefined) return `missing required arg: ${k}`;
  return null;
}

function tzSlot(tnow, h, m, tz) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US",
    { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })
    .formatToParts(new Date(tnow)).map(p => [p.type, p.value]));
  const asUTC = Date.UTC(+parts.year, +parts.month - 1, +parts.day,
    +parts.hour % 24, +parts.minute, +parts.second);
  const offset = asUTC - Math.floor(tnow / 1000) * 1000;
  return Date.UTC(+parts.year, +parts.month - 1, +parts.day, h, m) - offset;
}

// next slot strictly after lastSlot (or first slot <= now when never
// fired and due). returns {slot_ms, due:boolean} — missed slots
// collapse: slot_ms is the latest slot <= now when due (fires once).
export function slotInfo(unit, state, nowMs) {
  const sch = unit.schedule; if (!sch) return null;
  const off = offsetSecs(unit) * 1000;
  const last = state.last_slot_ms || 0;
  if (sch.kind === "interval") {
    const period = sch.every_secs * 1000;
    // slots at off + k*period (epoch-anchored, offset staggers)
    const latest = off + Math.floor((nowMs - off) / period) * period;
    if (latest > last && latest <= nowMs) return { slot_ms: latest, due: true };
    const next = latest > nowMs ? latest : latest + period;
    return { slot_ms: Math.max(next, last + period), due: false };
  }
  const [h, m] = sch.time.split(":").map(Number);
  let slot = tzSlot(nowMs, h, m, sch.timezone || "America/Chicago") + off;
  const step = sch.kind === "daily" ? 86400000 : 7 * 86400000;
  if (sch.kind === "weekly") {
    const dow = ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"].indexOf(sch.dow || "Mon");
    while (new Date(slot).getDay() !== dow) slot -= 86400000;
  }
  while (slot > nowMs) slot -= step;
  // slot = latest slot <= now
  if (slot > last) return { slot_ms: slot, due: true };
  return { slot_ms: slot + step, due: false };
}

export class Scheduler {
  constructor({ storePath = null, store = null, now = () => Date.now(),
      onEscalation = null } = {}) {
    this.storePath = storePath;
    this.store = { ...emptyStore(), ...(store || loadStore(storePath)) };
    this.store.budget = { ...emptyStore().budget, ...(this.store.budget || {}) };
    this.now = now;
    this.onEscalation = onEscalation; // ping sink; tests stub it
    this.waiters = new Set(); // long-poll wake callbacks
  }
  save() { saveStore(this.storePath, this.store); }
  wake() { for (const w of [...this.waiters]) { this.waiters.delete(w); w(); } }
  unitsMap() { return new Map(Object.entries(this.store.units)); }
  stateOf(name) {
    if (!this.store.unit_state[name])
      this.store.unit_state[name] = { task: name, consumed: {}, watermarks: {}, sequence: 0 };
    return this.store.unit_state[name];
  }
  receiptsOf(name) {
    return (this.store.settlements[name] || [])
      .slice().sort((a, b) => (a.sequence || 0) - (b.sequence || 0));
  }
  invalidSet() {
    const bad = graphErrors(this.unitsMap());
    return { bad, invalid: new Set(bad.keys()) };
  }

  registerUnit(unit) {
    const err = validateUnitDecl(unit);
    if (err) return { ok: false, error: err };
    const candidate = new Map(this.unitsMap());
    candidate.set(unit.name, { enabled: true, ...unit });
    const bad = graphErrors(candidate);
    if (bad.has(unit.name)) return { ok: false, error: bad.get(unit.name).join("; ") };
    this.store.units[unit.name] = { enabled: true, ...unit };
    this.stateOf(unit.name);
    this.save(); this.wake();
    return { ok: true, unit: unit.name, offset_secs: offsetSecs(unit) };
  }

  enqueue(unitName, { args = {}, consumed = null, stale = false, slot_ms = null, reason = "manual",
      retry_attempt = 0, not_before_ms = null, parent_event = null } = {}) {
    const unit = this.store.units[unitName];
    if (!unit) return { ok: false, error: `unregistered unit: ${unitName}` };
    const argErr = validateArgs(unit, args);
    if (argErr) return { ok: false, error: argErr };
    // dedupe: same unit+slot already queued/leased/acked = same event
    if (slot_ms !== null) {
      const dup = this.store.events.find(e => e.unit === unitName && e.slot_ms === slot_ms);
      if (dup) return { ok: true, event: dup, deduped: true };
    }
    const kind = unit.kind || "script";
    const needs = [...new Set([...(unit.needs || []),
      ...(kind === "agent" ? ["agent"] : [])])];
    const consumed_receipts = {};
    for (const [up, c] of Object.entries(consumed || {})) {
      const r = this.receiptsOf(up).find(x => x.sequence === c.sequence);
      if (r) consumed_receipts[up] = { sequence: r.sequence, run_id: r.run_id,
        status: r.status, summary: r.summary, outputs: r.outputs || {} };
    }
    const ev = { id: randomUUID(), run_id: randomUUID(), unit: unitName,
      kind, args, reason, needs, status: "queued",
      created_at: iso(this.now()), slot_ms, retry_attempt,
      not_before_ms, parent_event,
      ...(consumed ? { consumed, consumed_receipts } : {}),
      ...(stale ? { stale: true } : {}),
      attempts: 0, lease: null, ack: null, dispatch: null };
    this.store.events.push(ev);
    this.store.progress = { ticks: 0, last_tick_at: null,
      events_created: 0, acks: 0, redeliveries: 0, escalations: 0,
      ...(this.store.progress || {}) };
    this.store.progress.events_created++;
    this.save(); this.wake();
    return { ok: true, event: ev };
  }

  // one scheduler pass: expire leases, fire due roots, fire ready
  // downstreams, record blocked. returns summary; idempotent.
  tick(nowMs = this.now()) {
    const fired = [], blocked = [], expired = [], escalations = [];
    this.store.progress = { ticks: 0, last_tick_at: null,
      events_created: 0, acks: 0, redeliveries: 0, escalations: 0,
      ...(this.store.progress || {}) };
    this.store.progress.ticks++;
    this.store.progress.last_tick_at = iso(nowMs);
    // prune subscribers unseen >1h: one-off probes age out,
    // doctor stale check (300s) catches recent deaths first.
    for (const [id, sub] of Object.entries(this.store.subscribers))
      if (sub.last_seen && nowMs - Date.parse(sub.last_seen) > 3600000)
        delete this.store.subscribers[id];
    for (const ev of this.store.events) {
      if (ev.status === "leased" && ev.lease && nowMs > ev.lease.expires_ms) {
        ev.status = "queued"; expired.push(ev.id);
        ev.lease = null; ev.redeliveries = (ev.redeliveries || 0) + 1;
        this.store.progress.redeliveries++;
      }
    }
    const { invalid } = this.invalidSet();
    const tasks = this.unitsMap();
    for (const unit of tasks.values()) {
      if (!unit.enabled || invalid.has(unit.name)) continue;
      const st = this.stateOf(unit.name);
      const deps = depsOf(unit);
      if (deps.length) {
        let a = assess(unit, tasks, invalid, st, (n) => this.receiptsOf(n));
        while (a.skips.length) {
          for (const sk of a.skips)
            applyConsumed(st, { [sk.unit]: { sequence: sk.sequence, run_id: sk.run_id, subsumed: [], subsumed_count: 0, skipped: true } });
          a = assess(unit, tasks, invalid, st, (n) => this.receiptsOf(n));
        }
        if (!a.ready) {
          if (!st.blocked_since_ms) st.blocked_since_ms = nowMs;
          st.blocked = a.blocked;
          blocked.push({ unit: unit.name, blocked: a.blocked });
          // escalation: one ping per blocked episode past deadline,
          // naming upstream failure; never repeated nagging.
          const deadlineSecs = Math.min(...a.blocked.map(b => b.deadline_secs || 86400));
          if (nowMs >= st.blocked_since_ms + deadlineSecs * 1000 &&
              st.escalated_for_ms !== st.blocked_since_ms) {
            st.escalated_for_ms = st.blocked_since_ms;
            const esc = { id: randomUUID(), unit: unit.name,
              blocked: a.blocked, blocked_since: iso(st.blocked_since_ms),
              deadline_secs: deadlineSecs, at: iso(nowMs),
              status: "pending", ping: null };
            this.store.escalations.push(esc);
            this.store.progress.escalations++;
            escalations.push(esc);
            if (this.onEscalation) {
              try { esc.ping = this.onEscalation(esc) || { sink: "callback" };
                esc.status = "pinged"; }
              catch (e) { esc.ping = { error: String(e.message || e) }; }
            }
          }
          continue;
        }
        // already queued/leased for this consumption? don't double-fire
        const key = JSON.stringify(a.consumed);
        const inflight = this.store.events.some(e => e.unit === unit.name &&
          (e.status === "queued" || e.status === "leased") &&
          JSON.stringify(e.consumed || null) === key);
        if (inflight) continue;
        if (unit.schedule && unit.clock === "floor") {
          const info = slotInfo(unit, st, nowMs);
          if (!info?.due) { blocked.push({ unit: unit.name, blocked: [{ reason: "clock-floor" }] }); continue; }
          st.last_slot_ms = info.slot_ms;
        }
        st.blocked = []; st.blocked_since_ms = null; st.escalated_for_ms = null;
        const r = this.enqueue(unit.name, { consumed: a.consumed, stale: a.stale, reason: "dependency" });
        if (r.ok && !r.deduped) fired.push(unit.name);
        continue;
      }
      if (!unit.schedule) continue;
      const info = slotInfo(unit, st, nowMs);
      if (info?.due) {
        st.last_slot_ms = info.slot_ms; // missed slots collapse to one
        const r = this.enqueue(unit.name, { slot_ms: info.slot_ms, reason: "schedule" });
        if (r.ok && !r.deduped) fired.push(unit.name);
      }
    }
    this.save();
    if (fired.length || expired.length || escalations.length) this.wake();
    return { fired, blocked, expired, escalations, at: iso(nowMs) };
  }

  // earliest future deadline: next slot, lease expiry, watchdog cap.
  nextDeadlineMs(nowMs = this.now()) {
    let next = nowMs + WATCHDOG_SECS * 1000;
    for (const unit of this.unitsMap().values()) {
      if (!unit.enabled || !unit.schedule) continue;
      if (depsOf(unit).length && unit.clock !== "floor") continue;
      const info = slotInfo(unit, this.stateOf(unit.name), nowMs);
      if (info) next = Math.min(next, info.due ? nowMs : info.slot_ms);
    }
    for (const ev of this.store.events) {
      if (ev.status === "leased" && ev.lease) next = Math.min(next, ev.lease.expires_ms);
      if (ev.status === "queued" && ev.not_before_ms && ev.not_before_ms > nowMs)
        next = Math.min(next, ev.not_before_ms);
    }
    for (const unit of this.unitsMap().values()) {
      const st = this.stateOf(unit.name);
      if (st.blocked_since_ms && st.escalated_for_ms !== st.blocked_since_ms &&
          st.blocked?.length) {
        const d = Math.min(...st.blocked.map(b => b.deadline_secs || 86400));
        next = Math.min(next, st.blocked_since_ms + d * 1000);
      }
    }
    return next;
  }

  subscribe(id, capabilities) {
    this.store.subscribers[id] = { id, capabilities: capabilities || [],
      last_seen: iso(this.now()) };
    this.save();
    return this.store.subscribers[id];
  }
  advertiserFor(ev) {
    return Object.values(this.store.subscribers).some(s =>
      (ev.needs || []).every(c => (s.capabilities || []).includes(c)));
  }

  // claim next queued event whose needs the subscriber advertises.
  claim(subscriberId, capabilities, { kinds = null } = {}) {
    this.subscribe(subscriberId, capabilities);
    this.tick();
    const nowMs = this.now();
    for (const ev of this.store.events) {
      if (ev.status !== "queued") continue;
      if (ev.not_before_ms && nowMs < ev.not_before_ms) continue;
      if (kinds && !kinds.includes(ev.kind || "script")) continue;
      if (!(ev.needs || []).every(c => (capabilities || []).includes(c))) continue;
      const unit = this.store.units[ev.unit];
      const leaseSecs = 2 * (unit?.expected_duration_secs || DEFAULT_EXPECTED_SECS);
      ev.status = "leased"; ev.attempts++;
      ev.lease = { subscriber: subscriberId, claimed_ms: nowMs,
        expires_ms: nowMs + leaseSecs * 1000, lease_secs: leaseSecs,
        heartbeats: 0 };
      this.save();
      return { ok: true, event: ev, lease_secs: leaseSecs };
    }
    return { ok: true, event: null };
  }

  // agent dispatch recorded after bidipoqo submit succeeds:
  // budget counts graph-triggered agent runs incl. retries, once
  // per claim attempt (redelivery that re-wakes counts again).
  recordDispatch(eventId, subscriberId, dispatch = {}) {
    const ev = this.store.events.find(e => e.id === eventId);
    if (!ev) return { ok: false, error: "unknown event" };
    if (ev.status !== "leased" || ev.lease?.subscriber !== subscriberId)
      return { ok: false, error: "not leased to this subscriber" };
    if (ev.dispatch?.attempt === ev.attempts)
      return { ok: true, duplicate: true, event: ev, budget: this.store.budget };
    ev.dispatch = { ...dispatch, attempt: ev.attempts, at: iso(this.now()) };
    if ((ev.kind || "script") === "agent") {
      const b = this.store.budget;
      const day = iso(this.now()).slice(0, 10);
      b.agent_runs_total++;
      if (ev.retry_attempt > 0) b.agent_retries_total++;
      b.by_day[day] = (b.by_day[day] || 0) + 1;
      b.by_unit[ev.unit] = (b.by_unit[ev.unit] || 0) + 1;
    }
    this.save();
    return { ok: true, event: ev, budget: this.store.budget };
  }

  // dispatch failed before wake: back to queue, no settlement,
  // no budget count (recordDispatch never ran).
  release(eventId, subscriberId, reason = "dispatch-failed") {
    const ev = this.store.events.find(e => e.id === eventId);
    if (!ev) return { ok: false, error: "unknown event" };
    if (ev.status !== "leased" || ev.lease?.subscriber !== subscriberId)
      return { ok: false, error: "not leased to this subscriber" };
    ev.status = "queued"; ev.lease = null;
    ev.last_release = { reason, at: iso(this.now()) };
    this.save(); this.wake();
    return { ok: true, event: ev };
  }

  ackEscalation(id, ping = {}) {
    const esc = this.store.escalations.find(e => e.id === id);
    if (!esc) return { ok: false, error: "unknown escalation" };
    if (esc.status === "pinged") return { ok: true, duplicate: true, escalation: esc };
    esc.status = "pinged"; esc.ping = { ...ping, at: iso(this.now()) };
    this.save();
    return { ok: true, escalation: esc };
  }

  heartbeat(eventId, subscriberId) {
    const ev = this.store.events.find(e => e.id === eventId);
    if (!ev) return { ok: false, error: "unknown event" };
    if (ev.status !== "leased" || ev.lease?.subscriber !== subscriberId)
      return { ok: false, error: "not leased to this subscriber" };
    ev.lease.expires_ms = this.now() + ev.lease.lease_secs * 1000;
    ev.lease.heartbeats++;
    this.save();
    return { ok: true, expires_at: iso(ev.lease.expires_ms) };
  }

  // ack settles exactly once; duplicate ack/receipt recorded, ignored.
  ack(eventId, subscriberId, receipt) {
    const ev = this.store.events.find(e => e.id === eventId);
    if (!ev) return { ok: false, error: "unknown event" };
    if (ev.status === "acked") {
      const dup = { event: eventId, unit: ev.unit, subscriber: subscriberId,
        at: iso(this.now()), receipt_run_id: receipt?.run_id || null,
        kind: "duplicate-ack" };
      this.store.duplicates.push(dup); this.save();
      return { ok: true, duplicate: true, event: ev };
    }
    if (!receipt || !["resolved", "rejected"].includes(receipt.status) || !receipt.summary)
      return { ok: false, error: "receipt needs status resolved|rejected and summary" };
    if ((ev.kind || "script") === "agent" && receipt.run_id !== ev.run_id)
      return { ok: false, error: "agent receipt run_id must match dispatched run_id" };
    const unit = this.store.units[ev.unit];
    const st = this.stateOf(ev.unit);
    const seq = Math.max(st.sequence || 0,
      ...(this.store.settlements[ev.unit] || []).map(r => r.sequence || 0)) + 1;
    const problems = receipt.status === "resolved" ? outputProblems(unit, receipt.outputs || {}) : [];
    const settled = { ...receipt, task: ev.unit, sequence: seq,
      status: problems.length ? "rejected" : receipt.status,
      ...(problems.length ? { summary: problems.join("; "), output_problems: problems } : {}),
      outputs: receipt.outputs || {}, event_id: ev.id,
      settled_at: iso(this.now()) };
    (this.store.settlements[ev.unit] ||= []).push(settled);
    st.sequence = seq; st.last_status = settled.status;
    if (ev.consumed) applyConsumed(st, ev.consumed);
    ev.status = "acked"; ev.lease = null;
    this.store.progress = { ticks: 0, last_tick_at: null,
      events_created: 0, acks: 0, redeliveries: 0, escalations: 0,
      ...(this.store.progress || {}) };
    this.store.progress.acks++;
    ev.ack = { subscriber: subscriberId, at: iso(this.now()),
      receipt_run_id: receipt.run_id || null, sequence: seq };
    // script units that internally spend an agent turn (content
    // pull, no judgment) report budget.agent_turns on receipt;
    // counted here so budget never undercounts. agent-kind units
    // already counted at recordDispatch, never double-counted.
    const turns = receipt.budget?.agent_turns;
    if ((ev.kind || "script") !== "agent" &&
        Number.isInteger(turns) && turns > 0 && turns <= 100) {
      const b = this.store.budget;
      const day = iso(this.now()).slice(0, 10);
      b.agent_runs_total += turns;
      b.by_day[day] = (b.by_day[day] || 0) + turns;
      b.by_unit[ev.unit] = (b.by_unit[ev.unit] || 0) + turns;
    }
    // declared retry: graph re-enqueues rejected settlement per
    // policy (attempts = retries after first), backoff via
    // not_before, failure class from receipt contract.
    let retryEvent = null;
    const retry = unit?.retry;
    if (settled.status === "rejected" && retry &&
        (ev.retry_attempt || 0) < (retry.attempts || 0)) {
      const cls = receipt.failure_class ||
        (settled.output_problems?.length ? "permanent" : "permanent");
      const on = retry.on?.length ? retry.on : ["transient"];
      if (on.includes("any") || on.includes(cls)) {
        const r = this.enqueue(ev.unit, { args: ev.args,
          consumed: ev.consumed || null, stale: !!ev.stale,
          reason: "retry", retry_attempt: (ev.retry_attempt || 0) + 1,
          not_before_ms: this.now() + (retry.backoff_secs || 0) * 1000,
          parent_event: ev.id });
        if (r.ok) retryEvent = r.event;
      }
    }
    this.save();
    const tick = this.tick(); // settlement may ready downstreams
    return { ok: true, event: ev, settlement: settled, fired: tick.fired,
      ...(retryEvent ? { retry_event: retryEvent } : {}) };
  }

  // management drill-down: declaration, state, settlements
  // (receipts), events for one unit. null when unknown.
  unitDetail(name, nowMs = this.now()) {
    const unit = this.store.units[name];
    if (!unit) return null;
    const st = this.stateOf(name);
    const { bad } = this.invalidSet();
    return { at: iso(nowMs), unit,
      state: { sequence: st.sequence || 0,
        last_status: st.last_status || null,
        consumed: st.consumed || {}, watermarks: st.watermarks || {},
        blocked: st.blocked || [],
        blocked_since: st.blocked_since_ms ? iso(st.blocked_since_ms) : null },
      errors: bad.get(name) || [],
      settlements: this.receiptsOf(name),
      events: this.store.events.filter(e => e.unit === name) };
  }

  unitDetail(name) {
    const unit = this.store.units[name];
    if (!unit) return null;
    const st = this.status();
    return { ok: true, unit,
      status: st.units.find(u => u.name === name) || null,
      settlements: this.receiptsOf(name).slice(-20),
      events: st.events.filter(e => e.unit === name).slice(-20) };
  }

  status(nowMs = this.now()) {
    const { bad, invalid } = this.invalidSet();
    const tasks = this.unitsMap();
    return {
      service: "task-flows-scheduler", at: iso(nowMs),
      next_deadline: iso(this.nextDeadlineMs(nowMs)),
      units: [...tasks.values()].map(u => {
        const st = this.stateOf(u.name);
        const deps = depsOf(u);
        const a = deps.length ? assess(u, tasks, invalid, st, (n) => this.receiptsOf(n)) : null;
        const info = u.schedule ? slotInfo(u, st, nowMs) : null;
        return { name: u.name, kind: u.kind || "script",
          enabled: !!u.enabled, schedule: u.schedule || null,
          expected_duration_secs: u.expected_duration_secs || null,
          retry: u.retry || null,
          offset_secs: offsetSecs(u), needs: u.needs || [],
          depends_on: deps, outputs: u.outputs || {},
          errors: bad.get(u.name) || [],
          last_sequence: st.sequence || 0, last_status: st.last_status || null,
          retry: u.retry || null,
          expected_duration_secs: u.expected_duration_secs || null,
          last_settlement: this.receiptsOf(u.name).at(-1) || null,
          consumed: st.consumed || {}, watermarks: st.watermarks || {},
          next_due: info && !info.due ? iso(info.slot_ms) : null,
          blocked: a && !a.ready ? a.blocked : [],
          blocked_since: st.blocked_since_ms ? iso(st.blocked_since_ms) : null };
      }),
      events: this.store.events.map(ev => ({
        id: ev.id, run_id: ev.run_id || null, unit: ev.unit,
        kind: ev.kind || "script", status: ev.status, reason: ev.reason,
        retry_attempt: ev.retry_attempt || 0,
        not_before: ev.not_before_ms ? iso(ev.not_before_ms) : null,
        dispatch: ev.dispatch || null,
        needs: ev.needs, attempts: ev.attempts, created_at: ev.created_at,
        slot: ev.slot_ms ? iso(ev.slot_ms) : null,
        lease: ev.lease ? { subscriber: ev.lease.subscriber,
          expires_at: iso(ev.lease.expires_ms), heartbeats: ev.lease.heartbeats } : null,
        blocked_no_advertiser: ev.status === "queued" && !this.advertiserFor(ev),
        ack: ev.ack })),
      budget: this.store.budget,
      progress: this.store.progress || { ticks: 0,
        last_tick_at: null, events_created: 0, acks: 0,
        redeliveries: 0, escalations: 0 },
      escalations: this.store.escalations.slice(-20),
      subscribers: Object.values(this.store.subscribers),
      duplicates: this.store.duplicates.slice(-20),
      counts: { units: tasks.size,
        queued: this.store.events.filter(e => e.status === "queued").length,
        leased: this.store.events.filter(e => e.status === "leased").length,
        acked: this.store.events.filter(e => e.status === "acked").length },
    };
  }
}
