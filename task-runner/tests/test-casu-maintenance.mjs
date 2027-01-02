import { delegateDetail, summarize } from "../casu-maintenance.mjs";
let pass = 0, fail = 0;
const ok = (c, n) => c ? pass++ : (fail++, console.log("FAIL", n));

// hard failures lead the summary even when info came first chronologically
const steps = { snapshot: { status: "info" }, "delegate-ec2": { status: "hard" },
  "publish-doctor": { status: "ok" } };
const s = summarize([
  { level: "info", step: "snapshot", msg: "snapshot diffed 90 file(s): a, b, c +87 more" },
  { level: "hard", step: "delegate-ec2", msg: "delegate-ec2 exit=1" },
  { level: "alert", step: "rag-index", msg: "rag stale" },
], steps);
ok(s.indexOf("hard failures") < s.indexOf("alerts:"), "hard before alert");
ok(s.indexOf("alerts:") < s.indexOf("info:"), "alert before info");
ok(s.includes("steps: snapshot=info delegate-ec2=hard publish-doctor=ok"),
  "per-step receipt in summary");

// info flood cannot push hard failure out of the summary
const flood = summarize([
  { level: "info", step: "snapshot", msg: "x".repeat(5000) },
  { level: "hard", step: "delegate-ec2", msg: "delegate-ec2 exit=1" },
], steps);
ok(flood.includes("delegate-ec2 exit=1") && flood.length < 1200,
  "info capped, hard survives");

// delegate empty errors labeled, hard flags named
const d = delegateDetail("ec2", { ok: false, refresh_error: "", fetch_error: "",
  flags: [
    { kind: "delegate-divergence-new", detail: "5 new divergence(s): ec2/infra/dir-missing" },
    { kind: "delegate-extra", detail: "26 running units (informational)" },
    { kind: "delegate-expected-inactive", detail: "4 expected-inactive (informational)" },
    { kind: "delegate-on-demand-resting", detail: "180 on-demand tenant(s) resting (informational)" },
  ] });
ok(d.includes("delegate-divergence-new: 5 new"), "hard flag named");
ok(!d.includes("delegate-extra"), "informational flags excluded");
ok(!d.includes("delegate-on-demand-resting"), "resting excluded, not divergence");
ok(d.includes("refresh/fetch errors: none reported"), "empty errors labeled");
ok(!/refresh_error=($|\s)/.test(d), "no bare empty error field");

const unexplained = delegateDetail("ec2", { ok: false, flags: [] });
ok(unexplained.includes("unexplained ok=false"), "unexplained labeled");

const real = delegateDetail("cloudzy", { ok: false, fetch_error: "timeout", flags: [] });
ok(real.includes("fetch_error=timeout"), "real error shown");

console.log(`${pass} pass, ${fail} fail`);
process.exit(fail ? 1 : 0);
