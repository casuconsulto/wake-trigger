// slice 5: doctor checks on synthetic bad state + rollback proof
// (criterion 12: edge removed + clock restored fires on schedule).
import { test, expect } from "bun:test";
import { Scheduler, emptyStore } from "../scheduler.mjs";
import { doctorChecks } from "../doctor.mjs";

const T0 = Date.parse("2027-01-02T00:00:00Z");
const iso = (t) => new Date(t).toISOString();

test("doctor: healthy status, no findings", () => {
  const s = new Scheduler(emptyStore(), { now: () => T0 });
  s.registerUnit({ name: "root", schedule: { kind: "daily", time: "05:27" },
    needs: ["script"], expected_duration_secs: 60 });
  s.tick(T0);
  const st = s.status(T0); st.events = []; // missed slot fired; not doctor subject
  st.subscribers = [{ id: "vm", capabilities: ["script"],
    last_seen: iso(T0) }];
  expect(doctorChecks(st, { nowMs: T0 })).toEqual([]);
  expect(st.progress.ticks).toBeGreaterThan(0);
  expect(st.progress.last_tick_at).toBe(iso(T0));
});

test("doctor: wedged scheduler, tick counter stuck / last tick old", () => {
  const st = { at: iso(T0), next_deadline: iso(T0 + 60000),
    progress: { ticks: 5, last_tick_at: iso(T0 - 600000) },
    units: [], events: [], subscribers: [] };
  const f = doctorChecks(st, { nowMs: T0 });
  expect(f.some(x => x.check === "scheduler-wedged")).toBe(true);
  const stuck = doctorChecks(
    { ...st, progress: { ticks: 5, last_tick_at: iso(T0) } },
    { nowMs: T0, priorProgress: { ticks: 5 },
      priorAtMs: T0 - 600000 });
  expect(stuck.some(x => x.check === "scheduler-wedged")).toBe(true);
});

test("doctor: blocked past deadline, unacked aging, stale subscriber", () => {
  const st = { at: iso(T0), next_deadline: iso(T0 + 60000),
    progress: { ticks: 9, last_tick_at: iso(T0) },
    units: [{ name: "scan", enabled: true,
      blocked: [{ unit: "backup", reason: "rejected",
        deadline_secs: 86400 }],
      blocked_since: iso(T0 - 90000000) }],
    events: [{ id: "ev1", unit: "scan", status: "queued",
      created_at: iso(T0 - 7200000), blocked_no_advertiser: true }],
    subscribers: [{ id: "vm-agent-dispatcher",
      capabilities: ["agent"], last_seen: iso(T0 - 3600000) }] };
  const checks = doctorChecks(st, { nowMs: T0 }).map(f => f.check);
  expect(checks).toContain("blocked-past-deadline");
  expect(checks).toContain("unacked-events-aging");
  expect(checks).toContain("subscriber-stale");
});

test("doctor: unavailable is a finding, never empty-healthy", () => {
  expect(doctorChecks({ ok: false, error: "status 503" })[0].check)
    .toBe("scheduler-unavailable");
});

test("rollback: edge removed + clock restored fires on schedule", () => {
  let now = T0;
  const s = new Scheduler(emptyStore(), { now: () => now });
  s.registerUnit({ name: "chat-backup", kind: "agent",
    agent: { instructions: "backup" }, needs: ["agent"],
    schedule: { kind: "daily", time: "05:27",
      timezone: "America/Chicago" },
    expected_duration_secs: 3600,
    outputs: { "backup.manifest@1": { type: "string" } } });
  s.registerUnit({ name: "wiki-candidates-scan", kind: "agent",
    agent: { instructions: "scan" }, needs: ["agent"],
    expected_duration_secs: 3600,
    depends_on: [{ unit: "chat-backup",
      requires: ["backup.manifest@1"] }] });
  // graph live: scan blocked, no clock, does not fire
  let r = s.tick(now);
  expect(r.fired).not.toContain("wiki-candidates-scan");
  // rollback move: remove edge, restore scan clock 13:52 daily,
  // disable graph root. scan must fire on its restored schedule.
  s.registerUnit({ name: "chat-backup", kind: "agent",
    agent: { instructions: "backup" }, needs: ["agent"],
    enabled: false, expected_duration_secs: 3600,
    outputs: { "backup.manifest@1": { type: "string" } } });
  s.registerUnit({ name: "wiki-candidates-scan", kind: "agent",
    agent: { instructions: "scan" }, needs: ["agent"],
    expected_duration_secs: 3600,
    schedule: { kind: "daily", time: "13:52",
      timezone: "America/Chicago" } });
  now = Date.parse("2027-01-02T19:53:00Z"); // 13:53 CST
  r = s.tick(now);
  expect(r.fired).toContain("wiki-candidates-scan");
  const ev = s.store.events.find(e => e.unit === "wiki-candidates-scan");
  expect(ev.status).toBe("queued");
  expect(ev.reason).toBe("schedule");
});
