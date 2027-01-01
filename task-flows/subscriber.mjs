#!/usr/bin/env bun
// task flows subscriber (vm). holds outbound long-poll to ec2
// scheduler, advertises capabilities, runs script units via
// task-runner run-one, heartbeats during run, acks with receipt.
// reconnect replays unacked events from the durable queue; lease
// expiry on ec2 redelivers if this process dies mid-run.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { homedir } from "node:os";

const RUNNER = join(import.meta.dir, "..", "task-runner", "task-runner.mjs");
export function subscriberConfig(env = process.env) {
  const tokenFile = env.TASK_FLOWS_TOKEN_FILE ||
    join(homedir(), ".config", "task-flows", "token");
  let token = env.TASK_FLOWS_TOKEN || "";
  if (!token && existsSync(tokenFile)) token = readFileSync(tokenFile, "utf8").trim();
  return {
    base: (env.TASK_FLOWS_URL || "").replace(/\/$/, ""),
    token,
    id: env.TASK_FLOWS_SUBSCRIBER || "vm",
    caps: (env.TASK_FLOWS_CAPS || "script,vm,muse-data").split(",").filter(Boolean),
    statusFile: env.TASK_FLOWS_STATUS_FILE ||
      join(homedir(), ".local", "state", "task-flows", "subscriber.json"),
    waitMs: Number(env.TASK_FLOWS_WAIT_MS || 25000),
  };
}
function writeStatus(cfg, patch) {
  try {
    mkdirSync(dirname(cfg.statusFile), { recursive: true });
    const prev = existsSync(cfg.statusFile)
      ? JSON.parse(readFileSync(cfg.statusFile, "utf8")) : {};
    writeFileSync(cfg.statusFile, JSON.stringify(
      { ...prev, ...patch, subscriber: cfg.id, caps: cfg.caps,
        pid: process.pid, updated_at: new Date().toISOString() }, null, 2));
  } catch { /* status is best-effort, queue is truth */ }
}
async function api(cfg, path, init = {}) {
  const res = await fetch(cfg.base + path, { ...init, headers: {
    authorization: `Bearer ${cfg.token}`,
    "content-type": "application/json", ...(init.headers || {}) } });
  const doc = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(`${path} ${res.status}: ${doc.error || "error"}`);
  return doc;
}
export function runUnit(event, { runner = RUNNER, env = process.env } = {}) {
  return new Promise((resolve) => {
    const args = [runner, "run-one", event.unit];
    if (event.consumed) args.push("--consumed", JSON.stringify(event.consumed));
    if (event.stale) args.push("--stale");
    const child = spawn(process.execPath, args,
      { env: { ...env, TASK_FLOWS_EVENT_ID: event.id,
          TASK_CONSUMED_RECEIPTS_JSON: JSON.stringify(event.consumed_receipts || {}),
          TASK_FLOWS_ARGS_JSON: JSON.stringify(event.args || {}) } });
    let out = "", err = "";
    child.stdout.on("data", d => out = (out + d).slice(-65536));
    child.stderr.on("data", d => err = (err + d).slice(-8192));
    child.on("error", e => resolve({ task: event.unit, status: "rejected",
      summary: `subscriber spawn failed: ${e.message}`, outputs: {} }));
    child.on("close", () => {
      for (const line of out.trim().split("\n").reverse()) {
        try { const r = JSON.parse(line); if (r && r.task) return resolve(r); } catch {}
      }
      resolve({ task: event.unit, status: "rejected",
        summary: `no receipt from run-one: ${(err || out).trim().slice(-200)}`, outputs: {} });
    });
  });
}
export async function handleEvent(cfg, event, leaseSecs, run = runUnit) {
  const hbMs = Math.max(1000, Math.floor((leaseSecs || 600) * 1000 / 3));
  const hb = setInterval(() => {
    api(cfg, `/events/${event.id}/heartbeat`,
      { method: "POST", body: JSON.stringify({ subscriber: cfg.id }) })
      .catch(() => {});
  }, hbMs);
  if (hb.unref) hb.unref();
  try {
    const receipt = await run(event);
    return await api(cfg, `/events/${event.id}/ack`,
      { method: "POST", body: JSON.stringify({ subscriber: cfg.id, receipt }) });
  } finally { clearInterval(hb); }
}
export async function subscriberLoop(cfg, { run = runUnit, maxRounds = Infinity } = {}) {
  if (!cfg.base) throw new Error("TASK_FLOWS_URL required");
  if (!cfg.token) throw new Error("TASK_FLOWS_TOKEN or token file required");
  let backoff = 1000, rounds = 0;
  writeStatus(cfg, { state: "starting", last_error: null });
  while (rounds++ < maxRounds) {
    try {
      const q = new URLSearchParams({ subscriber: cfg.id,
        caps: cfg.caps.join(","), wait_ms: String(cfg.waitMs) });
      const r = await api(cfg, `/claim?${q}`);
      backoff = 1000;
      if (!r.event) { writeStatus(cfg, { state: "idle", last_error: null }); continue; }
      writeStatus(cfg, { state: "running", event: r.event.id, unit: r.event.unit });
      const ack = await handleEvent(cfg, r.event, r.lease_secs, run);
      writeStatus(cfg, { state: "idle", last_event: r.event.id,
        last_unit: r.event.unit, last_ack_at: new Date().toISOString(),
        duplicate: !!ack.duplicate });
    } catch (e) {
      writeStatus(cfg, { state: "error", last_error: String(e.message || e) });
      await new Promise(s => setTimeout(s, backoff));
      backoff = Math.min(backoff * 2, 60000);
    }
  }
}
if (import.meta.main) {
  const cfg = subscriberConfig();
  if (process.argv.includes("--status")) {
    console.log(existsSync(cfg.statusFile)
      ? readFileSync(cfg.statusFile, "utf8")
      : JSON.stringify({ state: "never-run", status_file: cfg.statusFile }));
  } else {
    subscriberLoop(cfg).catch(e => { console.error(String(e.message || e)); process.exit(1); });
  }
}
