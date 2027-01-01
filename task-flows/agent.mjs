#!/usr/bin/env bun
// task flows agent dispatcher (vm). claims kind:"agent" events
// from the scheduler, wakes an agent via bidipoqo with a payload
// naming unit/run/consumed settlements/required outputs/receipt
// path, waits for the agent-written receipt file, acks it — the
// receipt settles the node. budget counted at dispatch
// (recordDispatch after submit succeeds). also delivers pending
// escalation pings via bidipoqo, once each.
// local-first: works against a local scheduler server for
// ratification; ec2 promotion is not a gate on this code.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { dirname, join } from "node:path";
import { homedir } from "node:os";

const BIDIPOQO = join(homedir(),
  "workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py");

export function dispatcherConfig(env = process.env) {
  const tokenFile = env.TASK_FLOWS_TOKEN_FILE ||
    join(homedir(), ".config", "task-flows", "token");
  let token = env.TASK_FLOWS_TOKEN || "";
  if (!token && existsSync(tokenFile)) token = readFileSync(tokenFile, "utf8").trim();
  return {
    base: (env.TASK_FLOWS_URL || "").replace(/\/$/, ""),
    token,
    id: env.TASK_FLOWS_DISPATCHER || "vm-agent-dispatcher",
    caps: (env.TASK_FLOWS_AGENT_CAPS || "agent,muse-data").split(",").filter(Boolean),
    receiptDir: env.TASK_FLOWS_RECEIPT_DIR ||
      join(homedir(), ".local", "state", "task-flows", "receipts"),
    waitMs: Number(env.TASK_FLOWS_WAIT_MS || 25000),
    receiptTimeoutMs: Number(env.TASK_FLOWS_RECEIPT_TIMEOUT_MS || 3600000),
  };
}

export function receiptPathFor(cfg, event) {
  return join(cfg.receiptDir, `${event.unit}-${event.id}.json`);
}

// the bidipoqo payload: registered unit definition + dispatch
// facts. receipt path is the settle endpoint (file on vm,
// dispatcher acks it into the scheduler; no token in payload).
export function buildAgentPayload(unit, event, receiptPath) {
  const required = Object.entries(unit.outputs || {})
    .filter(([, d]) => !d.optional).map(([cap]) => cap);
  const doc = {
    task_flows: {
      unit: event.unit, kind: "agent", event_id: event.id,
      run_id: event.run_id, retry_attempt: event.retry_attempt || 0,
      stale: !!event.stale, args: event.args || {},
      consumed: event.consumed || {},
      consumed_receipts: event.consumed_receipts || {},
      required_outputs: required,
      declared_outputs: unit.outputs || {},
      receipt_path: receiptPath,
    },
  };
  return [
    `task-flows agent unit: ${event.unit} (run ${event.run_id})`,
    ``,
    unit.agent?.instructions || "",
    ``,
    `when done, write your receipt as json to ${receiptPath} with shape:`,
    `{"run_id": "${event.run_id}", "status": "resolved"|"rejected",`,
    ` "summary": "<one line>", "outputs": {<capability>: <value>, ...},`,
    ` "failure_class": "transient"|"permanent" (rejected only),`,
    ` "detail": {<free-form, optional>}}`,
    `outputs are keyed by capability; required: ${required.join(", ") || "none"}.`,
    `a receipt missing a required output settles rejected.`,
    `sensitive values never ride the receipt.`,
    ``,
    `task-flows dispatch json:`,
    JSON.stringify(doc, null, 2),
  ].join("\n");
}

export function submitBidipoqo(text, { origin = "task-flows" } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn("python3",
      [BIDIPOQO, "submit", "--text", text, "--origin", origin]);
    let out = "", err = "";
    child.stdout.on("data", d => out += d);
    child.stderr.on("data", d => err += d);
    child.on("error", reject);
    child.on("close", (code) => {
      if (code !== 0) return reject(new Error(
        `bidipoqo submit failed (${code}): ${(err || out).trim().slice(-300)}`));
      try { resolve(JSON.parse(out.trim().split("\n").pop())); }
      catch { resolve({ id: out.trim().split(/\s+/).pop() }); }
    });
  });
}

async function api(cfg, path, init = {}) {
  const res = await fetch(cfg.base + path, { ...init, headers: {
    authorization: `Bearer ${cfg.token}`,
    "content-type": "application/json", ...(init.headers || {}) } });
  const doc = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(`${path} ${res.status}: ${doc.error || "error"}`);
  return doc;
}

async function waitReceipt(path, timeoutMs, pollMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (existsSync(path)) {
      try { return JSON.parse(readFileSync(path, "utf8")); }
      catch { /* partial write; keep waiting */ }
    }
    await new Promise(s => setTimeout(s, pollMs));
  }
  return null;
}

