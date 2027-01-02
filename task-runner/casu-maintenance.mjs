#!/usr/bin/env bun
// casu-maintenance: six fixed steps from casu-maintenance-hourly cron
// (migrated dec 29 2026). prints one aggregate json.
//
// semantics (2026-12-31): every finding is hard | alert | info.
// hard = step failed (exit nonzero, unparseable, commit/push fail);
// alert = threshold tripped, work itself ran; info = expected churn
// (snapshot diff: volatile snapshots diff hourly by design, kb
// snapshots.md). summary leads with hard failures, then alerts, then
// info, then a compact per-step receipt — an info flood must never
// bury a hard failure in the truncated summary. exit 1 iff hard;
// alert=true iff hard or alert (report_when carries threshold-only).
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
function pick(j) {
  const keep = ["ok","generated_at","projects","indexed_at","stale","overall","tripwire","verdict","changed","host","entries","disk_free_percent","fetch_error","refresh_error","blockers","blocker","status","summary","signals","divergence","flags","mismatches","embeddings"];
  const o = {}; for (const k of keep) if (k in j) o[k] = j[k];
  if (Array.isArray(o.projects)) o.projects = o.projects.length;
  return o;
}

/** delegate ok=false detail: never bare empty error fields. names the
 * hard flags that made it false; empty refresh/fetch errors are
 * labeled none-reported, not printed as blanks. pure. */
export function delegateDetail(host, j) {
  const errs = [];
  if (j?.refresh_error) errs.push(`refresh_error=${j.refresh_error}`);
  if (j?.fetch_error) errs.push(`fetch_error=${j.fetch_error}`);
  // informational kinds mirror INFORMATIONAL_FLAG_KINDS in
  // casu/src/delegate.js: running units outside desired, resolved
  // debt, expected-inactive, on-demand resting — never divergence.
  const hardFlags = (j?.flags || []).filter(f =>
    !["delegate-extra", "delegate-divergence-resolved",
      "delegate-expected-inactive",
      "delegate-on-demand-resting"].includes(f.kind));
  const parts = [`delegate ${host} ok=${j?.ok}`];
  if (hardFlags.length)
    parts.push(hardFlags.map(f => `${f.kind}: ${f.detail}`).join("; "));
  if (errs.length) parts.push(errs.join(" "));
  else if (!hardFlags.length)
    parts.push("refresh/fetch errors: none reported, no hard flags (unexplained ok=false)");
  else parts.push("refresh/fetch errors: none reported");
  return parts.join(" | ");
}

/** summary: hard first, then alerts, then info, then per-step
 * receipt. each section capped so no section floods the others. pure. */
export function summarize(findings, steps) {
  const by = (level) => findings.filter(f => f.level === level)
    .map(f => f.msg);
  const cap = (msgs, n) => { const t = msgs.join("; ");
    return t.length > n ? t.slice(0, n - 1).replace(/;[^;]*$/, "") + "…" : t; };
  const receipt = Object.entries(steps)
    .map(([name, s]) => `${name}=${s.status}`).join(" ");
  const sections = [];
  if (by("hard").length) sections.push(`hard failures: ${cap(by("hard"), 500)}`);
  if (by("alert").length) sections.push(`alerts: ${cap(by("alert"), 300)}`);
  if (by("info").length) sections.push(`info: ${cap(by("info"), 200)}`);
  const head = sections.length
    ? `casu-maintenance ${sections.join(" | ")}`
    : `casu-maintenance ok generated_at=${steps["publish-doctor"]?.generated_at||"?"} projects=${steps["publish-doctor"]?.projects??"?"} rag=${steps["rag-index"]?.indexed_at||"?"} watch=${steps["cloudzy-watch"]?.overall||"?"} delegate cloudzy disk=${steps["delegate-cloudzy"]?.disk_free_percent??"?"}% ec2 disk=${steps["delegate-ec2"]?.disk_free_percent??"?"}%`;
  return `${head} | steps: ${receipt}`;
}

