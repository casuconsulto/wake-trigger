// task flows slice 1: graph core. black-box via cli with temp
// TASKS_D per scenario, so tick subprocess spawning is exercised.
import { mkdtempSync, writeFileSync, readFileSync, existsSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os"; import { join } from "node:path";
import { spawnSync } from "node:child_process";
const RUNNER = join(import.meta.dir, "..", "task-runner.mjs");
let pass = 0, fail = 0;
const ok = (c, n) => c ? pass++ : (fail++, console.log("FAIL", n));
const sleep = (ms) => new Promise(s => setTimeout(s, ms));

function scenario() {
  const root = mkdtempSync(join(tmpdir(), "flows-"));
  const env = { ...process.env, TASKS_D: root };
  const cli = (...args) => spawnSync(process.execPath, [RUNNER, ...args], { env, encoding: "utf8", timeout: 30000 });
  const unit = (name, extra) => writeFileSync(join(root, name + ".json"),
    JSON.stringify({ name, enabled: true, report: "never", ...extra }));
  const receipts = (name) => {
    const dir = join(root, "state", "runs", name);
    if (!existsSync(dir)) return [];
    return readdirSync(dir).filter(f => f.endsWith(".json")).sort()
      .map(f => JSON.parse(readFileSync(join(dir, f), "utf8")))
      .sort((a, b) => (a.sequence || 0) - (b.sequence || 0));
  };
  const waitReceipts = async (name, n, status) => {
    for (let i = 0; i < 60; i++) {
      const rs = receipts(name).filter(r => !status || r.status === status);
      if (rs.length >= n) return rs;
      await sleep(150);
    }
    return receipts(name);
  };
  const status = () => JSON.parse(cli("status").stdout);
  const task = (name) => status().tasks.find(t => t.name === name);
  const countFile = (name) => existsSync(join(root, name))
    ? readFileSync(join(root, name), "utf8").trim().split("\n").filter(Boolean).length : 0;
  return { root, cli, unit, receipts, waitReceipts, status, task, countFile };
}
const echoJson = (obj) => ["bash", "-c", `echo '${JSON.stringify(obj)}'`];
const marker = (root, file, extra = "") =>
  ["bash", "-c", `echo ran >> ${join(root, file)}; ${extra} echo '{"summary":"downstream ran"}'`];

// 1. validation: unknown, self, dep cycle, cycle through composition,
// capability mismatch; good schedule unit still fires (criterion 1, 9)
{
  const s = scenario();
  s.unit("good", { command: echoJson({ summary: "good" }), schedule: { kind: "interval", every_secs: 3600 } });
  s.unit("needs-ghost", { command: ["true"], depends_on: ["ghost"] });
  s.unit("selfish", { command: ["true"], depends_on: ["selfish"] });
  s.unit("cyc-a", { command: ["true"], depends_on: ["cyc-b"] });
  s.unit("cyc-b", { command: ["true"], depends_on: ["cyc-a"] });
  s.unit("comp", { run: { tasks: ["inner"], mode: "sequence" } });
  s.unit("inner", { command: ["true"], depends_on: ["comp"] });
  s.unit("producer", { command: echoJson({ summary: "p", outputs: { "thing.made@1": "x" } }),
    outputs: { "thing.made@1": { type: "string" } } });
  s.unit("cap-bad", { command: ["true"], depends_on: [{ unit: "producer", requires: ["thing.made@2"] }] });
  s.unit("cap-ok", { command: ["true"], depends_on: [{ unit: "producer", requires: ["thing.made@1"] }] });
  const st = s.status();
  const errs = st.errors.map(e => `${e.task}: ${e.error}`).join(" | ");
  ok(errs.includes("needs-ghost") && errs.includes("unknown dependency: ghost"), "unknown dep load error");
  ok(errs.includes("selfish") && errs.includes("self-dependency"), "self dep load error");
  ok(errs.includes("cyc-a") && errs.includes("cyc-b") && errs.includes("cycle"), "dep cycle load errors");
  ok(errs.includes("inner") && errs.includes("comp") && errs.includes("cycle"), "cycle through composition");
  ok(errs.includes("cap-bad") && errs.includes("thing.made@2"), "capability version mismatch load error");
  ok(!!s.task("cap-ok") && !!s.task("good"), "valid units load");
  ok(!s.task("cyc-a") && !s.task("needs-ghost"), "invalid units excluded from firing set");
  const tick = JSON.parse(s.cli("tick").stdout);
  ok(tick.fired.includes("good"), "existing schedule unit still fires");
  await s.waitReceipts("good", 1, "resolved");
}

// 2+3. downstream fires on settlement, not clock; no settlement no
// fire, blocked reason named (criteria 2, 3). diamond one trigger.
{
  const s = scenario();
  s.unit("root-a", { command: echoJson({ summary: "a", outputs: { "a.done@1": 1 } }), outputs: { "a.done@1": { type: "number" } } });
  s.unit("root-b", { command: echoJson({ summary: "b" }) });
  s.unit("down", { command: marker(s.root, "down.txt"),
    depends_on: [{ unit: "root-a", requires: ["a.done@1"] }, "root-b"] });
  for (let i = 0; i < 3; i++) s.cli("tick");
  await sleep(400);
  ok(s.countFile("down.txt") === 0, "no settlement, no fire (3 ticks)");
  let d = s.task("down");
  ok(d.blocked.length === 2 && d.blocked.every(b => /no fresh settlement|pending/.test(b.reason)), "blocked reasons named");
  ok(!!d.blocked_since && !!d.escalation_due, "blocked_since + escalation_due in status");
  s.cli("run", "root-a");
  s.cli("tick"); await sleep(400);
  ok(s.countFile("down.txt") === 0, "diamond: one of two fresh, no fire");
  s.cli("run", "root-b");
  const tick = JSON.parse(s.cli("tick").stdout);
  ok(tick.fired.includes("down"), "downstream fires on settlement");
  const rs = await s.waitReceipts("down", 1, "resolved");
  ok(s.countFile("down.txt") === 1, "diamond: exactly one trigger");
  ok(rs[0].consumed["root-a"].sequence === 1 && rs[0].consumed["root-b"].run_id, "receipt names consumed sequence+run_id");
  ok(rs[0].sequence === 1, "receipt carries per-unit sequence");
  d = s.task("down");
  ok(d.watermarks["root-a"] === 1 && d.blocked.length === 2, "watermark advanced, blocked again awaiting fresh");
  s.cli("tick"); await sleep(400);
  ok(s.countFile("down.txt") === 1, "no re-fire without new settlement");
}

// 4. failure: block default, stale labeled, skip consumes (criterion 4)
{
  const s = scenario();
  s.unit("fails", { command: ["bash", "-c", "echo '{\"summary\":\"nope\"}'; exit 3"] });
  s.unit("blocker", { command: marker(s.root, "blocker.txt"), depends_on: ["fails"] });
  s.unit("staler", { command: marker(s.root, "staler.txt", "echo stale=$TASK_STALE >> " + join(s.root, "stale-env.txt") + ";"),
    depends_on: [{ unit: "fails", on_upstream_failure: "stale" }] });
  s.unit("skipper", { command: marker(s.root, "skipper.txt"),
    depends_on: [{ unit: "fails", on_upstream_failure: "skip" }] });
  s.cli("run", "fails");
  s.cli("tick");
  await s.waitReceipts("staler", 1, "resolved");
  await sleep(400);
  ok(s.countFile("blocker.txt") === 0, "failure default: downstream blocked, no fire");
  ok(/upstream rejected/.test(s.task("blocker").blocked[0]?.reason || ""), "blocked reason names upstream rejection");
  ok(s.countFile("staler.txt") === 1, "stale edge fires on rejection");
  ok(readFileSync(join(s.root, "stale-env.txt"), "utf8").includes("stale=1"), "stale env TASK_STALE=1");
  ok(s.receipts("staler")[0].stale === true, "stale receipt labeled");
  ok(s.countFile("skipper.txt") === 0, "skip edge does not fire");
  const sk = s.task("skipper");
  ok(sk.watermarks["fails"] === 1 && sk.skipped?.length === 1, "skip consumed sequence, visible in status");
  s.cli("tick"); await sleep(400);
  ok(s.countFile("staler.txt") === 1, "stale fires once per rejection, not per tick");
}

// 5. freshness: watermark double-settle one run subsumed visible;
// per-settlement two runs in order (criterion 5)
{
  const s = scenario();
  s.unit("src", { command: echoJson({ summary: "src" }) });
  s.unit("wm", { command: marker(s.root, "wm.txt"), depends_on: ["src"] });
  s.unit("ps", { command: marker(s.root, "ps.txt"), depends_on: [{ unit: "src", mode: "per-settlement" }] });
  s.cli("run", "src"); s.cli("run", "src");
  s.cli("tick");
  await s.waitReceipts("wm", 1, "resolved"); await s.waitReceipts("ps", 1, "resolved");
  await sleep(300);
  ok(s.countFile("wm.txt") === 1, "watermark: double settle, one run");
  const wmR = s.receipts("wm")[0];
  ok(wmR.consumed["src"].sequence === 2 && wmR.consumed["src"].subsumed_count === 1, "watermark consumed newest, subsumed visible");
  ok(s.receipts("ps")[0].consumed["src"].sequence === 1, "per-settlement first run consumes sequence 1");
  s.cli("tick");
  await s.waitReceipts("ps", 2, "resolved"); await sleep(300);
  ok(s.countFile("ps.txt") === 2 && s.receipts("ps")[1].consumed["src"].sequence === 2, "per-settlement second run consumes sequence 2");
  ok(s.countFile("wm.txt") === 1, "watermark does not re-fire");
}

// 6. missing/wrong-type required output does not settle resolved
{
  const s = scenario();
  s.unit("liar", { command: echoJson({ summary: "trust me" }),
    outputs: { "backup.manifest@1": { type: "string" } } });
  s.unit("wrongtype", { command: echoJson({ summary: "x", outputs: { "n@1": "not-a-number" } }),
    outputs: { "n@1": { type: "number" } } });
  s.unit("honest", { command: echoJson({ summary: "ok", outputs: { "backup.manifest@1": "m-123" }, detail: { free: "form" } }),
    outputs: { "backup.manifest@1": { type: "string" }, "opt@1": { type: "string", optional: true } } });
  let r = JSON.parse(s.cli("run", "liar").stdout);
  ok(r.status === "rejected" && r.summary.includes("missing required output backup.manifest@1"), "missing required output rejected, capability named");
  r = JSON.parse(s.cli("run", "wrongtype").stdout);
  ok(r.status === "rejected" && r.summary.includes("wrong type"), "wrong-type output rejected");
  r = JSON.parse(s.cli("run", "honest").stdout);
  ok(r.status === "resolved" && r.outputs["backup.manifest@1"] === "m-123" && r.detail.free === "form", "outputs keyed by capability, detail free-form");
}

// 7. retry: declared transient retries, undeclared does not,
// permanent does not burn declared transient retry
{
  const s = scenario();
  const flaky = (file) => ["bash", "-c",
    `n=$(cat ${join(s.root, file)} 2>/dev/null || echo 0); n=$((n+1)); echo $n > ${join(s.root, file)}; ` +
    `if [ $n -lt 2 ]; then echo '{"summary":"tempfail"}'; exit 75; fi; echo '{"summary":"recovered"}'`];
  s.unit("flaky", { command: flaky("flaky.count"), retry: { attempts: 2, backoff_secs: 0, on: ["transient"] } });
  s.unit("flaky-noretry", { command: flaky("nr.count") });
  s.unit("perm", { command: ["bash", "-c", "echo '{\"summary\":\"bad\"}'; exit 3"],
    retry: { attempts: 2, backoff_secs: 0, on: ["transient"] } });
  let r = JSON.parse(s.cli("run", "flaky").stdout);
  ok(r.status === "rejected" && r.failure_class === "transient" && r.retry_scheduled?.attempt === 1, "transient failure schedules declared retry");
  ok(s.task("flaky").retry.attempts_used === 1, "retry attempts counted in status");
  s.cli("tick");
  const rs = await s.waitReceipts("flaky", 2);
  ok(rs[1].status === "resolved" && rs[1].retry_attempt === 1, "tick re-fires retry after backoff, resolves");
  r = JSON.parse(s.cli("run", "flaky-noretry").stdout);
  ok(r.status === "rejected" && !r.retry_scheduled, "no declaration, no retry scheduled");
  s.cli("tick"); await sleep(500);
  ok(s.receipts("flaky-noretry").length === 1, "undeclared unit not re-fired by tick");
  r = JSON.parse(s.cli("run", "perm").stdout);
  ok(r.failure_class === "permanent" && !r.retry_scheduled, "permanent failure does not burn transient retry");
}

// 8. downstream clock: schedule ignored by default, floor declared
{
  const s = scenario();
  s.unit("src2", { command: echoJson({ summary: "s" }) });
  s.unit("clocked", { command: marker(s.root, "clocked.txt"), depends_on: ["src2"],
    schedule: { kind: "interval", every_secs: 3600 } });
  s.cli("tick"); await sleep(400);
  ok(s.countFile("clocked.txt") === 0, "schedule+depends_on default: clock does not fire without settlement");
  ok(s.task("clocked").schedule_ignored === true, "status notes schedule ignored");
  s.cli("run", "src2"); s.cli("tick");
  await s.waitReceipts("clocked", 1, "resolved");
  ok(s.countFile("clocked.txt") === 1, "settlement fires despite schedule present");
}

console.log(`${pass}/${pass + fail} pass`); process.exit(fail ? 1 : 0);
