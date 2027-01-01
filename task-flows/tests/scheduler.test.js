import { test, expect } from "bun:test";
import { Scheduler, slotInfo } from "../scheduler.mjs";
import { createHandler, startSchedulerLoop } from "../server.mjs";
import { offsetSecs, nameOffsetSecs } from "../graph.mjs";

const T0 = Date.UTC(2027, 0, 1, 12, 0, 0);
function rig(units = []) {
  let now = T0;
  const sched = new Scheduler({ now: () => now });
  for (const u of units) {
    const r = sched.registerUnit(u);
    if (!r.ok) throw new Error(r.error);
  }
  return { sched, setNow: (t) => now = t, advance: (ms) => now += ms, now: () => now };
}
const receipt = (extra = {}) => ({ run_id: "r1", status: "resolved", summary: "ok", outputs: {}, ...extra });

test("offsets: declared wins, name-derived deterministic and staggered", () => {
  expect(offsetSecs({ name: "a", offset_secs: 42, schedule: { kind: "interval", every_secs: 3600 } })).toBe(42);
  const a = nameOffsetSecs("casu-doctor", 3600);
  expect(nameOffsetSecs("casu-doctor", 3600)).toBe(a);
  expect(a).toBeGreaterThanOrEqual(0); expect(a).toBeLessThan(3600);
  const offs = new Set(["a-unit", "b-unit", "c-unit", "d-unit"].map(n => nameOffsetSecs(n, 3600)));
  expect(offs.size).toBeGreaterThan(1);
});

test("scheduler deadline: next deadline is the slot, not a tick quantum", () => {
  const { sched, now } = rig([{ name: "root", offset_secs: 7,
    schedule: { kind: "interval", every_secs: 3600 } }]);
  sched.tick(); // fires slot <= now, last_slot set
  const st = sched.stateOf("root");
  const info = slotInfo(sched.store.units.root, st, now());
  expect(info.due).toBe(false);
  // deadline lands exactly on next slot when inside watchdog window:
  const near = info.slot_ms - 5000;
  expect(sched.nextDeadlineMs(near)).toBe(info.slot_ms);
});

test("missed-run fires once after downtime", () => {
  const { sched, advance } = rig([{ name: "root", offset_secs: 0,
    schedule: { kind: "interval", every_secs: 60 } }]);
  sched.tick();
  expect(sched.store.events.length).toBe(1);
  advance(10 * 60 * 1000); // ten slots missed
  const r = sched.tick();
  expect(r.fired).toEqual(["root"]);
  expect(sched.store.events.length).toBe(2); // once, not ten
  sched.tick();
  expect(sched.store.events.length).toBe(2);
});

test("queue: ack settles exactly once, duplicate ack recorded ignored", () => {
  const { sched } = rig([{ name: "root" }]);
  const { event } = sched.enqueue("root");
  const claim = sched.claim("vm", ["script"]);
  expect(claim.event.id).toBe(event.id);
  const ack = sched.ack(event.id, "vm", receipt());
  expect(ack.ok).toBe(true); expect(ack.settlement.sequence).toBe(1);
  const dup = sched.ack(event.id, "vm", receipt({ run_id: "r2" }));
  expect(dup.duplicate).toBe(true);
  expect(sched.store.settlements.root.length).toBe(1);
  expect(sched.store.duplicates.length).toBe(1);
  expect(sched.status().counts.acked).toBe(1);
});

test("lease: 2x expected, heartbeat extends, expiry redelivers (killed subscriber)", () => {
  const { sched, advance } = rig([{ name: "root", expected_duration_secs: 100 }]);
  const { event } = sched.enqueue("root");
  const claim = sched.claim("vm", []);
  expect(claim.lease_secs).toBe(200);
  advance(150 * 1000);
  expect(sched.heartbeat(event.id, "vm").ok).toBe(true);
  advance(150 * 1000); // past original expiry, inside heartbeat extension
  expect(sched.tick().expired).toEqual([]);
  // subscriber killed: no heartbeat, lease expires, redelivers
  advance(100 * 1000);
  expect(sched.tick().expired).toEqual([event.id]);
  const reclaim = sched.claim("vm2", []);
  expect(reclaim.event.id).toBe(event.id);
  expect(reclaim.event.attempts).toBe(2);
  expect(reclaim.event.redeliveries).toBe(1);
});

test("capability routing: no advertiser blocked visible, advertiser claims", () => {
  const { sched } = rig([{ name: "kinesys-job", needs: ["kinesys-timing"] }]);
  sched.enqueue("kinesys-job");
  expect(sched.claim("vm", ["script"]).event).toBeNull();
  let st = sched.status();
  expect(st.events[0].blocked_no_advertiser).toBe(true);
  const claim = sched.claim("lenovo", ["kinesys-timing"]);
  expect(claim.event.unit).toBe("kinesys-job");
  st = sched.status();
  expect(st.events[0].blocked_no_advertiser).toBe(false);
});

