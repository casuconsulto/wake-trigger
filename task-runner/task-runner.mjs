#!/usr/bin/env bun
// task-runner: dumb supervisor. no state of its own; records state
// of handled tasks in ~/tasks.d/state. spec docs/task-runner.md.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync, renameSync, statSync } from "node:fs";
import { join, basename } from "node:path";
import { homedir } from "node:os";

const ROOT = process.env.TASKS_D || join(homedir(), "tasks.d");
const STATE = join(ROOT, "state");
const RUNS = join(STATE, "runs");
const BIDIPOQO = join(homedir(), "workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py");
const now = () => Date.now();
const iso = (t) => new Date(t).toISOString();
function ensure() { mkdirSync(RUNS, { recursive: true }); }
function atomic(path, obj) { const tmp = path + ".tmp"; writeFileSync(tmp, JSON.stringify(obj, null, 2)); renameSync(tmp, path); }
function readJson(p, d = null) { try { return JSON.parse(readFileSync(p, "utf8")); } catch { return d; } }

export function loadTasks() {
  ensure();
  const tasks = new Map(), errors = [];
  if (!existsSync(ROOT)) return { tasks, errors };
  for (const e of readdirSync(ROOT, { withFileTypes: true })) {
    let file = null;
    if (e.isFile() && e.name.endsWith(".json")) file = join(ROOT, e.name);
    else if (e.isDirectory() && e.name !== "state" && existsSync(join(ROOT, e.name, "manifest.json"))) file = join(ROOT, e.name, "manifest.json");
    if (!file) continue;
    const t = readJson(file);
    const err = validate(t, e.name.replace(/\.json$/, ""));
    if (err) { errors.push({ file, error: err }); continue; }
    t._file = file; tasks.set(t.name, t);
  }
  // cycle detection
  for (const t of tasks.values()) {
    const seen = new Set(); const stack = [...(t.run?.tasks || [])];
    while (stack.length) { const n = stack.pop(); if (n === t.name) { errors.push({ file: t._file, error: "composition cycle" }); tasks.delete(t.name); break; } if (seen.has(n)) continue; seen.add(n); stack.push(...(tasks.get(n)?.run?.tasks || [])); }
  }
  return { tasks, errors };
}
function validate(t, stem) {
  if (!t || typeof t !== "object") return "not an object";
  if (!t.name || typeof t.name !== "string") return "name required";
  if (stem !== "manifest" && t.name !== stem) return "name must match filename stem";
  const hasCmd = Array.isArray(t.command) && t.command.length;
  const hasRun = t.run && (Array.isArray(t.run.tasks) || Array.isArray(t.run.scripts));
  if (!hasCmd && !hasRun) return "command argv or run{tasks|scripts} required";
  if (t.schedule) {
    const k = t.schedule.kind;
    if (!["interval", "daily", "weekly", "on-boot"].includes(k)) return "bad schedule kind";
    if (k === "interval" && !(t.schedule.every_secs >= 60)) return "interval every_secs >= 60";
    if ((k === "daily" || k === "weekly") && !/^\d{2}:\d{2}/.test(t.schedule.time || "")) return "schedule time HH:MM";
  }
  if (t.report && !["failure-only", "always", "never"].includes(t.report)) return "bad report mode";
  return null;
}
function statePath(name) { return join(STATE, name + ".json"); }
function getState(name) { return readJson(statePath(name), { task: name, runs_today: 0, day: "", failure_streak: 0 }); }
function saveState(s) { atomic(statePath(s.task), s); }
function receipts(name) {
  const dir = join(RUNS, name); if (!existsSync(dir)) return [];
  return readdirSync(dir).filter(f => f.endsWith(".json")).sort().map(f => readJson(join(dir, f))).filter(Boolean);
}
function writeReceipt(r) { mkdirSync(join(RUNS, r.task), { recursive: true }); atomic(join(RUNS, r.task, r.run_id + ".json"), r); }
function pidAlive(pid) { if (!pid) return false; try { process.kill(pid, 0); return true; } catch { return false; } }

