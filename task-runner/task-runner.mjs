#!/usr/bin/env bun
// task-runner: dumb supervisor. no state of its own; records state
// of handled tasks in ~/tasks.d/state. spec docs/task-runner.md.
// task flows slice 1 (specs/task-flows.md): depends_on graph,
// watermark/per-settlement readiness, capability outputs in
// receipts, declared retry. ec2 scheduler/subscriber/agent nodes
// are later slices; this runner is the script-lane executor.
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

// ---- task flows: declarations ----
export function normalizeDep(d) {
  if (typeof d === "string") return { unit: d, requires: [], mode: "watermark", on_upstream_failure: "block" };
  return { unit: d.unit, requires: d.requires || [], mode: d.mode || "watermark",
    on_upstream_failure: d.on_upstream_failure || "block",
    ...(d.deadline_secs ? { deadline_secs: d.deadline_secs } : {}) };
}
export const depsOf = (t) => (t.depends_on || []).map(normalizeDep);
const CAP_RE = /^[^@\s]+@\d+$/;
const OUT_TYPES = ["string", "number", "boolean", "object", "array"];
function typeOk(v, type) {
  if (type === "array") return Array.isArray(v);
  if (type === "object") return v !== null && typeof v === "object" && !Array.isArray(v);
  if (type === "number") return typeof v === "number" && Number.isFinite(v);
  return typeof v === type;
}

