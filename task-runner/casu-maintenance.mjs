#!/usr/bin/env bun
// casu-maintenance: six fixed steps from casu-maintenance-hourly cron
// (migrated dec 29 2026). prints one aggregate json; alert=true when
// any report condition from the cron body trips. exit 1 on hard step
// failure, 0 on threshold-only alert (report_when carries that).
import { spawn } from "node:child_process";
const CASU = "/home/hatch/workspace/casu";
function run(argv, timeoutMs = 900000) {
  return new Promise((resolve) => {
    const c = spawn(argv[0], argv.slice(1), { cwd: CASU, env: process.env });
    let out = "", err = "";
    const t = setTimeout(() => { try { c.kill("SIGTERM"); } catch {} }, timeoutMs);
    c.stdout.on("data", d => out = (out + d).slice(-262144));
    c.stderr.on("data", d => err = (err + d).slice(-65536));
    c.on("error", e => { clearTimeout(t); resolve({ code: 127, out, err: err + e }); });
    c.on("close", code => { clearTimeout(t); resolve({ code, out, err }); });
  });
}
function parseJson(s) {
  try { return JSON.parse(s); } catch {}
  const i = s.indexOf("{"), j = s.lastIndexOf("}");
  if (i >= 0 && j > i) { try { return JSON.parse(s.slice(i, j + 1)); } catch {} }
  return null;
}
const alerts = [], steps = {}; let hardFail = false;
async function step(name, argv, check) {
  const r = await run(argv);
  const j = parseJson(r.out);
  steps[name] = { exit: r.code, ...(j && typeof j === "object" ? pick(j) : {}), tail: (r.out + r.err).slice(-800) };
  if (r.code !== 0) { alerts.push(`${name} exit=${r.code}`); hardFail = true; }
  if (check) check(j, r);
  return { r, j };
}
function pick(j) {
  const keep = ["ok","generated_at","projects","indexed_at","stale","overall","tripwire","verdict","changed","host","entries","disk_free_percent","fetch_error","refresh_error","blockers","blocker","status","summary","signals","divergence","flags","mismatches","embeddings"];
  const o = {}; for (const k of keep) if (k in j) o[k] = k === "signals" ? j[k] : j[k];
  if (Array.isArray(o.projects)) o.projects = o.projects.length;
  return o;
}
await step("publish-doctor", ["bun","run","src/casu.js","publish-doctor","--json"], j => {
  if (!j || j.ok === false) alerts.push("publish-doctor ok=false/unparseable");
});
await step("rag-index", ["bun","run","src/casu.js","rag","index","--json"], j => {
  if (!j) alerts.push("rag index unparseable");
  else {
    if (j.stale) alerts.push("rag stale");
    const st = j.embeddings?.status || j.meta?.embeddings?.status;
    if (st === "unavailable") alerts.push("rag embeddings unavailable");
    steps["rag-index"].indexed_at = j.indexed_at || j.meta?.indexed_at || null;
  }
});
await step("cloudzy-watch", ["bun","run","src/casu.js","cloudzy","watch","--json"], j => {
  if (!j) alerts.push("cloudzy watch unparseable");
  else if (["near","fired"].includes(j.overall)) alerts.push(`cloudzy overall=${j.overall} verdict=${j.verdict || ""} signals=${JSON.stringify(j.signals || [])}`);
});
const snap = await step("snapshot", ["bun","run","src/casu.js","snapshot","all","--json"], j => {
  if (!j || j.ok === false) alerts.push("snapshot failed/unparseable");
});
if (snap.r.code === 0) {
  const st = await run(["git","status","--porcelain","--","snapshots/"], 60000);
  const files = st.out.trim().split("\n").filter(Boolean);
  const tracked = files.filter(f => !f.startsWith("??"));
  steps.snapshot.changed_files = files;
  if (tracked.length) {
    alerts.push(`snapshot diffed: ${tracked.join(", ")}`);
    await run(["git","add","snapshots/"], 60000);
    const cm = await run(["git","commit","-m",`snapshot: ${tracked.map(f=>f.slice(3)).join(", ")}`,"--","snapshots/"], 120000);
    steps.snapshot.commit_exit = cm.code;
    if (cm.code === 0) {
      const pu = await run(["git","push"], 180000);
      steps.snapshot.push_exit = pu.code;
      if (pu.code !== 0) { alerts.push("snapshot push failed"); hardFail = true; }
    } else { alerts.push("snapshot commit failed"); hardFail = true; }
  }
}
for (const host of ["cloudzy","ec2"]) {
  await step(`delegate-${host}`, ["node","src/delegate.js","ingest","--host",host,"--spot"], j => {
    if (!j) { /* delegate may print text; exit code already checked */ steps[`delegate-${host}`].unparsed = true; return; }
    if (j.ok === false || j.refresh_error || j.fetch_error) alerts.push(`delegate ${host} ok=${j.ok} refresh_error=${j.refresh_error||""} fetch_error=${j.fetch_error||""}`);
  });
}
await step("affect-capture", ["bun","scripts/affect-produce.js","capture"], j => {
  const b = j?.blockers || j?.blocker;
  if (b && (Array.isArray(b) ? b.length : true)) alerts.push(`affect capture blockers=${JSON.stringify(b)}`);
});
await step("affect-publish", ["bun","scripts/affect-produce.js","publish"], j => {
  const b = j?.blockers || j?.blocker;
  if (j?.ok === false || (b && (Array.isArray(b) ? b.length : true))) alerts.push(`affect publish failed/blocked=${JSON.stringify(b || j?.status || "")}`);
});
const summary = alerts.length
  ? `casu-maintenance alert: ${alerts.join("; ").slice(0, 400)}`
  : `casu-maintenance ok generated_at=${steps["publish-doctor"]?.generated_at||"?"} projects=${steps["publish-doctor"]?.projects??"?"} rag=${steps["rag-index"]?.indexed_at||"?"} watch=${steps["cloudzy-watch"]?.overall||"?"} delegate cloudzy disk=${steps["delegate-cloudzy"]?.disk_free_percent??"?"}% ec2 disk=${steps["delegate-ec2"]?.disk_free_percent??"?"}%`;
console.log(JSON.stringify({ summary, alert: alerts.length > 0, alerts, steps }));
process.exit(hardFail ? 1 : 0);