function dueAt(t, s, tnow) {
  if (!t.schedule) return null;
  const k = t.schedule.kind;
  if (k === "interval") return (s.last_slot_ms || 0) + t.schedule.every_secs * 1000;
  if (k === "on-boot") return s.boot_id === bootId() ? Infinity : tnow;
  // daily/weekly in local tz (runner host tz = america/chicago estate)
  const [h, m] = t.schedule.time.split(":").map(Number);
  const slot = tzSlot(tnow, h, m, t.schedule.timezone || "America/Chicago");
  if (k === "daily") return (s.last_slot_ms || 0) >= slot ? slot + 86400000 : slot;
  const dow = ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"].indexOf(t.schedule.dow || "Mon");
  let cand = slot; while (new Date(cand).getDay() !== dow) cand -= 86400000;
  return (s.last_slot_ms || 0) >= cand ? cand + 7 * 86400000 : cand;
}
function tzSlot(tnow, h, m, tz) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US",{timeZone:tz,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false}).formatToParts(new Date(tnow)).map(p=>[p.type,p.value]));
  const asUTC = Date.UTC(+parts.year, +parts.month-1, +parts.day, +parts.hour%24, +parts.minute, +parts.second);
  const offset = asUTC - Math.floor(tnow/1000)*1000;
  return Date.UTC(+parts.year, +parts.month-1, +parts.day, h, m) - offset;
}
function bootId() { try { return readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim(); } catch { return "unknown"; } }