// one dispatch round: claim agent event, submit, record dispatch
// (budget), heartbeat while waiting for receipt, ack receipt.
// submit/receipt wait injectable for tests (stub agent).
export async function dispatchOnce(cfg, { submit = submitBidipoqo,
    unitOf = null, pollMs = 2000 } = {}) {
  const q = new URLSearchParams({ subscriber: cfg.id,
    caps: cfg.caps.join(","), kind: "agent", wait_ms: "0" });
  const claim = await api(cfg, `/claim?${q}`);
  if (!claim.event) return { dispatched: false };
  const event = claim.event;
  let unit = unitOf ? await unitOf(event.unit) : null;
  if (!unit) {
    const st = await api(cfg, "/status");
    unit = st.units.find(u => u.name === event.unit);
    // status omits instructions; full definition via /units/:name
    // when available, else payload carries dispatch facts only.
    try {
      const detail = await api(cfg, `/units/${encodeURIComponent(event.unit)}/definition`);
      unit = { ...unit, ...(detail.unit || detail) };
    } catch { /* local/older server: instructions may be absent */ }
  }
  const receiptPath = receiptPathFor(cfg, event);
  mkdirSync(dirname(receiptPath), { recursive: true });
  const payload = buildAgentPayload(unit || { name: event.unit }, event, receiptPath);
  let submitted;
  try {
    submitted = await submit(payload, { origin: "task-flows" });
  } catch (e) {
    await api(cfg, `/events/${event.id}/release`, { method: "POST",
      body: JSON.stringify({ subscriber: cfg.id,
        reason: `bidipoqo submit failed: ${e.message}` }) }).catch(() => {});
    throw e;
  }
  const rec = await api(cfg, `/events/${event.id}/dispatch`, { method: "POST",
    body: JSON.stringify({ subscriber: cfg.id,
      dispatch: { via: "bidipoqo", bidipoqo_id: submitted.id || null } }) });
  const hbMs = Math.max(1000, Math.floor((claim.lease_secs || 600) * 1000 / 3));
  const hb = setInterval(() => {
    api(cfg, `/events/${event.id}/heartbeat`, { method: "POST",
      body: JSON.stringify({ subscriber: cfg.id }) }).catch(() => {});
  }, hbMs);
  if (hb.unref) hb.unref();
  try {
    const receipt = await waitReceipt(receiptPath, cfg.receiptTimeoutMs, pollMs);
    if (!receipt) return { dispatched: true, event, submitted,
      budget: rec.budget, receipt: null,
      note: "receipt timeout; lease expiry will redeliver" };
    const ack = await api(cfg, `/events/${event.id}/ack`, { method: "POST",
      body: JSON.stringify({ subscriber: cfg.id, receipt }) });
    return { dispatched: true, event, submitted, budget: rec.budget,
      receipt, ack };
  } finally { clearInterval(hb); }
}

// escalation pings: one bidipoqo submit per pending escalation,
// then ack so it never re-pings.
export async function pingEscalationsOnce(cfg, { submit = submitBidipoqo } = {}) {
  const doc = await api(cfg, "/escalations?pending=1");
  const pinged = [];
  for (const esc of doc.escalations || []) {
    const reasons = (esc.blocked || [])
      .map(b => `${b.unit}: ${b.reason}`).join("; ");
    const text = `task-flows escalation: ${esc.unit} blocked since ` +
      `${esc.blocked_since} past ${esc.deadline_secs}s deadline. ` +
      `upstream: ${reasons}. this is the one ping for this episode.`;
    const submitted = await submit(text, { origin: "task-flows" });
    await api(cfg, `/escalations/${esc.id}/ack`, { method: "POST",
      body: JSON.stringify({ via: "bidipoqo",
        bidipoqo_id: submitted.id || null }) });
    pinged.push(esc.id);
  }
  return pinged;
}

export function writeDispatcherStatus(cfg, state, extra = {}) {
  const dir = join(homedir(), ".local", "state", "task-flows");
  mkdirSync(dir, { recursive: true });
  const path = join(dir, "agent-dispatcher.json");
  const tmp = path + ".tmp";
  writeFileSync(tmp, JSON.stringify({ state, dispatcher: cfg.id,
    caps: cfg.caps, pid: process.pid,
    updated_at: new Date().toISOString(), ...extra }, null, 2));
  renameSync(tmp, path);
  return path;
}

export async function dispatcherLoop(cfg, opts = {}) {
  if (!cfg.base) throw new Error("TASK_FLOWS_URL required");
  if (!cfg.token) throw new Error("TASK_FLOWS_TOKEN or token file required");
  let backoff = 1000;
  for (;;) {
    try {
      await pingEscalationsOnce(cfg, opts).catch(() => []);
      const r = await dispatchOnce(cfg, opts);
      writeDispatcherStatus(cfg, r.dispatched ? "dispatched" : "idle",
        { last_error: null });
      backoff = 1000;
      if (!r.dispatched) await new Promise(s => setTimeout(s, cfg.waitMs));
    } catch (e) {
      console.error(`agent-dispatcher: ${e.message}`);
      try { writeDispatcherStatus(cfg, "error",
        { last_error: String(e.message || e) }); } catch {}
      await new Promise(s => setTimeout(s, backoff));
      backoff = Math.min(backoff * 2, 60000);
    }
  }
}

if (import.meta.main) {
  const cfg = dispatcherConfig();
  if (process.argv.includes("--status")) {
    const path = join(homedir(), ".local", "state", "task-flows",
      "agent-dispatcher.json");
    console.log(existsSync(path) ? readFileSync(path, "utf8")
      : JSON.stringify({ state: "unknown", dispatcher: cfg.id }));
    process.exit(0);
  }
  if (process.argv.includes("--once")) {
    const pinged = await pingEscalationsOnce(cfg).catch(() => []);
    const r = await dispatchOnce(cfg);
    console.log(JSON.stringify({ pinged, ...r,
      event: r.event ? { id: r.event.id, unit: r.event.unit } : null }));
  } else {
    dispatcherLoop(cfg).catch(e => {
      console.error(String(e.message || e)); process.exit(1); });
  }
}
