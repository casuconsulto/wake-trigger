import { test, expect } from "bun:test";
import { mkdtempSync, readFileSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Scheduler } from "../scheduler.mjs";
import { createHandler } from "../server.mjs";
import { buildAgentPayload, dispatchOnce, pingEscalationsOnce }
  from "../agent.mjs";

const T0 = Date.UTC(2027, 0, 1, 12, 0, 0);
const proving = JSON.parse(readFileSync(
  join(import.meta.dir, "..", "units", "proving-edge.json"), "utf8"));

function rig(units = proving.map(u => ({ ...u, enabled: true })), opts = {}) {
  let now = T0;
  const sched = new Scheduler({ now: () => now, ...opts });
  for (const u of units) {
    const r = sched.registerUnit(u);
    if (!r.ok) throw new Error(r.error);
  }
  return { sched, advance: (ms) => now += ms, now: () => now };
}

// local server over the handler, no sockets: fetch shim crosses
// the real http seam (routes/auth/json) without a port.
function localCfg(sched) {
  const handler = createHandler(sched, "tok");
  const dir = mkdtempSync(join(tmpdir(), "task-flows-agent-"));
  globalThis.fetch = async (url, init = {}) => handler(new Request(url, init));
  return { base: "http://local/task-flows", token: "tok",
    id: "vm-agent-dispatcher", caps: ["agent", "muse-data"],
    receiptDir: join(dir, "receipts"), waitMs: 0,
    receiptTimeoutMs: 5000 };
}

// stub agent: reads payload, verifies instructions, writes receipt.
function stubAgent(seen) {
  return async (text) => {
    seen.push(text);
    const doc = JSON.parse(text.slice(text.indexOf("{", text.indexOf("dispatch json:"))));
    const tf = doc.task_flows;
    const outputs = tf.unit === "chat-backup"
      ? { "backup.manifest@1": "synthetic-manifest-1",
          "backup.watermark@1": 1798801799 }
      : { "scan.manifest_consumed@1":
            tf.consumed_receipts["chat-backup"].outputs["backup.manifest@1"],
          "scan.candidates_delivered@1": true };
    if (tf.unit === "wiki-candidates-scan") {
      // stub verifies decrypt-per-run contract is in the payload
      expect(text).toContain("decrypt that vault-archive bundle");
      expect(text).toContain("delete the plaintext");
      expect(text).toContain("adf09647-be49-406e-8ad1-427dd52f5cea");
      expect(text).toContain("no corpus writes without oz promotion");
    }
    writeFileSync(tf.receipt_path, JSON.stringify({
      run_id: tf.run_id, status: "resolved",
      summary: `${tf.unit} stub ok`, outputs }));
    return { id: `bp-stub-${seen.length}` };
  };
}

test("proving edge definitions: three units, caps, pure downstream", () => {
  const [fetch, backup, scan] = proving;
  expect(fetch.kind).toBe("script");
  expect(fetch.needs).toEqual(["script", "muse-data", "agent-content"]);
  expect(fetch.schedule).toEqual({ kind: "daily", time: "05:27",
    timezone: "America/Chicago" });
  expect(Object.keys(fetch.outputs)).toEqual(["staging.manifest@1"]);
  expect(backup.kind).toBe("script");
  expect(backup.schedule).toBeUndefined();
  expect(backup.depends_on[0]).toMatchObject({ unit: "fetch-backup-content",
    mode: "per-settlement", requires: ["staging.manifest@1"] });
  expect(Object.keys(backup.outputs)).toEqual(
    ["backup.manifest@1", "backup.watermark@1"]);
  expect(scan.kind).toBe("agent");
  expect(scan.schedule).toBeUndefined();
  expect(scan.depends_on[0].requires).toEqual(
    ["backup.manifest@1", "backup.watermark@1"]);
  const { sched } = rig();
  // agent decl validation: no instructions / no expected duration
  expect(sched.registerUnit({ name: "bad-agent", kind: "agent" }).ok).toBe(false);
  expect(sched.registerUnit({ name: "bad-agent2", kind: "agent",
    agent: { instructions: "x" } }).error).toContain("expected_duration");
});