export function loadTasks() {
  ensure();
  const tasks = new Map(), errors = [], invalid = new Set();
  if (!existsSync(ROOT)) return { tasks, errors, invalid };
  for (const e of readdirSync(ROOT, { withFileTypes: true })) {
    let file = null;
    if (e.isFile() && e.name.endsWith(".json")) file = join(ROOT, e.name);
    else if (e.isDirectory() && e.name !== "state" && existsSync(join(ROOT, e.name, "manifest.json"))) file = join(ROOT, e.name, "manifest.json");
    if (!file) continue;
    const t = readJson(file);
    const err = validate(t, e.name.replace(/\.json$/, ""));
    if (err) { errors.push({ file, task: t?.name || null, error: err }); if (t?.name) invalid.add(t.name); continue; }
    t._file = file; tasks.set(t.name, t);
  }
  // graph validation: dependency edges + composition edges.
  // invalid units are excluded from firing, visible in errors;
  // downstreams of an invalid unit block (not cascade-invalid).
  const bad = new Map(); // name -> [errors]
  const mark = (name, error) => { if (!bad.has(name)) bad.set(name, []); bad.get(name).push(error); };
  for (const t of tasks.values()) {
    for (const d of depsOf(t)) {
      if (d.unit === t.name) { mark(t.name, `self-dependency: ${t.name} depends on itself`); continue; }
      const up = tasks.get(d.unit);
      if (!up) { mark(t.name, `unknown dependency: ${d.unit}`); continue; }
      for (const cap of d.requires)
        if (!up.outputs || !(cap in up.outputs))
          mark(t.name, `capability requirement unmet: ${d.unit} does not advertise ${cap}`);
    }
  }
  const edgesOf = (t) => [...depsOf(t).map(d => d.unit), ...(t.run?.tasks || [])];
  for (const t of tasks.values()) {
    const seen = new Set(), stack = [...edgesOf(t)];
    while (stack.length) {
      const n = stack.pop();
      if (n === t.name) {
        if (!bad.get(t.name)?.some(e => e.startsWith("self-dependency")))
          mark(t.name, (t.run?.tasks || []).length && !depsOf(t).length ? "composition cycle" : `dependency cycle through ${t.name}`);
        break;
      }
      if (seen.has(n)) continue; seen.add(n);
      const nt = tasks.get(n); if (nt) stack.push(...edgesOf(nt));
    }
  }
  for (const [name, errs] of bad) {
    for (const error of errs) errors.push({ file: tasks.get(name)?._file, task: name, error });
    tasks.delete(name); invalid.add(name);
  }
  return { tasks, errors, invalid };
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
  if (t.depends_on !== undefined) {
    if (!Array.isArray(t.depends_on)) return "depends_on must be a list";
    for (const d of t.depends_on) {
      const n = typeof d === "string" ? { unit: d } : d;
      if (!n || typeof n.unit !== "string" || !n.unit) return "depends_on entry needs unit";
      if (n.mode && !["watermark", "per-settlement"].includes(n.mode)) return "bad depends_on mode";
      if (n.on_upstream_failure && !["block", "stale", "skip"].includes(n.on_upstream_failure)) return "bad on_upstream_failure";
      if (n.requires !== undefined && (!Array.isArray(n.requires) || n.requires.some(c => typeof c !== "string" || !CAP_RE.test(c)))) return "requires must be capability@version list";
      if (n.deadline_secs !== undefined && !(n.deadline_secs > 0)) return "deadline_secs > 0";
    }
  }
  if (t.outputs !== undefined) {
    if (!t.outputs || typeof t.outputs !== "object" || Array.isArray(t.outputs)) return "outputs must be an object";
    for (const [cap, decl] of Object.entries(t.outputs)) {
      if (!CAP_RE.test(cap)) return `output capability must be name@version: ${cap}`;
      if (!decl || !OUT_TYPES.includes(decl.type)) return `output ${cap} needs type ${OUT_TYPES.join("|")}`;
    }
  }
  if (t.retry !== undefined) {
    const r = t.retry;
    if (!r || !Number.isInteger(r.attempts) || r.attempts < 0 || r.attempts > 20) return "retry.attempts integer 0..20 (retries after first run)";
    if (r.backoff_secs !== undefined && !(r.backoff_secs >= 0)) return "retry.backoff_secs >= 0";
    if (r.on !== undefined && (!Array.isArray(r.on) || r.on.some(c => !["transient", "any"].includes(c)))) return "retry.on subset of transient|any";
  }
  if (t.clock !== undefined && !["floor", "removed"].includes(t.clock)) return "clock must be floor|removed";
  return null;
}
function statePath(name) { return join(STATE, name + ".json"); }
function getState(name) { return readJson(statePath(name), { task: name, runs_today: 0, day: "", failure_streak: 0 }); }
function saveState(s) { atomic(statePath(s.task), s); }
function receipts(name) {
  const dir = join(RUNS, name); if (!existsSync(dir)) return [];
  return readdirSync(dir).filter(f => f.endsWith(".json")).sort().map(f => readJson(join(dir, f))).filter(Boolean)
    .sort((a, b) => (a.sequence || 0) - (b.sequence || 0) || String(a.started_at).localeCompare(String(b.started_at)));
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

// ---- task flows: readiness ----
function deadlineSecs(edge, up) {
  if (edge.deadline_secs) return edge.deadline_secs;
  const sch = up?.schedule;
  if (!sch || sch.kind === "daily") return 86400;
  if (sch.kind === "interval") return 2 * sch.every_secs;
  if (sch.kind === "weekly") return 2 * 7 * 86400;
  return 86400;
}
// assess downstream readiness; pure read, no mutation.
// returns {ready, stale, consumed:{unit:{sequence,run_id,subsumed,subsumed_count}},
//          blocked:[{unit,reason,deadline_secs}], skips:[{unit,sequence,run_id}]}
export function assess(t, tasks, invalid, s) {
  const consumedState = s.consumed || {};
  const out = { ready: true, stale: false, consumed: {}, blocked: [], skips: [] };
  for (const edge of depsOf(t)) {
    const upName = edge.unit, up = tasks.get(upName);
    const block = (reason) => { out.ready = false; out.blocked.push({ unit: upName, reason, deadline_secs: deadlineSecs(edge, up) }); };
    if (!up) { block(invalid?.has(upName) ? `dependency invalid: ${upName}` : `dependency missing: ${upName}`); continue; }
    if (!up.enabled) { block(`dependency disabled: ${upName}`); continue; }
    const wm = consumedState[upName]?.sequence || 0;
    const rs = receipts(upName);
    const settled = rs.filter(r => (r.status === "resolved" || r.status === "rejected") && (r.sequence || 0) > wm);
    const pending = rs.some(r => r.status === "pending");
    const plan = (r, stale) => {
      const subsumed = settled.filter(x => x.sequence < r.sequence).map(x => x.sequence);
      out.consumed[upName] = { sequence: r.sequence, run_id: r.run_id, subsumed, subsumed_count: subsumed.length, ...(stale ? { stale: true } : {}) };
      if (stale) out.stale = true;
    };
    const onFailure = (r) => {
      if (edge.on_upstream_failure === "stale") plan(r, true);
      else if (edge.on_upstream_failure === "skip") { out.ready = false; out.skips.push({ unit: upName, sequence: r.sequence, run_id: r.run_id }); }
      else block(`upstream rejected: ${upName} sequence ${r.sequence} (${r.summary || "rejected"})`);
    };
    if (!settled.length) { block(pending ? `dependency pending: ${upName}` : `no fresh settlement: ${upName} (watermark ${wm})`); continue; }
    if (edge.mode === "per-settlement") {
      const next = settled[0]; // oldest unconsumed, in order
      if (next.status === "resolved") plan(next, false); else onFailure(next);
    } else { // watermark: newest resolved wins, older subsumed
      const resolved = settled.filter(r => r.status === "resolved");
      const rejected = settled.filter(r => r.status === "rejected");
      const newestRes = resolved[resolved.length - 1], newestRej = rejected[rejected.length - 1];
      if (newestRes && (!newestRej || newestRes.sequence > newestRej.sequence)) plan(newestRes, false);
      else if (newestRej) onFailure(newestRej);
    }
  }
  if (out.skips.length) out.ready = false;
  return out;
}
function applyConsumed(s, consumed) {
  s.consumed = { ...(s.consumed || {}), ...consumed };
  s.watermarks = Object.fromEntries(Object.entries(s.consumed).map(([k, v]) => [k, v.sequence]));
}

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
function finalJsonDoc(stdout) {
  for (const line of (stdout || "").trim().split("\n").reverse()) {
    try { const j = JSON.parse(line); if (j && typeof j === "object" && ("summary" in j || "outputs" in j || "failure_class" in j)) return j; } catch {}
  }
  return null;
}
function outputProblems(t, outputs) {
  const problems = [];
  for (const [cap, decl] of Object.entries(t.outputs || {})) {
    const v = outputs?.[cap];
    if (v === undefined) { if (!decl.optional) problems.push(`missing required output ${cap}`); }
    else if (!typeOk(v, decl.type)) problems.push(`output ${cap} wrong type: expected ${decl.type}`);
  }
  return problems;
}

export async function runOne(name, { manual = false, depth = 0, consumed = null, stale = false, retryAttempt = 0 } = {}) {
  const { tasks } = loadTasks(); const t = tasks.get(name);
  if (!t) throw new Error("unknown task " + name);
  if (depth > 5) throw new Error("composition depth cap");
  const s = getState(name);
  const today = new Date().toDateString();
  if (s.day !== today) { s.day = today; s.runs_today = 0; }
  const maxSeq = receipts(name).reduce((m, r) => Math.max(m, r.sequence || 0), 0);
  s.sequence = Math.max(s.sequence || 0, maxSeq) + 1;
  if (consumed) applyConsumed(s, consumed);
  saveState(s);
  const run_id = new Date().toISOString().replace(/[-:]/g, "").slice(0, 15) + "-" + Math.random().toString(16).slice(2, 8);
  const r = { task: name, run_id, sequence: s.sequence, status: "pending", started_at: iso(now()), pid: process.pid,
    summary: "running", manual, depth, reported: "none", retry_attempt: retryAttempt,
    ...(consumed ? { consumed } : {}), ...(stale ? { stale: true } : {}) };
  writeReceipt(r);
  const settle = async (status, summary, extra = {}) => {
    Object.assign(r, extra, { status, summary, finished_at: iso(now()), duration_secs: Math.round((now() - Date.parse(r.started_at)) / 100) / 10 });
    if (status === "rejected" && !r.failure_class) r.failure_class = extra.exit_code === 75 ? "transient" : "permanent";
    s.last_status = status; s.last_finish_ms = now();
    s.failure_streak = status === "resolved" ? 0 : (s.failure_streak || 0) + 1;
    r.failure_streak = s.failure_streak;
    // declared retry: graph re-fires after backoff, attempts counted.
    // no declaration = no retry, ever.
    const decl = t.retry;
    if (status === "rejected" && decl && retryAttempt < decl.attempts &&
        ((decl.on || ["transient"]).includes("any") || (decl.on || ["transient"]).includes(r.failure_class))) {
      s.retry = { attempts_used: retryAttempt + 1, next_retry_ms: now() + (decl.backoff_secs || 0) * 1000,
        failure_class: r.failure_class, consumed: consumed || null, stale: !!stale };
      r.retry_scheduled = { attempt: retryAttempt + 1, at: iso(s.retry.next_retry_ms) };
    } else {
      s.retry_attempts = retryAttempt;
      if (s.retry) s.retry = { attempts_used: retryAttempt, next_retry_ms: null, failure_class: r.failure_class || null };
    }
    if (status === "resolved") s.blocked_since_ms = null;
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
      r.children = kids.map(k => ({ task: k.task, run_id: k.run_id, status: k.status, sequence: k.sequence }));
      r.outputs = Object.assign({}, ...kids.map(k => k.outputs || {}));
      const bad = kids.filter(k => k.status !== "resolved");
      const problems = bad.length ? [] : outputProblems(t, r.outputs);
      if (problems.length) return settle("rejected", problems.join("; "), { exit_code: 1, output_problems: problems });
      return settle(bad.length ? "rejected" : "resolved", bad.length ? `${bad.length}/${kids.length} children failed` : `${kids.length} children resolved`, { exit_code: bad.length ? 1 : 0 });
    }
    const argv = t.command || ["bash", "-lc", (t.run.scripts || []).join(" && ")];
    const res = await runCapture(argv, (t.timeout_secs || 600) * 1000, t.cwd,
      { ...(t.env || {}), TASK_RECEIPT_PATH: join(RUNS, name, run_id + ".json"), TASK_NAME: name, TASK_RUN_ID: run_id,
        TASK_SEQUENCE: String(s.sequence),
        ...(consumed ? { TASK_CONSUMED_JSON: JSON.stringify(consumed) } : {}),
        ...(stale ? { TASK_STALE: "1" } : {}) });
    r.output_tail = (res.stdout + res.stderr).slice(-4096);
    r.report_when_tripped = evalReportWhen(res.stdout, t.report_when);
    const doc = finalJsonDoc(res.stdout);
    r.outputs = (doc?.outputs && typeof doc.outputs === "object") ? doc.outputs : {};
    if (doc?.detail !== undefined) r.detail = doc.detail;
    if (doc?.failure_class) r.failure_class = doc.failure_class;
    let summary = doc?.summary || "";
    if (!summary) summary = (res.stdout.trim().split("\n").pop() || res.stderr.trim().split("\n").pop() || `exit ${res.code}`).slice(0, 200);
    if (res.killed) return settle("rejected", "timeout", { exit_code: res.code, signal: res.signal });
    if (res.code === 0) {
      const problems = outputProblems(t, r.outputs);
      if (problems.length) return settle("rejected", problems.join("; "), { exit_code: 0, signal: res.signal, output_problems: problems });
    }
    return settle(res.code === 0 ? "resolved" : "rejected", summary, { exit_code: res.code, signal: res.signal });
  } catch (e) { return settle("rejected", String(e.message || e), { exit_code: 1 }); }
}

