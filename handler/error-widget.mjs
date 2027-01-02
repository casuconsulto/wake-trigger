// alert deliveries negotiate with the component registry
// central service over http (oz 2027-01-01 20:29 cst) and let
// it handle negotiation/rendering/actions; this lane builds
// nothing itself and imports no registry code.
// structured expand fields (oz 2027-01-02): receipt/alert payload
// facts pass through to the component so the expand renders
// timing/steps/divergences/snapshot/receipt/threshold/output
// sections above the frozen verbatim, never verbatim-only.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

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

const serviceBase = () => process.env.CASU_COMPONENTS_BASE ||
  "https://api.casuconsulto.click/casu";
const serviceToken = () => {
  if (process.env.CASU_COMPONENTS_TOKEN)
    return process.env.CASU_COMPONENTS_TOKEN;
  try {
    return fs.readFileSync(path.join(os.homedir(),
      ".config/casu/CASU_COMPONENTS_TOKEN"), "utf8").trim();
  } catch { return null; }
};

/** render via registry service. service-down fallback is
 * labeled ({widget:null, serviceError}) — widget-only-when-
 * sends (oz 2027-01-02): caller sends widget only on success,
 * never a text duplicate of a failed widget send. */
export async function alertWidget(facts, permissions = [],
  opts = {}) {
  const props = isReceipt(facts) ? factsFromReceipt(facts) : facts;
  const fetchFn = opts.fetch || fetch;
  const token = opts.token ?? serviceToken();
  const base = opts.base || serviceBase();
  const fallback = `${props.what} streak ${props.streak ?? "?"}`;
  if (!token) return { widget: null, textFloor: null, fallback,
    serviceError: "component service token unconfigured " +
      "(CASU_COMPONENTS_TOKEN env or ~/.config/casu file)" };
  try {
    const r = await fetchFn(`${base}/components/render`, {
      method: "POST",
      headers: { authorization: `Bearer ${token}`,
        "content-type": "application/json" },
      body: JSON.stringify({ component: "error-report", facts: props,
        surface: { capabilities: ["widget", "text"],
          prefer: "widget", permissions } }),
      signal: AbortSignal.timeout(opts.timeoutMs || 8000) });
    const d = await r.json().catch(() => null);
    if (!r.ok || !d?.ok) return { widget: null, textFloor: null,
      fallback, serviceError:
        `component service render ${r.status}: ${d?.error || "no body"}` };
    return { widget: { ...d.face, negotiation: d.negotiation,
        actions: d.actions, deniedActions: d.deniedActions },
      textFloor: d.text, fallback, serviceError: null };
  } catch (e) {
    return { widget: null, textFloor: null, fallback,
      serviceError: `component service unreachable: ${e.message}` };
  }
}
if (import.meta.main) {
  console.log(JSON.stringify(
    await alertWidget(JSON.parse(process.argv[2]))));
}
