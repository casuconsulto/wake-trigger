// alert deliveries call the component registry and let it handle
// negotiation/rendering/actions; this lane builds nothing itself.
// structured expand fields (oz 2027-01-02): receipt/alert payload
// facts pass through to the component so the expand renders
// timing/steps/divergences/snapshot/receipt/threshold/output
// sections above the frozen verbatim, never verbatim-only.
import { renderComponentAs } from "../../casu/src/components.js";

/** parse the structured pieces a task-runner summary already
 * carries: "steps: a=ok b=hard", "N new divergence(s): x, y",
 * "snapshot diffed N file(s): a, b +1 more". */
export function parseSummary(summary = "") {
  const out = { steps: [], divergences: [], snapshotDiffs: [] };
  const steps = summary.match(/steps:\s*([^|]+)/);
  if (steps) out.steps = steps[1].trim().split(/\s+/).filter(Boolean);
  const div = summary.match(/divergence\(s\):\s*([^|]+)/);
  if (div) out.divergences = div[1].split(",").map((s) => s.trim())
    .filter(Boolean).map((id) => {
      const [host, ...rest] = id.split("/");
      return rest.length > 1
        ? { host, id: rest.slice(0, -1).join("/"), kind: rest.at(-1) }
        : { id };
    });
  const snap = summary.match(/snapshot diffed \d+ file\(s\):\s*([^|]+)/);
  if (snap) out.snapshotDiffs = snap[1].split(",").map((s) => s.trim())
    .filter(Boolean);
  return out;
}

/** task-runner receipt -> error-report facts. verbatim stays the
 * frozen summary; structured fields ride alongside it. */
export function factsFromReceipt(receipt, overrides = {}) {
  const parsed = parseSummary(receipt.summary || "");
  return {
    kind: "task-failure",
    what: `${receipt.task} ${receipt.status || "failed"}`,
    surface: "task-runner",
    streak: Number.isFinite(receipt.failure_streak)
      ? receipt.failure_streak : null,
    owner: "tacitus", needsOz: false,
    verbatim: receipt.summary || "",
    timing: { startedAt: receipt.started_at || null,
      finishedAt: receipt.finished_at || null,
      durationSecs: Number.isFinite(receipt.duration_secs)
        ? receipt.duration_secs : null },
    steps: parsed.steps,
    divergences: parsed.divergences,
    snapshotDiffs: parsed.snapshotDiffs,
    receiptPath: receipt.receipt_path || receipt.receiptPath || null,
    outputTail: receipt.output_tail || "",
    threshold: receipt.report_when_tripped || null,
    facts: { task: receipt.task, run_id: receipt.run_id,
      status: receipt.status, exit_code: receipt.exit_code,
      failure_class: receipt.failure_class },
    ...overrides,
  };
}

const isReceipt = (f) => !!(f && f.task && f.run_id && f.summary);

export function alertWidget(facts, permissions = []) {
  const props = isReceipt(facts) ? factsFromReceipt(facts) : facts;
  const widget = renderComponentAs("error-report", props,
    { capabilities: ["widget", "text"], prefer: "widget", permissions });
  const floor = renderComponentAs("error-report", props,
    { capabilities: ["text"] });
  return { widget, textFloor: floor.body,
    fallback: `${props.what} streak ${props.streak ?? "?"}` };
}
if (import.meta.main) {
  console.log(JSON.stringify(alertWidget(JSON.parse(process.argv[2]))));
}
