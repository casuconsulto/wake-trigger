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
    events: [], subscribers: {}, duplicates: [] };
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
  constructor({ storePath = null, store = null, now = () => Date.now() } = {}) {
    this.storePath = storePath;
    this.store = store || loadStore(storePath);
    this.now = now;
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

  enqueue(unitName, { args = {}, consumed = null, stale = false, slot_ms = null, reason = "manual" } = {}) {
    const unit = this.store.units[unitName];
    if (!unit) return { ok: false, error: `unregistered unit: ${unitName}` };
    const argErr = validateArgs(unit, args);
    if (argErr) return { ok: false, error: argErr };
    // dedupe: same unit+slot already queued/leased/acked = same event
    if (slot_ms !== null) {
      const dup = this.store.events.find(e => e.unit === unitName && e.slot_ms === slot_ms);
      if (dup) return { ok: true, event: dup, deduped: true };
    }
    const ev = { id: randomUUID(), unit: unitName, args, reason,
      needs: unit.needs || [], status: "queued",
      created_at: iso(this.now()), slot_ms,
      ...(consumed ? { consumed } : {}), ...(stale ? { stale: true } : {}),
      attempts: 0, lease: null, ack: null };
    this.store.events.push(ev);
    this.save(); this.wake();
    return { ok: true, event: ev };
  }

  // one scheduler pass: expire leases, fire due roots, fire ready
  // downstreams, record blocked. returns summary; idempotent.
  tick(nowMs = this.now()) {
    const fired = [], blocked = [], expired = [];
    for (const ev of this.store.events) {
      if (ev.status === "leased" && ev.lease && nowMs > ev.lease.expires_ms) {
        ev.status = "queued"; expired.push(ev.id);
        ev.lease = null; ev.redeliveries = (ev.redeliveries || 0) + 1;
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
        st.blocked = []; st.blocked_since_ms = null;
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
    if (fired.length || expired.length) this.wake();
    return { fired, blocked, expired, at: iso(nowMs) };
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
    for (const ev of this.store.events)
      if (ev.status === "leased" && ev.lease) next = Math.min(next, ev.lease.expires_ms);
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
  claim(subscriberId, capabilities) {
    this.subscribe(subscriberId, capabilities);
    this.tick();
    const nowMs = this.now();
    for (const ev of this.store.events) {
      if (ev.status !== "queued") continue;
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
    ev.ack = { subscriber: subscriberId, at: iso(this.now()),
      receipt_run_id: receipt.run_id || null, sequence: seq };
    this.save();
    const tick = this.tick(); // settlement may ready downstreams
    return { ok: true, event: ev, settlement: settled, fired: tick.fired };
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
        return { name: u.name, enabled: !!u.enabled, schedule: u.schedule || null,
          offset_secs: offsetSecs(u), needs: u.needs || [],
          depends_on: deps, outputs: u.outputs || {},
          errors: bad.get(u.name) || [],
          last_sequence: st.sequence || 0, last_status: st.last_status || null,
          consumed: st.consumed || {}, watermarks: st.watermarks || {},
          next_due: info && !info.due ? iso(info.slot_ms) : null,
          blocked: a && !a.ready ? a.blocked : [],
          blocked_since: st.blocked_since_ms ? iso(st.blocked_since_ms) : null };
      }),
      events: this.store.events.map(ev => ({
        id: ev.id, unit: ev.unit, status: ev.status, reason: ev.reason,
        needs: ev.needs, attempts: ev.attempts, created_at: ev.created_at,
        slot: ev.slot_ms ? iso(ev.slot_ms) : null,
        lease: ev.lease ? { subscriber: ev.lease.subscriber,
          expires_at: iso(ev.lease.expires_ms), heartbeats: ev.lease.heartbeats } : null,
        blocked_no_advertiser: ev.status === "queued" && !this.advertiserFor(ev),
        ack: ev.ack })),
      subscribers: Object.values(this.store.subscribers),
      duplicates: this.store.duplicates.slice(-20),
      counts: { units: tasks.size,
        queued: this.store.events.filter(e => e.status === "queued").length,
        leased: this.store.events.filter(e => e.status === "leased").length,
        acked: this.store.events.filter(e => e.status === "acked").length },
    };
  }
}
