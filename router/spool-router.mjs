#!/usr/bin/env bun
// spool-router core: one generic hook, handlers as directories.
// spec: docs/spool-router.md (oz dec 29 2026). layered shape:
// router routes events; bidipoqo is a destination through its
// signed front door; spools do not merge. local manifest trust.
//
// one pass: reconcile watchers -> run due poll detectors ->
// stuck-processing check -> claim oldest event across enabled
// handlers (dedupe + circuit breaker at claim) -> heartbeat.
// prints one json decision line: {decision:"wake"|"silent",...}
// the hook script (spool-router.sh) translates it to wake/silent.
//
// roots (env-overridable for tests):
//   SPOOL_ROUTER_HANDLERS  default ~/hooks/handlers
//   SPOOL_ROUTER_SPOOL     default ~/hooks/spool
//   SPOOL_ROUTER_STATE     default ~/hooks/state/spool-router
// dry-run (HATCH_HOOK_DRY_RUN=1 or --dry-run): no claims, no
// detector runs, no state writes; reports would-wake as silent.
import {
  existsSync, mkdirSync, readdirSync, readFileSync, renameSync,
  statSync, writeFileSync, appendFileSync, openSync,
} from "node:fs";
import { spawn, spawnSync } from "node:child_process";
import { join, basename } from "node:path";
import { homedir } from "node:os";

const HOME = homedir();
export const roots = () => ({
  handlers: process.env.SPOOL_ROUTER_HANDLERS || join(HOME, "hooks/handlers"),
  spool: process.env.SPOOL_ROUTER_SPOOL || join(HOME, "hooks/spool"),
  state: process.env.SPOOL_ROUTER_STATE || join(HOME, "hooks/state/spool-router"),
});

const now = () => Math.floor(Date.now() / 1000);
const readJson = (p, dflt = null) => {
  try { return JSON.parse(readFileSync(p, "utf8")); } catch { return dflt; }
};
const writeJsonAtomic = (p, obj) => {
  mkdirSync(join(p, ".."), { recursive: true });
  const tmp = `${p}.tmp-${process.pid}`;
  writeFileSync(tmp, JSON.stringify(obj, null, 2) + "\n");
  renameSync(tmp, p);
};
const listJson = (dir) => {
  try {
    return readdirSync(dir).filter((f) => f.endsWith(".json"))
      .map((f) => join(dir, f));
  } catch { return []; }
};

function logLine(stateDir, msg, fields = {}) {
  try {
    mkdirSync(stateDir, { recursive: true });
    appendFileSync(join(stateDir, "router.log"),
      JSON.stringify({ ts: now(), msg, ...fields }) + "\n");
  } catch { /* logging never breaks routing */ }
}

// --- manifest validation: invalid handler skipped, never fatal ---
const DETECTOR_TYPES = ["spool-drop", "poll", "systemd-producer"];
const TRUST_LEVELS = ["local", "signed", "external"];
export function validateManifest(m, dirName) {
  const errs = [];
  if (!m || typeof m !== "object") return ["manifest not an object"];
  if (m.name !== dirName) errs.push(`name ${m.name} != dir ${dirName}`);
  if (m.version !== 1) errs.push("version must be 1");
  if (typeof m.enabled !== "boolean") errs.push("enabled must be boolean");
  if (!DETECTOR_TYPES.includes(m.detector?.type))
    errs.push(`detector.type must be one of ${DETECTOR_TYPES.join("/")}`);
  if (m.detector?.type === "poll") {
    if (!m.detector.script) errs.push("poll detector needs script");
    if (!(m.detector.interval_secs > 0)) errs.push("poll detector needs interval_secs > 0");
  }
  if (!m.delivery?.surface) errs.push("delivery.surface required");
  if (!TRUST_LEVELS.includes(m.trust ?? "local")) errs.push("trust invalid");
  if (!(m.max_wakes_per_day > 0)) errs.push("max_wakes_per_day must be > 0");
  return errs;
}

export function discoverHandlers(r) {
  const out = [];
  let dirs = [];
  try { dirs = readdirSync(r.handlers, { withFileTypes: true }); } catch { return out; }
  for (const d of dirs) {
    if (!d.isDirectory()) continue;
    const dir = join(r.handlers, d.name);
    const manifestPath = join(dir, "handler.json");
    const manifest = readJson(manifestPath);
    const errs = validateManifest(manifest, d.name);
    out.push({
      name: d.name, dir, manifestPath, manifest,
      valid: errs.length === 0, errors: errs,
      spoolDir: join(r.spool, d.name),
      stateDir: join(dir, "state"),
    });
  }
  return out;
}

