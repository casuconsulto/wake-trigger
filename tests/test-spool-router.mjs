#!/usr/bin/env bun
// spool-router fixture tests: tmp roots, no live hooks touched.
// run: bun tests/test-spool-router.mjs
import { mkdtempSync, mkdirSync, writeFileSync, existsSync,
  readdirSync, readFileSync, utimesSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";

const root = mkdtempSync(join(tmpdir(), "spool-router-test-"));
process.env.SPOOL_ROUTER_HANDLERS = join(root, "handlers");
process.env.SPOOL_ROUTER_SPOOL = join(root, "spool");
process.env.SPOOL_ROUTER_STATE = join(root, "state");
const { pass, dropEvent, validateManifest } =
  await import("../router/spool-router.mjs");

let failures = 0;
const check = (name, cond, extra = "") => {
  console.log(`${cond ? "ok" : "FAIL"} ${name}${cond ? "" : " " + extra}`);
  if (!cond) failures++;
};
const mkHandler = (name, manifest, extra = {}) => {
  const dir = join(root, "handlers", name);
  mkdirSync(join(dir, "state"), { recursive: true });
  writeFileSync(join(dir, "handler.json"), JSON.stringify(manifest));
  writeFileSync(join(dir, "PROMPT.md"), `# ${name}\n`);
  for (const [f, c] of Object.entries(extra)) writeFileSync(join(dir, f), c);
  for (const s of ["in", "processing", "out", "rejected"])
    mkdirSync(join(root, "spool", name, s), { recursive: true });
  return dir;
};
const base = (name, over = {}) => ({
  name, version: 1, enabled: true, detector: { type: "spool-drop" },
  delivery: { surface: "side_chat", to: "test" }, trust: "local",
  dedupe: { key: "event_id", window_secs: 3600 },
  outage: { wake_after_consecutive_failures: 3 },
  receipt: { required: true, deadline_secs: 60, proof: "receipt exists" },
  max_wakes_per_day: 2, ...over,
});

// invalid manifest skipped, valid handler still routes
mkHandler("broken", { name: "nope", version: 1 });
mkHandler("alpha", base("alpha"));
check("validateManifest flags name mismatch",
  validateManifest({ name: "x", version: 1 }, "y").length > 0);

// dry-run silent on empty spool, no heartbeat written
let d = pass({ dryRun: true });
check("dry-run silent empty", d.decision === "silent");
check("dry-run writes no heartbeat",
  !existsSync(join(root, "state", "heartbeat.json")));

// synthetic event: dry-run reports would-wake without claiming
dropEvent(join(root, "spool", "alpha"),
  { id: "evt-1", event_id: "k1", kind: "test", ts: 1, payload: {} });
d = pass({ dryRun: true });
check("dry-run would-wake silent", d.decision === "silent" && d.dry_run === true);
check("dry-run did not claim",
  existsSync(join(root, "spool", "alpha", "in", "evt-1.json")));

// live pass claims oldest, wake payload complete, heartbeat moves
d = pass();
check("wake on synthetic event", d.decision === "wake" &&
  d.payload.handler === "alpha" && d.payload.event_id === "evt-1");
check("claimed by move", existsSync(d.payload.claimed_path) &&
  !existsSync(join(root, "spool", "alpha", "in", "evt-1.json")));
check("heartbeat written with spool ages",
  existsSync(join(root, "state", "heartbeat.json")));

// woken agent writes receipt; next pass silent
writeFileSync(d.payload.out_path, JSON.stringify(
  { id: "evt-1", handler: "alpha", status: "done", summary: "ok",
    proof: "receipt exists", ts: Math.floor(Date.now() / 1000) }));
d = pass();
check("silent after receipt", d.decision === "silent");

// dedupe: same event_id inside window rejected, no wake spent
dropEvent(join(root, "spool", "alpha"),
  { id: "evt-2", event_id: "k1", kind: "test", ts: 2, payload: {} });
d = pass();
check("duplicate dropped silent", d.decision === "silent");
check("duplicate in rejected with reason",
  existsSync(join(root, "spool", "alpha", "rejected", "evt-2.json")) &&
  readFileSync(join(root, "spool", "alpha", "rejected",
    "evt-2.json.reason.json"), "utf8").includes("duplicate"));

// circuit breaker: max 2/day, one already spent; second wakes,
// third queues and breach event wakes once
dropEvent(join(root, "spool", "alpha"),
  { id: "evt-3", event_id: "k3", kind: "test", ts: 3, payload: {} });
check("second wake under cap", pass().payload?.event_id === "evt-3");
dropEvent(join(root, "spool", "alpha"),
  { id: "evt-4", event_id: "k4", kind: "test", ts: 4, payload: {} });
d = pass();
check("breach wakes once", d.decision === "wake" &&
  d.payload.event_kind === "circuit_breaker", JSON.stringify(d));
d = pass();
check("over-cap event queues unclaimed", d.decision === "silent" &&
  existsSync(join(root, "spool", "alpha", "in", "evt-4.json")));

// disabled handler never claims
mkHandler("beta", base("beta", { enabled: false }));
dropEvent(join(root, "spool", "beta"),
  { id: "evt-b", event_id: "kb", kind: "test", ts: 5, payload: {} });
check("disabled handler silent", pass().decision === "silent");

// outage escalation: failing poll detector wakes once at threshold
mkHandler("gamma", base("gamma", {
  detector: { type: "poll", script: "detect.sh", interval_secs: 1,
    timeout_secs: 5 },
  max_wakes_per_day: 50,
}), { "detect.sh": "#!/usr/bin/env bash\necho boom >&2\nexit 1\n" });
let outageWakes = 0;
for (let i = 0; i < 6; i++) {
  // force detector due each pass
  const sp = join(root, "handlers", "gamma", "state", "detector.json");
  if (existsSync(sp)) {
    const st = JSON.parse(readFileSync(sp, "utf8"));
    st.last_run = 0; writeFileSync(sp, JSON.stringify(st));
  }
  d = pass();
  if (d.decision === "wake" && d.payload.event_kind === "detector_outage")
    outageWakes++;
}
check("outage wake exactly once at threshold", outageWakes === 1,
  `got ${outageWakes}`);

// stuck processing: claimed past deadline, no receipt -> one wake
mkHandler("delta", base("delta", { max_wakes_per_day: 50 }));
dropEvent(join(root, "spool", "delta"),
  { id: "evt-d", event_id: "kd", kind: "test", ts: 6, payload: {} });
// delta event is older than alpha's queued evt-4? alpha breaker
// holds evt-4, delta claims fine either way.
d = pass();
check("delta claims", d.payload?.event_id === "evt-d", JSON.stringify(d));
const claimed = d.payload.claimed_path;
const old = new Date(Date.now() - 3600_000);
utimesSync(claimed, old, old);
d = pass();
check("stuck wake surfaces", d.decision === "wake" &&
  d.payload.event_kind === "stuck_handler", JSON.stringify(d));
check("stuck reported once", pass().decision === "silent");

console.log(failures ? `\n${failures} FAILURES` : "\nall ok");
process.exit(failures ? 1 : 0);