async function main() {
  const findings = [], steps = {};
  const find = (level, step, msg) => findings.push({ level, step, msg });
  async function step(name, argv, check) {
    const r = await run(argv);
    const j = parseJson(r.out);
    steps[name] = { exit: r.code, status: "ok",
      ...(j && typeof j === "object" ? pick(j) : {}),
      tail: (r.out + r.err).slice(-800) };
    if (r.code !== 0) find("hard", name, `${name} exit=${r.code}`);
    if (check) check(j, r);
    // receipt status = worst finding level for this step
    const rank = { ok: 0, info: 1, alert: 2, hard: 3 };
    for (const f of findings.filter(f => f.step === name))
      if (rank[f.level] > rank[steps[name].status]) steps[name].status = f.level;
    return { r, j };
  }

  await step("publish-doctor", ["bun","run","src/casu.js","publish-doctor","--json"], j => {
    if (!j) find("hard", "publish-doctor", "publish-doctor unparseable");
    else if (j.ok === false) find("hard", "publish-doctor", "publish-doctor ok=false");
  });
  await step("rag-index", ["bun","run","src/casu.js","rag","index","--json"], j => {
    if (!j) find("hard", "rag-index", "rag index unparseable");
    else {
      if (j.stale) find("alert", "rag-index", "rag stale");
      const st = j.embeddings?.status || j.meta?.embeddings?.status;
      if (st === "unavailable") find("alert", "rag-index", "rag embeddings unavailable");
      steps["rag-index"].indexed_at = j.indexed_at || j.meta?.indexed_at || null;
    }
  });
  await step("cloudzy-watch", ["bun","run","src/casu.js","cloudzy","watch","--json"], j => {
    if (!j) find("hard", "cloudzy-watch", "cloudzy watch unparseable");
    else if (["near","fired"].includes(j.overall))
      find("alert", "cloudzy-watch", `cloudzy overall=${j.overall} verdict=${j.verdict || ""} signals=${JSON.stringify(j.signals || [])}`);
  });
  const snap = await step("snapshot", ["bun","run","src/casu.js","snapshot","all","--json"], j => {
    if (!j) find("hard", "snapshot", "snapshot unparseable");
    else if (j.ok === false) find("hard", "snapshot", "snapshot ok=false");
  });
  if (snap.r.code === 0) {
    const st = await run(["git","status","--porcelain","--","snapshots/"], 60000);
    // no trim(): porcelain first line may start with a space (XY
    // status), trimming eats it and slice(3) eats the filename
    const files = st.out.split("\n").filter(Boolean);
    const tracked = files.filter(f => !f.startsWith("??"));
    steps.snapshot.changed_files = files;
    if (tracked.length) {
      // informational per kb/snapshots.md: volatile snapshots
      // (progress/transactions/queue) diff hourly by design; the
      // commit+push is the mechanism, failure is the signal.
      const names = tracked.map(f => f.slice(3));
      find("info", "snapshot",
        `snapshot diffed ${names.length} file(s): ${names.slice(0, 3).join(", ")}${names.length > 3 ? ` +${names.length - 3} more` : ""}`);
      steps.snapshot.status = "info";
      await run(["git","add","snapshots/"], 60000);
      const cm = await run(["git","commit","-m",`snapshot: ${names.length} file(s) changed`,"--","snapshots/"], 120000);
      steps.snapshot.commit_exit = cm.code;
      if (cm.code === 0) {
        const pu = await run(["git","push"], 180000);
        steps.snapshot.push_exit = pu.code;
        if (pu.code !== 0) { find("hard", "snapshot", "snapshot push failed"); steps.snapshot.status = "hard"; }
      } else { find("hard", "snapshot", "snapshot commit failed"); steps.snapshot.status = "hard"; }
    }
  }
  for (const host of ["cloudzy","ec2"]) {
    await step(`delegate-${host}`, ["node","src/delegate.js","ingest","--host",host,"--spot"], j => {
      if (!j) { steps[`delegate-${host}`].unparsed = true; return; }
      if (j.ok === false || j.refresh_error || j.fetch_error)
        find("hard", `delegate-${host}`, delegateDetail(host, j));
    });
  }
  await step("affect-capture", ["bun","scripts/affect-produce.js","capture"], j => {
    const b = j?.blockers || j?.blocker;
    if (b && (Array.isArray(b) ? b.length : true))
      find("alert", "affect-capture", `affect capture blockers=${JSON.stringify(b)}`);
  });
  await step("affect-publish", ["bun","scripts/affect-produce.js","publish"], j => {
    const b = j?.blockers || j?.blocker;
    if (j?.ok === false || (b && (Array.isArray(b) ? b.length : true)))
      find("alert", "affect-publish", `affect publish failed/blocked=${JSON.stringify(b || j?.status || "")}`);
  });

  const hard = findings.some(f => f.level === "hard");
  const alert = findings.some(f => f.level === "hard" || f.level === "alert");
  console.log(JSON.stringify({
    summary: summarize(findings, steps), alert,
    alerts: findings.filter(f => f.level !== "info").map(f => f.msg),
    findings, steps }));
  process.exit(hard ? 1 : 0);
}

if (import.meta.main) await main();