const ensureSpool = (h) => {
  for (const s of ["in", "processing", "out", "rejected"])
    mkdirSync(join(h.spoolDir, s), { recursive: true });
  mkdirSync(h.stateDir, { recursive: true });
};

// drop an event into a handler's in/ atomically. shared by
// producers, outage/stuck/breach synthesis, and tests.
export function dropEvent(spoolDir, event) {
  const inDir = join(spoolDir, "in");
  mkdirSync(inDir, { recursive: true });
  const p = join(inDir, `${event.id}.json`);
  writeJsonAtomic(p, event);
  return p;
}

// --- watcher reconciliation (subscriber daemons; none in phase 1-2,
// shape per hooks/handlers.json: command/pid/heartbeat/kill switch) ---
function reconcileWatcher(h, r, dryRun) {
  const w = h.manifest.watcher;
  if (!w || dryRun) return null;
  const expand = (p) => p?.replace(/^~\//, HOME + "/");
  if (w.off_file && existsSync(expand(w.off_file))) return null;
  if (w.off_env && process.env[w.off_env] === "off") return null;
  let alive = false;
  try {
    const pid = Number(readFileSync(expand(w.pid_file), "utf8").trim());
    if (pid > 0) {
      process.kill(pid, 0);
      const cmd = readFileSync(`/proc/${pid}/cmdline`, "utf8");
      alive = (w.cmd_match || []).every((s) => cmd.includes(s));
    }
  } catch { alive = false; }
  if (alive) return null;
  // restart within budget (default 5/600s), then one alert event.
  const statePath = join(h.stateDir, "watcher.json");
  const st = readJson(statePath, { restarts: [], alerted: false });
  const budget = h.manifest.watcher.restart_budget || { max_restarts: 5, window_secs: 600 };
  st.restarts = st.restarts.filter((t) => now() - t < budget.window_secs);
  if (st.restarts.length >= budget.max_restarts) {
    if (!st.alerted) {
      st.alerted = true;
      writeJsonAtomic(statePath, st);
      dropEvent(h.spoolDir, {
        id: `watcher-outage-${h.name}-${now()}`,
        event_id: `watcher-outage:${h.name}:${st.restarts[0]}`,
        kind: "watcher_outage", ts: now(), source: "spool-router",
        payload: { handler: h.name, restarts_in_window: st.restarts.length,
          pid_file: w.pid_file, log_file: w.log_file || null },
      });
      logLine(r.state, "watcher budget exhausted", { handler: h.name });
    }
    return null;
  }
  try {
    const logFd = w.log_file ? openSync(expand(w.log_file), "a") : "ignore";
    const [cmd, ...args] = w.command.map(expand);
    const child = spawn(cmd, args, {
      cwd: w.cwd ? expand(w.cwd) : undefined, detached: true,
      stdio: ["ignore", logFd, logFd], env: { ...process.env, ...(w.env || {}) },
    });
    child.unref();
    st.restarts.push(now()); st.alerted = false;
    writeJsonAtomic(statePath, st);
    logLine(r.state, "watcher restarted", { handler: h.name, pid: child.pid });
  } catch (e) {
    logLine(r.state, "watcher restart failed", { handler: h.name, error: String(e) });
  }
  return null;
}

// --- poll detectors: router-scheduled, timeout, outage escalation ---
function runDetector(h, r, dryRun) {
  const det = h.manifest.detector;
  if (det.type !== "poll" || !h.manifest.enabled || dryRun) return;
  const statePath = join(h.stateDir, "detector.json");
  const st = readJson(statePath, {
    last_run: 0, consecutive_failures: 0, outage_reported: false,
    first_failure_ts: null,
  });
  if (now() - st.last_run < det.interval_secs) return;
  st.last_run = now();
  const script = join(h.dir, det.script);
  const timeoutMs = (det.timeout_secs || 60) * 1000;
  const res = spawnSync("bash", [script], {
    timeout: timeoutMs, encoding: "utf8",
    env: { ...process.env, HANDLER_DIR: h.dir, HANDLER_NAME: h.name,
      SPOOL_IN: join(h.spoolDir, "in"), STATE_DIR: h.stateDir,
      HATCH_HOOK_DRY_RUN: "0" },
  });
  const failed = res.error?.code === "ETIMEDOUT" || res.status !== 0;
  if (!failed) {
    st.consecutive_failures = 0; st.outage_reported = false;
    st.first_failure_ts = null;
    writeJsonAtomic(statePath, st);
    return;
  }
  if (st.consecutive_failures === 0) st.first_failure_ts = now();
  st.consecutive_failures += 1;
  const threshold = h.manifest.outage?.wake_after_consecutive_failures ?? 3;
  const err = res.error?.code === "ETIMEDOUT"
    ? `detector timeout after ${det.timeout_secs || 60}s`
    : `detector exit ${res.status}: ${(res.stderr || "").slice(-500)}`;
  logLine(r.state, "detector failure",
    { handler: h.name, failures: st.consecutive_failures, error: err });
  if (st.consecutive_failures >= threshold && !st.outage_reported) {
    st.outage_reported = true;
    dropEvent(h.spoolDir, {
      id: `outage-${h.name}-${now()}`,
      event_id: `outage:${h.name}:${st.first_failure_ts}`,
      kind: "detector_outage", ts: now(), source: "spool-router",
      payload: { handler: h.name,
        consecutive_failures: st.consecutive_failures, error: err },
    });
  }
  writeJsonAtomic(statePath, st);
}

// --- stuck processing: claimed, no receipt past deadline -> one wake ---
function checkStuck(h, r, dryRun) {
  if (!h.manifest.enabled || dryRun) return;
  const deadline = h.manifest.receipt?.deadline_secs ?? 3600;
  const statePath = join(h.stateDir, "stuck.json");
  const st = readJson(statePath, { reported: {} });
  let changed = false;
  for (const p of listJson(join(h.spoolDir, "processing"))) {
    const id = basename(p, ".json");
    if (st.reported[id]) continue;
    if (existsSync(join(h.spoolDir, "out", `${id}.json`))) continue;
    const age = now() - Math.floor(statSync(p).mtimeMs / 1000);
    if (age < deadline) continue;
    st.reported[id] = now(); changed = true;
    dropEvent(h.spoolDir, {
      id: `stuck-${id}`, event_id: `stuck:${id}`, kind: "stuck_handler",
      ts: now(), source: "spool-router",
      payload: { handler: h.name, stuck_event_id: id,
        claimed_path: p, age_secs: age, deadline_secs: deadline },
    });
    logLine(r.state, "stuck handler surfaced", { handler: h.name, id, age });
  }
  if (changed) writeJsonAtomic(statePath, st);
}

// --- claim: oldest first across handlers, dedupe, circuit breaker ---
function claimNext(handlers, r, dryRun) {
  const candidates = [];
  for (const h of handlers) {
    if (!h.valid || !h.manifest.enabled) continue;
    for (const p of listJson(join(h.spoolDir, "in"))) {
      try { candidates.push({ h, p, mtime: statSync(p).mtimeMs }); } catch {}
    }
  }
  candidates.sort((a, b) => a.mtime - b.mtime);

  for (const { h, p } of candidates) {
    const event = readJson(p);
    if (!event?.id) {
      if (!dryRun) {
        const dest = join(h.spoolDir, "rejected", basename(p));
        try { renameSync(p, dest); } catch {}
        writeJsonAtomic(`${dest}.reason.json`,
          { reason: "unparseable event", ts: now() });
        logLine(r.state, "rejected unparseable", { handler: h.name, path: p });
      }
      continue;
    }
    const dedupeKey = event[h.manifest.dedupe?.key || "event_id"] ?? event.id;
    const windowSecs = h.manifest.dedupe?.window_secs ?? 86400;
    const dedupePath = join(h.stateDir, "dedupe.json");
    const dedupe = readJson(dedupePath, {});
    const seenAt = dedupe[dedupeKey];
    if (seenAt && now() - seenAt < windowSecs) {
      if (!dryRun) {
        const dest = join(h.spoolDir, "rejected", basename(p));
        try { renameSync(p, dest); } catch { continue; }
        writeJsonAtomic(`${dest}.reason.json`,
          { reason: "duplicate", dedupe_key: dedupeKey, first_seen: seenAt, ts: now() });
        logLine(r.state, "duplicate dropped", { handler: h.name, dedupe_key: dedupeKey });
      }
      continue;
    }
    // circuit breaker (router-synthesized breach/outage/stuck events
    // bypass: they are the alarm, not the flood)
    const bypass = ["circuit_breaker", "detector_outage",
      "watcher_outage", "stuck_handler"].includes(event.kind);
    const wakesPath = join(h.stateDir, "wakes.json");
    const today = new Date().toISOString().slice(0, 10);
    const wakes = readJson(wakesPath, { date: today, count: 0, breach_reported: false });
    if (wakes.date !== today) { wakes.date = today; wakes.count = 0; wakes.breach_reported = false; }
    if (!bypass && wakes.count >= h.manifest.max_wakes_per_day) {
      if (!dryRun && !wakes.breach_reported) {
        wakes.breach_reported = true;
        writeJsonAtomic(wakesPath, wakes);
        dropEvent(h.spoolDir, {
          id: `circuit-breaker-${h.name}-${today}`,
          event_id: `circuit-breaker:${h.name}:${today}`,
          kind: "circuit_breaker", ts: now(), source: "spool-router",
          payload: { handler: h.name, max_wakes_per_day: h.manifest.max_wakes_per_day,
            wakes_today: wakes.count },
        });
        logLine(r.state, "circuit breaker breach", { handler: h.name });
        // claim the breach event this same pass: rescan once.
        // breach_reported is now set, so recursion cannot re-drop;
        // queued over-cap events stay held, breach bypasses.
        return claimNext(handlers, r, dryRun);
      }
      continue;
    }
    if (dryRun) {
      return { decision: "silent", dry_run: true,
        reason: `would wake handler ${h.name} for event ${event.id}`,
        payload: { handler: h.name, event_id: event.id, dry_run: true } };
    }
    const claimedPath = join(h.spoolDir, "processing", basename(p));
    try { renameSync(p, claimedPath); } catch { continue; }
    dedupe[dedupeKey] = now();
    // prune dedupe set to window
    for (const [k, t] of Object.entries(dedupe))
      if (now() - t >= windowSecs) delete dedupe[k];
    writeJsonAtomic(dedupePath, dedupe);
    if (!bypass) { wakes.count += 1; writeJsonAtomic(wakesPath, wakes); }
    return {
      decision: "wake",
      reason: `spool-router: ${h.name} event ${event.id}`,
      payload: {
        kind: "spool_router_event", handler: h.name, event_id: event.id,
        event_kind: event.kind || "event", claimed_path: claimedPath,
        manifest_path: h.manifestPath,
        prompt_path: join(h.dir, "PROMPT.md"),
        delivery: h.manifest.delivery, trust: h.manifest.trust ?? "local",
        receipt: h.manifest.receipt || { required: true },
        out_path: join(h.spoolDir, "out", `${event.id}.json`),
        event,
      },
    };
  }
  return null;
}

function heartbeat(handlers, r) {
  const rows = handlers.map((h) => {
    const inFiles = listJson(join(h.spoolDir, "in"));
    let oldestAge = null;
    for (const p of inFiles) {
      try {
        const age = now() - Math.floor(statSync(p).mtimeMs / 1000);
        oldestAge = oldestAge === null ? age : Math.max(oldestAge, age);
      } catch {}
    }
    return { name: h.name, valid: h.valid, enabled: h.manifest?.enabled ?? null,
      errors: h.valid ? undefined : h.errors,
      spool_in_count: inFiles.length, spool_in_oldest_age_secs: oldestAge,
      processing_count: listJson(join(h.spoolDir, "processing")).length };
  });
  writeJsonAtomic(join(r.state, "heartbeat.json"),
    { ts: now(), iso: new Date().toISOString(), handlers: rows });
}

export function pass({ dryRun = false } = {}) {
  const r = roots();
  const handlers = discoverHandlers(r);
  for (const h of handlers) {
    if (!h.valid) {
      if (!dryRun) logLine(r.state, "invalid manifest skipped",
        { handler: h.name, errors: h.errors });
      continue;
    }
    if (!dryRun) ensureSpool(h);
  }
  const valid = handlers.filter((h) => h.valid);
  for (const h of valid) reconcileWatcher(h, r, dryRun);
  for (const h of valid) runDetector(h, r, dryRun);
  for (const h of valid) checkStuck(h, r, dryRun);
  const decision = claimNext(valid, r, dryRun);
  if (!dryRun) heartbeat(handlers, r);
  return decision ?? { decision: "silent", reason: "no handler events",
    payload: { handlers: valid.map((h) => h.name) } };
}

if (import.meta.main) {
  const dryRun = process.argv.includes("--dry-run") ||
    process.env.HATCH_HOOK_DRY_RUN === "1";
  try {
    console.log(JSON.stringify(pass({ dryRun })));
  } catch (e) {
    // router failure must look like quiet to the hook, never crash it;
    // heartbeat staleness is the dead-man signal.
    console.log(JSON.stringify({ decision: "silent",
      reason: `router error: ${e.message}`, payload: { error: String(e) } }));
    process.exitCode = 0;
  }
}