test("agent payload names unit, run, consumed, caps, receipt path", () => {
  const [, , scan] = proving;
  const payload = buildAgentPayload(scan,
    { id: "ev1", run_id: "run1", unit: "wiki-candidates-scan",
      consumed: { "chat-backup": { sequence: 3, run_id: "b3" } },
      consumed_receipts: { "chat-backup": { sequence: 3,
        outputs: { "backup.manifest@1": "m3" } } } },
    "/tmp/receipt.json");
  expect(payload).toContain("wiki-candidates-scan");
  expect(payload).toContain("run1");
  expect(payload).toContain("m3");
  expect(payload).toContain("scan.manifest_consumed@1");
  expect(payload).toContain("/tmp/receipt.json");
});

test("proving edge e2e local: fetch -> backup -> scan, budget counted", async () => {
  const { sched } = rig();
  const cfg = localCfg(sched);
  const seen = [];
  const submit = stubAgent(seen);
  sched.stateOf("fetch-backup-content").last_slot_ms = T0;
  expect(sched.enqueue("fetch-backup-content").ok).toBe(true);
  // fetch is script kind: subscriber claims, receipt reports
  // budget.agent_turns for the internal content pull
  const fc = sched.claim("vm", ["script", "muse-data", "agent-content"],
    { kinds: ["script"] });
  expect(fc.event.unit).toBe("fetch-backup-content");
  const fa = sched.ack(fc.event.id, "vm", { run_id: fc.event.run_id,
    status: "resolved", summary: "staging relayed",
    outputs: { "staging.manifest@1": { run_id: "staging-run-1", files: 3 } },
    budget: { agent_turns: 1 } });
  expect(fa.fired).toContain("chat-backup");
  expect(sched.status().budget.agent_runs_total).toBe(1);
  expect(sched.status().budget.by_unit["fetch-backup-content"]).toBe(1);
  // backup is server-local script, per-settlement on staging
  const bc = sched.claim("ec2", ["script"],
    { kinds: ["script"] });
  expect(bc.event.unit).toBe("chat-backup");
  expect(bc.event.consumed["fetch-backup-content"].sequence).toBe(1);
  const ba = sched.ack(bc.event.id, "ec2", { run_id: bc.event.run_id,
    status: "resolved", summary: "integrated",
    outputs: { "backup.manifest@1": "synthetic-manifest-1",
      "backup.watermark@1": 1798801799 } });
  expect(ba.fired).toContain("wiki-candidates-scan");
  const r2 = await dispatchOnce(cfg, { submit, pollMs: 10 });
  expect(r2.event.unit).toBe("wiki-candidates-scan");
  expect(r2.ack.settlement.outputs["scan.manifest_consumed@1"])
    .toBe("synthetic-manifest-1");
  expect(r2.budget.agent_runs_total).toBe(2);
  expect(r2.budget.by_unit["wiki-candidates-scan"]).toBe(1);
  const st = sched.status();
  expect(st.units.find(u => u.name === "wiki-candidates-scan")
    .consumed["chat-backup"].sequence).toBe(1);
  expect(seen.length).toBe(1);
});

test("agent receipt with wrong run_id does not settle", async () => {
  const { sched } = rig();
  const { event } = sched.enqueue("wiki-candidates-scan");
  const claim = sched.claim("d", ["agent", "muse-data"], { kinds: ["agent"] });
  expect(claim.event.id).toBe(event.id);
  expect(claim.lease_secs).toBe(7200); // 2x declared 3600
  const bad = sched.ack(event.id, "d", { run_id: "forged",
    status: "resolved", summary: "x",
    outputs: { "scan.manifest_consumed@1": "m",
      "scan.candidates_delivered@1": true } });
  expect(bad.ok).toBe(false);
  expect(sched.store.settlements["wiki-candidates-scan"] || []).toEqual([]);
  const { sched: s2 } = rig();
  s2.enqueue("wiki-candidates-scan");
  expect(s2.claim("vm", ["script", "muse-data"], { kinds: ["script"] })
    .event).toBeNull();
});

