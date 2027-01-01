#!/usr/bin/env bun
// task flows doctor checks (slice 5). pure function over a
// scheduler status document + optional prior progress sample:
// wedged scheduler is progress not advancing, not health green.
// checks: scheduler-wedged, blocked-past-deadline,
// unacked-events-aging, subscriber-stale. each finding names
// unit/event/subscriber and age; empty findings = healthy.
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { homedir } from "node:os";

export function doctorChecks(status, { nowMs = Date.now(),
  priorProgress = null, priorAtMs = null,
  wedgeSecs = 180, unackedSecs = 3600, staleSecs = 300 } = {}) {
  const findings = [];
  if (!status || status.ok === false)
    return [{ check: "scheduler-unavailable",
      detail: status?.error || "no status document" }];
  const atMs = status.at ? Date.parse(status.at) : nowMs;
  const prog = status.progress || {};
  // wedged: last tick old, or tick counter not advancing between
  // samples while time passes. health ok alone proves nothing.
  if (prog.last_tick_at &&
      nowMs - Date.parse(prog.last_tick_at) > wedgeSecs * 1000)
    findings.push({ check: "scheduler-wedged",
      detail: `last tick ${prog.last_tick_at}, ` +
        `${Math.round((nowMs - Date.parse(prog.last_tick_at)) / 1000)}s ago`,
      ticks: prog.ticks });
  else if (priorProgress && priorAtMs &&
      nowMs - priorAtMs > wedgeSecs * 1000 &&
      (prog.ticks || 0) <= (priorProgress.ticks || 0))
    findings.push({ check: "scheduler-wedged",
      detail: `tick counter stuck at ${prog.ticks} over ` +
        `${Math.round((nowMs - priorAtMs) / 1000)}s`,
      ticks: prog.ticks });
  if (status.next_deadline &&
      Date.parse(status.next_deadline) < nowMs - wedgeSecs * 1000)
    findings.push({ check: "scheduler-wedged",
      detail: `next_deadline ${status.next_deadline} in the past` });
  for (const u of status.units || []) {
    if (!u.enabled || !u.blocked?.length || !u.blocked_since) continue;
    const dl = Math.min(...u.blocked.map(b => b.deadline_secs || 86400));
    const age = (nowMs - Date.parse(u.blocked_since)) / 1000;
    if (age > dl)
      findings.push({ check: "blocked-past-deadline", unit: u.name,
        detail: u.blocked.map(b => `${b.unit}: ${b.reason}`).join("; "),
        blocked_since: u.blocked_since, deadline_secs: dl,
        age_secs: Math.round(age) });
  }
  for (const ev of status.events || []) {
    if (ev.status !== "queued" && ev.status !== "leased") continue;
    const age = (nowMs - Date.parse(ev.created_at)) / 1000;
    if (age > unackedSecs)
      findings.push({ check: "unacked-events-aging", unit: ev.unit,
        event: ev.id, status: ev.status,
        blocked_no_advertiser: !!ev.blocked_no_advertiser,
        age_secs: Math.round(age) });
  }
  for (const sub of status.subscribers || []) {
    if (!sub.last_seen) continue;
    const age = (nowMs - Date.parse(sub.last_seen)) / 1000;
    if (age > staleSecs)
      findings.push({ check: "subscriber-stale", subscriber: sub.id,
        capabilities: sub.capabilities, last_seen: sub.last_seen,
        age_secs: Math.round(age) });
  }
  return findings;
}

if (import.meta.main) {
  const base = (process.env.TASK_FLOWS_URL ||
    "https://api.casuconsulto.click/task-flows").replace(/\/$/, "");
  const tokenFile = process.env.TASK_FLOWS_TOKEN_FILE ||
    join(homedir(), ".config", "task-flows", "token");
  let token = process.env.TASK_FLOWS_TOKEN || "";
  if (!token && existsSync(tokenFile))
    token = readFileSync(tokenFile, "utf8").trim();
  const res = await fetch(`${base}/status`,
    { headers: { authorization: `Bearer ${token}` } });
  const doc = await res.json().catch(() => null);
  const findings = res.status === 200
    ? doctorChecks(doc) : doctorChecks({ ok: false,
        error: `status ${res.status}` });
  console.log(JSON.stringify({ ok: findings.length === 0,
    findings, progress: doc?.progress || null,
    counts: doc?.counts || null }, null, 2));
  process.exit(findings.length ? 1 : 0);
}