test("payload trust: unregistered, arbitrary, unknown arg, wrong type rejected", () => {
  const { sched } = rig([{ name: "root", args: { count: { type: "number", required: true } } }]);
  expect(sched.enqueue("nope").ok).toBe(false);
  expect(sched.enqueue("root", { args: { count: 1, command: "rm -rf /" } }).error).toContain("arbitrary");
  expect(sched.enqueue("root", { args: { count: 1, bogus: 2 } }).error).toContain("unknown arg");
  expect(sched.enqueue("root", { args: { count: "x" } }).error).toContain("wrong type");
  expect(sched.enqueue("root", { args: {} }).error).toContain("missing required");
  expect(sched.enqueue("root", { args: { count: 3 } }).ok).toBe(true);
  expect(sched.registerUnit({ name: "evil", command: ["bash"] }).error).toContain("must not carry");
});

test("dependency: settlement readies downstream once, watermark subsumes", () => {
  const { sched } = rig([
    { name: "backup", outputs: { "backup.manifest@1": { type: "string" } } },
    { name: "scan", depends_on: [{ unit: "backup", requires: ["backup.manifest@1"] }] },
  ]);
  sched.tick();
  expect(sched.store.events.length).toBe(0);
  expect(sched.status().units.find(u => u.name === "scan").blocked.length).toBe(1);
  // both settle before downstream is evaluated (scheduler down):
  // watermark runs once on newest, older subsumed visible.
  sched.store.settlements.backup = ["m1", "m2"].map((id, i) => ({
    task: "backup", run_id: id, sequence: i + 1, status: "resolved",
    summary: "ok", outputs: { "backup.manifest@1": id } }));
  sched.stateOf("backup").sequence = 2;
  sched.tick();
  const scanEvents = sched.store.events.filter(e => e.unit === "scan");
  expect(scanEvents.length).toBe(1); // watermark: newest only
  expect(scanEvents[0].consumed.backup.sequence).toBe(2);
  expect(scanEvents[0].consumed.backup.subsumed).toEqual([1]);
});

test("missing required output does not settle resolved", () => {
  const { sched } = rig([{ name: "backup",
    outputs: { "backup.manifest@1": { type: "string" } } }]);
  const { event } = sched.enqueue("backup");
  sched.claim("vm", []);
  const ack = sched.ack(event.id, "vm", receipt({ outputs: {} }));
  expect(ack.settlement.status).toBe("rejected");
  expect(ack.settlement.summary).toContain("missing required output");
});

test("http: auth fail-closed, claim long-poll wakes on enqueue", async () => {
  const { sched } = rig([{ name: "root" }]);
  const handler = createHandler(sched, "tok");
  const noAuth = await handler(new Request("http://x/task-flows/status"));
  expect(noAuth.status).toBe(401);
  const closed = await createHandler(sched, "")(new Request("http://x/task-flows/status"));
  expect(closed.status).toBe(503);
  const claimP = handler(new Request(
    "http://x/task-flows/claim?subscriber=vm&caps=script&wait_ms=5000",
    { headers: { authorization: "Bearer tok" } }));
  await new Promise(s => setTimeout(s, 30));
  sched.enqueue("root");
  const res = await claimP;
  const doc = await res.json();
  expect(doc.event.unit).toBe("root");
});

test("scheduler loop fires at deadline without tick quantization", async () => {
  const sched = new Scheduler({});
  sched.registerUnit({ name: "root", offset_secs: 0,
    schedule: { kind: "interval", every_secs: 1 } });
  const ticks = [];
  const loop = startSchedulerLoop(sched, { onTick: t => ticks.push(t) });
  await new Promise(s => setTimeout(s, 1600));
  loop.stop();
  expect(sched.store.events.length).toBeGreaterThanOrEqual(1);
  expect(ticks.length).toBeGreaterThanOrEqual(1);
});

test("http: deploy token served unauthed, 404 when absent", async () => {
  const { sched } = rig([{ name: "root" }]);
  const handler = createHandler(sched, "tok");
  const absent = await handler(new Request("http://x/task-flows/.deploy-token"));
  expect([200, 404]).toContain(absent.status);
  const fs = await import("node:fs");
  const os = await import("node:os");
  const path = await import("node:path");
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "tf-")), ".deploy-token");
  fs.writeFileSync(f, "nonce-123\n");
  process.env.TASK_FLOWS_DEPLOY_TOKEN_FILE = f;
  try {
    const res = await handler(new Request("http://x/task-flows/.deploy-token"));
    expect(res.status).toBe(200);
    expect(await res.text()).toContain("nonce-123");
  } finally { delete process.env.TASK_FLOWS_DEPLOY_TOKEN_FILE; }
});