test("retry re-enqueue: declared, backoff, class-gated, budget-counted", async () => {
  const unit = { name: "flaky-agent", kind: "agent",
    expected_duration_secs: 60, needs: ["agent"],
    agent: { instructions: "do the thing" },
    retry: { attempts: 2, backoff_secs: 30, on: ["transient"] },
    outputs: { "flaky.done@1": { type: "boolean" } } };
  const { sched, advance } = rig([unit]);
  const cfg = localCfg(sched);
  let calls = 0;
  const submit = async (text) => {
    calls++;
    const tf = JSON.parse(text.slice(text.indexOf("{", text.indexOf("dispatch json:")))).task_flows;
    writeFileSync(tf.receipt_path, JSON.stringify(calls < 3
      ? { run_id: tf.run_id, status: "rejected", summary: "blip",
          failure_class: "transient", outputs: {} }
      : { run_id: tf.run_id, status: "resolved", summary: "ok",
          outputs: { "flaky.done@1": true } }));
    return { id: `bp-stub-${calls}` };
  };
  sched.enqueue("flaky-agent");
  const r1 = await dispatchOnce(cfg, { submit, pollMs: 10 });
  expect(r1.ack.settlement.status).toBe("rejected");
  expect(r1.ack.retry_event.retry_attempt).toBe(1);
  // backoff: not claimable yet
  const early = await dispatchOnce(cfg, { submit, pollMs: 10 });
  expect(early.dispatched).toBe(false);
  advance(31000);
  const r2 = await dispatchOnce(cfg, { submit, pollMs: 10 });
  expect(r2.ack.retry_event.retry_attempt).toBe(2);
  advance(31000);
  const r3 = await dispatchOnce(cfg, { submit, pollMs: 10 });
  expect(r3.ack.settlement.status).toBe("resolved");
  expect(r3.ack.retry_event).toBeUndefined();
  expect(sched.status().budget.agent_runs_total).toBe(3);
  expect(sched.status().budget.agent_retries_total).toBe(2);
  // permanent failure does not retry under transient-only policy
  const { sched: s2 } = rig([unit]);
  const { event } = s2.enqueue("flaky-agent");
  s2.claim("d", ["agent"], { kinds: ["agent"] });
  const ack = s2.ack(event.id, "d", { run_id: event.run_id,
    status: "rejected", summary: "wall", failure_class: "permanent",
    outputs: {} });
  expect(ack.retry_event).toBeUndefined();
  // undeclared retry never re-enqueues
  const { sched: s3 } = rig([{ ...unit, name: "no-retry", retry: undefined }]);
  const e3 = s3.enqueue("no-retry").event;
  s3.claim("d", ["agent"], { kinds: ["agent"] });
  expect(s3.ack(e3.id, "d", { run_id: e3.run_id, status: "rejected",
    summary: "blip", failure_class: "transient", outputs: {} })
    .retry_event).toBeUndefined();
});

test("escalation: blocked past deadline pings once, naming upstream", async () => {
  const pings = [];
  const units = [
    { name: "up", schedule: { kind: "daily", time: "05:00" },
      outputs: { "up.x@1": { type: "string" } } },
    { name: "down", depends_on: [{ unit: "up", requires: ["up.x@1"],
      deadline_secs: 60 }] },
  ];
  const { sched, advance } = rig(units,
    { onEscalation: (esc) => { pings.push(esc); return { sink: "stub" }; } });
  sched.tick();
  expect(pings.length).toBe(0);
  advance(61000);
  const t = sched.tick();
  expect(t.escalations.length).toBe(1);
  expect(pings.length).toBe(1);
  expect(pings[0].unit).toBe("down");
  expect(pings[0].blocked[0].unit).toBe("up");
  advance(3600000);
  sched.tick(); sched.tick();
  expect(pings.length).toBe(1); // once per episode, no nagging
  expect(sched.status().escalations.length).toBe(1);
});

test("escalation ping delivery via dispatcher stub sink, acked once", async () => {
  const units = [
    { name: "up", outputs: { "up.x@1": { type: "string" } } },
    { name: "down", depends_on: [{ unit: "up", deadline_secs: 1 }] },
  ];
  const { sched, advance } = rig(units);
  const cfg = localCfg(sched);
  sched.tick(); advance(2000); sched.tick();
  expect(sched.store.escalations[0].status).toBe("pending");
  const sent = [];
  const submit = async (text) => { sent.push(text); return { id: "bp-ping" }; };
  const pinged = await pingEscalationsOnce(cfg, { submit });
  expect(pinged.length).toBe(1);
  expect(sent[0]).toContain("down blocked");
  expect(sent[0]).toContain("up");
  expect(await pingEscalationsOnce(cfg, { submit })).toEqual([]);
  expect(sent.length).toBe(1);
});

test("dispatch failure releases event, no budget count", async () => {
  const { sched } = rig();
  const cfg = localCfg(sched);
  sched.enqueue("wiki-candidates-scan");
  await expect(dispatchOnce(cfg, { pollMs: 10,
    submit: async () => { throw new Error("spool down"); } }))
    .rejects.toThrow("spool down");
  const ev = sched.store.events[0];
  expect(ev.status).toBe("queued");
  expect(sched.status().budget.agent_runs_total).toBe(0);
});