export function evalReportWhen(stdout, checks) {
  if (!checks?.length) return [];
  let doc = null;
  try { doc = JSON.parse(stdout); } catch {
    for (const line of (stdout||"").trim().split("\n").reverse()) { try { doc = JSON.parse(line); break; } catch {} }
  }
  if (!doc) return ["unparseable stdout with report_when set"];
  const get = (path) => path.split(".").reduce((o,k)=>o?.[k], doc);
  const tripped = [];
  for (const c of checks) {
    const v = get(c.path); let hit = false;
    if (c.op === "eq") hit = v === c.value;
    else if (c.op === "ne") hit = v !== c.value;
    else if (c.op === "gt") hit = v > c.value;
    else if (c.op === "gte") hit = v >= c.value;
    else if (c.op === "lt") hit = v < c.value;
    else if (c.op === "lte") hit = v <= c.value;
    else if (c.op === "in") hit = Array.isArray(c.value) && c.value.includes(v);
    else if (c.op === "exists") hit = v !== undefined && v !== null;
    else if (c.op === "truthy") hit = !!v;
    if (hit) tripped.push(`${c.path} ${c.op} ${JSON.stringify(c.value)} (got ${JSON.stringify(v)})`);
  }
  return tripped;
}
// Alert payloads go through a worker safety check that intermittently
// flags raw escaped-json output tails as injected structure (dec 30,
// streak-3 casu-maintenance alert lost). Keep only plain-text lines,
// cap hard; the receipt file carries the full tail.
export function sanitizeTail(tail, cap = 600) {
  const lines = String(tail || "").split("\n").map(l => l.trim()).filter(l =>
    l && !l.includes('\\"') && !/^[\[\]{},:"]+$/.test(l) && (l.match(/[{}[\]]/g) || []).length < 4);
  const kept = lines.slice(-8).join("\n");
  return kept.length > cap ? kept.slice(-cap) : kept;
}
async function report(t, r) {
  const mode = t.report || "failure-only";
  const want = mode === "always" || (mode === "failure-only" && (r.status !== "resolved" || r.report_when_tripped?.length));
  if (!want) { r.reported = "none"; return; }
  const msg = `task-runner: ${r.task} ${r.status} exit=${r.exit_code} duration=${r.duration_secs}s streak=${r.failure_streak || 0}\nsummary: ${r.summary}\nreceipt: ${join(RUNS, r.task, r.run_id + ".json")}\noutput tail:\n${sanitizeTail(r.output_tail) || "(structured output only; full tail in receipt)"}\n${t.report_prompt || "relay failure to owner surface/main; attempt no fix beyond task declaration."}`;
  try {
    const out = await runCapture(["python3", BIDIPOQO, "submit", "--text", msg], 60000);
    r.reported = out.code === 0 ? "bidipoqo:" + (out.stdout.trim().split(/\s+/).pop() || "submitted") : "report_failed";
  } catch { r.reported = "report_failed"; }
}
function runCapture(argv, timeoutMs, cwd, env) {
  return new Promise((resolve) => {
    const child = spawn(argv[0], argv.slice(1), { cwd: cwd || homedir(), env: { ...process.env, ...(env || {}) }, detached: true });
    let stdout = "", stderr = "", killed = null;
    const term = setTimeout(() => { killed = "timeout"; try { process.kill(-child.pid, "SIGTERM"); } catch {} setTimeout(() => { try { process.kill(-child.pid, "SIGKILL"); } catch {} }, 5000); }, timeoutMs);
    child.stdout.on("data", d => stdout = (stdout + d).slice(-65536));
    child.stderr.on("data", d => stderr = (stderr + d).slice(-65536));
    child.on("error", e => { clearTimeout(term); resolve({ code: 127, signal: null, stdout, stderr: stderr + String(e), killed }); });
    child.on("close", (code, signal) => { clearTimeout(term); resolve({ code, signal, stdout, stderr, killed }); });
    runCapture.current = child;
  });
}

export async function runOne(name, { manual = false, depth = 0 } = {}) {
  const { tasks } = loadTasks(); const t = tasks.get(name);
  if (!t) throw new Error("unknown task " + name);
  if (depth > 5) throw new Error("composition depth cap");
  const s = getState(name);
  const today = new Date().toDateString();
  if (s.day !== today) { s.day = today; s.runs_today = 0; }
  const run_id = new Date().toISOString().replace(/[-:]/g, "").slice(0, 15) + "-" + Math.random().toString(16).slice(2, 8);
  const r = { task: name, run_id, status: "pending", started_at: iso(now()), pid: process.pid, summary: "running", manual, depth, reported: "none" };
  writeReceipt(r);
  const settle = async (status, summary, extra = {}) => {
    Object.assign(r, extra, { status, summary, finished_at: iso(now()), duration_secs: Math.round((now() - Date.parse(r.started_at)) / 100) / 10 });
    s.last_status = status; s.last_finish_ms = now();
    s.failure_streak = status === "resolved" ? 0 : (s.failure_streak || 0) + 1;
    r.failure_streak = s.failure_streak;
    await report(t, r); writeReceipt(r); saveState(s); return r;
  };
  const onSignal = (sig) => { try { if (runCapture.current) process.kill(-runCapture.current.pid, "SIGTERM"); } catch {} settle("rejected", `task runner received ${sig}`, { exit_code: null, signal: sig }).then(() => process.exit(143)); };
  process.once("SIGTERM", () => onSignal("SIGTERM")); process.once("SIGINT", () => onSignal("SIGINT")); process.once("SIGHUP", () => onSignal("SIGHUP"));
  try {
    if (t.run?.tasks) {
      const mode = t.run.mode || "parallel";
      const kids = mode === "sequence"
        ? await (async () => { const out = []; for (const c of t.run.tasks) out.push(await runOne(c, { manual, depth: depth + 1 })); return out; })()
        : await Promise.all(t.run.tasks.map(c => runOne(c, { manual, depth: depth + 1 })));
      r.children = kids.map(k => ({ task: k.task, run_id: k.run_id, status: k.status }));
      const bad = kids.filter(k => k.status !== "resolved");
      return settle(bad.length ? "rejected" : "resolved", bad.length ? `${bad.length}/${kids.length} children failed` : `${kids.length} children resolved`, { exit_code: bad.length ? 1 : 0 });
    }
    const argv = t.command || ["bash", "-lc", (t.run.scripts || []).join(" && ")];
    const res = await runCapture(argv, (t.timeout_secs || 600) * 1000, t.cwd, { ...(t.env || {}), TASK_RECEIPT_PATH: join(RUNS, name, run_id + ".json"), TASK_NAME: name, TASK_RUN_ID: run_id });
    r.output_tail = (res.stdout + res.stderr).slice(-4096);
    r.report_when_tripped = evalReportWhen(res.stdout, t.report_when);
    // summary: last json line summary, else last line, required
    let summary = "";
    for (const line of res.stdout.trim().split("\n").reverse()) { try { const j = JSON.parse(line); if (j.summary) { summary = j.summary; break; } } catch {} }
    if (!summary) summary = (res.stdout.trim().split("\n").pop() || res.stderr.trim().split("\n").pop() || `exit ${res.code}`).slice(0, 200);
    if (res.killed) return settle("rejected", "timeout", { exit_code: res.code, signal: res.signal });
    return settle(res.code === 0 ? "resolved" : "rejected", summary, { exit_code: res.code, signal: res.signal });
  } catch (e) { return settle("rejected", String(e.message || e), { exit_code: 1 }); }
}

export function tick() {
  ensure();
  const { tasks, errors } = loadTasks(); const tnow = now(); const fired = [], skipped = [];
  // witness scan: pending receipts with dead pid -> reject
  for (const name of tasks.keys()) for (const r of receipts(name)) {
    if (r.status === "pending" && now() - Date.parse(r.started_at) > 30000 && !pidAlive(r.pid)) {
      r.status = "rejected"; r.summary = "runner died / pid gone, settled by witness scan"; r.finished_at = iso(now()); writeReceipt(r);
    }
  }
  for (const t of tasks.values()) {
    if (!t.enabled) continue;
    const s = getState(t.name); const due = dueAt(t, s, tnow);
    if (due === null || tnow < due) continue;
    const running = receipts(t.name).some(r => r.status === "pending" && pidAlive(r.pid));
    if (running) { skipped.push({ task: t.name, reason: "overlap" }); continue; }
    const today = new Date().toDateString(); if (s.day !== today) { s.day = today; s.runs_today = 0; }
    if (t.max_runs_per_day && s.runs_today >= t.max_runs_per_day) { skipped.push({ task: t.name, reason: "circuit-breaker" }); continue; }
    s.last_slot_ms = t.schedule.kind === "interval" ? tnow : due; s.last_start_ms = tnow; s.runs_today++; if (t.schedule.kind === "on-boot") s.boot_id = bootId(); saveState(s);
    const child = spawn(process.execPath, [import.meta.path, "run-one", t.name], { detached: true, stdio: "ignore", env: process.env });
    child.unref(); fired.push(t.name);
  }
  atomic(join(STATE, "heartbeat.json"), { ts: iso(tnow), fired, skipped, errors });
  return { fired, skipped, errors };
}
export function status() {
  const { tasks, errors } = loadTasks(); const tnow = now();
  return { heartbeat: readJson(join(STATE, "heartbeat.json")), errors, tasks: [...tasks.values()].map(t => {
    const s = getState(t.name); const rs = receipts(t.name); const last = rs[rs.length - 1];
    return { name: t.name, owner: t.owner || null, enabled: !!t.enabled, schedule: t.schedule || null, next_due: t.enabled && dueAt(t, s, tnow) !== null && isFinite(dueAt(t, s, tnow)) ? iso(dueAt(t, s, tnow)) : null, running: rs.some(r => r.status === "pending" && pidAlive(r.pid)), last_status: last?.status || null, last_summary: last?.summary || null, failure_streak: s.failure_streak || 0, spawns_agent: !!t.spawns_agent };
  }) };
}

if (import.meta.main) {
  const [cmd, arg, ...rest] = process.argv.slice(2);
  if (cmd === "tick") console.log(JSON.stringify(tick()));
  else if (cmd === "status") console.log(JSON.stringify(status(), null, 2));
  else if (cmd === "list") console.log([...loadTasks().tasks.keys()].join("\n"));
  else if (cmd === "history") console.log(JSON.stringify(receipts(arg).slice(-20), null, 2));
  else if (cmd === "run-one") { const r = await runOne(arg); console.log(JSON.stringify(r)); }
  else if (cmd === "run") {
    if (rest.includes("--dry")) { const t = loadTasks().tasks.get(arg); console.log(JSON.stringify(t, null, 2)); }
    else { const r = await runOne(arg, { manual: true }); console.log(JSON.stringify(r, null, 2)); process.exit(r.status === "resolved" ? 0 : 1); }
  }
  else if (cmd === "enable" || cmd === "disable") {
    const t = loadTasks().tasks.get(arg); if (!t) { console.error("unknown"); process.exit(1); }
    const raw = readJson(t._file); raw.enabled = cmd === "enable"; atomic(t._file, raw); console.log(arg, raw.enabled);
  }
  else { console.log("usage: task-runner tick|status|list|run <name> [--dry]|history <name>|enable|disable <name>"); }
}