export function tick() {
  ensure();
  const { tasks, errors, invalid } = loadTasks(); const tnow = now(); const fired = [], skipped = [];
  // witness scan: pending receipts with dead pid -> reject
  for (const name of tasks.keys()) for (const r of receipts(name)) {
    if (r.status === "pending" && now() - Date.parse(r.started_at) > 30000 && !pidAlive(r.pid)) {
      r.status = "rejected"; r.summary = "runner died / pid gone, settled by witness scan"; r.finished_at = iso(now()); writeReceipt(r);
    }
  }
  const fire = (t, s, { consumed = null, stale = false, retryAttempt = 0, slotMs = null } = {}) => {
    const today = new Date().toDateString(); if (s.day !== today) { s.day = today; s.runs_today = 0; }
    if (slotMs !== null) s.last_slot_ms = slotMs;
    s.last_start_ms = tnow; s.runs_today++; s.blocked_since_ms = null;
    if (consumed) applyConsumed(s, consumed);
    saveState(s);
    const args = [import.meta.path, "run-one", t.name, "--retry-attempt", String(retryAttempt)];
    if (consumed) args.push("--consumed", JSON.stringify(consumed));
    if (stale) args.push("--stale");
    const child = spawn(process.execPath, args, { detached: true, stdio: "ignore", env: process.env });
    child.unref(); fired.push(t.name);
  };
  for (const t of tasks.values()) {
    if (!t.enabled) continue;
    const s = getState(t.name);
    const running = receipts(t.name).some(r => r.status === "pending" && pidAlive(r.pid));
    if (running) { skipped.push({ task: t.name, reason: "overlap" }); continue; }
    const today = new Date().toDateString(); if (s.day !== today) { s.day = today; s.runs_today = 0; }
    if (t.max_runs_per_day && s.runs_today >= t.max_runs_per_day) { skipped.push({ task: t.name, reason: "circuit-breaker" }); continue; }
    // declared retry due: re-fire, no sleeping in tick
    if (s.retry?.next_retry_ms && tnow >= s.retry.next_retry_ms) {
      const { attempts_used, consumed, stale } = s.retry;
      s.retry = { ...s.retry, next_retry_ms: null }; saveState(s);
      fire(t, s, { consumed, stale, retryAttempt: attempts_used });
      continue;
    }
    if (depsOf(t).length) {
      // skip edges: advance watermark past rejected settlement, no fire
      let a = assess(t, tasks, invalid, s);
      while (a.skips.length) {
        for (const sk of a.skips) {
          applyConsumed(s, { [sk.unit]: { sequence: sk.sequence, run_id: sk.run_id, subsumed: [], subsumed_count: 0, skipped: true } });
          s.skipped = [...(s.skipped || []), { unit: sk.unit, sequence: sk.sequence, run_id: sk.run_id, at: iso(tnow) }].slice(-20);
        }
        saveState(s); a = assess(t, tasks, invalid, s);
      }
      if (!a.ready) {
        if (!s.blocked_since_ms) { s.blocked_since_ms = tnow; saveState(s); }
        skipped.push({ task: t.name, reason: "blocked", blocked: a.blocked });
        continue;
      }
      // clock: floor only when declared; default schedule removed
      if (t.schedule && t.clock === "floor") {
        const due = dueAt(t, s, tnow);
        if (due === null || tnow < due) { skipped.push({ task: t.name, reason: "clock-floor" }); continue; }
        fire(t, s, { consumed: a.consumed, stale: a.stale, slotMs: t.schedule.kind === "interval" ? tnow : due });
      } else {
        fire(t, s, { consumed: a.consumed, stale: a.stale });
      }
      continue;
    }
    const due = dueAt(t, s, tnow);
    if (due === null || tnow < due) continue;
    if (t.schedule.kind === "on-boot") s.boot_id = bootId();
    fire(t, s, { slotMs: t.schedule.kind === "interval" ? tnow : due });
  }
  atomic(join(STATE, "heartbeat.json"), { ts: iso(tnow), fired, skipped, errors });
  return { fired, skipped, errors };
}
export function status() {
  const { tasks, errors, invalid } = loadTasks(); const tnow = now();
  return { heartbeat: readJson(join(STATE, "heartbeat.json")), errors, tasks: [...tasks.values()].map(t => {
    const s = getState(t.name); const rs = receipts(t.name); const last = rs[rs.length - 1];
    const deps = depsOf(t);
    const a = deps.length ? assess(t, tasks, invalid, s) : null;
    const blocked = a && !a.ready ? a.blocked.map(b => ({
      ...b,
      blocked_since: s.blocked_since_ms ? iso(s.blocked_since_ms) : null,
      escalation_due: s.blocked_since_ms ? iso(s.blocked_since_ms + b.deadline_secs * 1000) : null,
    })) : [];
    const scheduleIgnored = deps.length > 0 && !!t.schedule && t.clock !== "floor";
    const due = t.enabled && !scheduleIgnored && !deps.length ? dueAt(t, s, tnow)
      : t.enabled && t.clock === "floor" ? dueAt(t, s, tnow) : null;
    return { name: t.name, owner: t.owner || null, enabled: !!t.enabled, schedule: t.schedule || null,
      ...(scheduleIgnored ? { schedule_ignored: true, clock: "removed (default with depends_on)" } : t.clock ? { clock: t.clock } : {}),
      next_due: due !== null && isFinite(due) ? iso(due) : null,
      running: rs.some(r => r.status === "pending" && pidAlive(r.pid)),
      last_status: last?.status || null, last_summary: last?.summary || null,
      failure_streak: s.failure_streak || 0, spawns_agent: !!t.spawns_agent,
      depends_on: deps, outputs: t.outputs || {},
      last_sequence: s.sequence || last?.sequence || 0,
      consumed: s.consumed || {}, watermarks: s.watermarks || {},
      ...(s.skipped?.length ? { skipped: s.skipped } : {}),
      blocked,
      blocked_since: blocked.length && s.blocked_since_ms ? iso(s.blocked_since_ms) : null,
      escalation_due: blocked.length ? blocked.map(b => b.escalation_due).filter(Boolean).sort()[0] || null : null,
      retry: { declared: t.retry || null,
        attempts_used: s.retry?.attempts_used ?? s.retry_attempts ?? 0,
        next_retry_at: s.retry?.next_retry_ms ? iso(s.retry.next_retry_ms) : null },
    };
  }) };
}

if (import.meta.main) {
  const [cmd, arg, ...rest] = process.argv.slice(2);
  if (cmd === "tick") console.log(JSON.stringify(tick()));
  else if (cmd === "status") console.log(JSON.stringify(status(), null, 2));
  else if (cmd === "list") console.log([...loadTasks().tasks.keys()].join("\n"));
  else if (cmd === "history") console.log(JSON.stringify(receipts(arg).slice(-20), null, 2));
  else if (cmd === "run-one") {
    const opt = (flag) => { const i = rest.indexOf(flag); return i >= 0 ? rest[i + 1] : null; };
    const r = await runOne(arg, { consumed: opt("--consumed") ? JSON.parse(opt("--consumed")) : null,
      stale: rest.includes("--stale"), retryAttempt: Number(opt("--retry-attempt") || 0) });
    console.log(JSON.stringify(r));
  }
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
