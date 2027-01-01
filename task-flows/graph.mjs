// task flows graph semantics — shared by vm task-runner (slice 1)
// and ec2 scheduler (slice 2). one semantics, two executors.
// pure: no fs, no clock reads except where passed in.
export function normalizeDep(d) {
  if (typeof d === "string") return { unit: d, requires: [], mode: "watermark", on_upstream_failure: "block" };
  return { unit: d.unit, requires: d.requires || [], mode: d.mode || "watermark",
    on_upstream_failure: d.on_upstream_failure || "block",
    ...(d.deadline_secs ? { deadline_secs: d.deadline_secs } : {}) };
}
export const depsOf = (t) => (t.depends_on || []).map(normalizeDep);
export const CAP_RE = /^[^@\s]+@\d+$/;
export const OUT_TYPES = ["string", "number", "boolean", "object", "array"];
export function typeOk(v, type) {
  if (type === "array") return Array.isArray(v);
  if (type === "object") return v !== null && typeof v === "object" && !Array.isArray(v);
  if (type === "number") return typeof v === "number" && Number.isFinite(v);
  return typeof v === type;
}

// validate flow declarations on a unit; returns error string or null.
// command/run shape is executor-specific and validated by executors.
export function validateFlowDecl(t) {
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
  if (t.kind !== undefined && !["script", "agent"].includes(t.kind)) return "kind must be script|agent";
  if (t.kind === "agent") {
    if (!t.agent || typeof t.agent.instructions !== "string" || !t.agent.instructions.trim())
      return "agent unit needs agent.instructions (registered definition, not wire payload)";
    if (!(t.expected_duration_secs > 0)) return "agent unit needs expected_duration_secs (lease)";
  }
  if (t.agent !== undefined && t.kind !== "agent") return "agent block only on kind:agent units";
  if (t.clock !== undefined && !["floor", "removed"].includes(t.clock)) return "clock must be floor|removed";
  if (t.needs !== undefined && (!Array.isArray(t.needs) || t.needs.some(c => typeof c !== "string" || !c))) return "needs must be capability list";
  if (t.expected_duration_secs !== undefined && !(t.expected_duration_secs > 0)) return "expected_duration_secs > 0";
  if (t.offset_secs !== undefined && !(Number.isFinite(t.offset_secs) && t.offset_secs >= 0)) return "offset_secs >= 0";
  if (t.args !== undefined) {
    if (!t.args || typeof t.args !== "object" || Array.isArray(t.args)) return "args must be an object";
    for (const [name, decl] of Object.entries(t.args))
      if (!decl || !OUT_TYPES.includes(decl.type)) return `arg ${name} needs type ${OUT_TYPES.join("|")}`;
  }
  return null;
}

// graph validation over a Map of units: unknown/self/cycle/capability.
// returns Map name -> [errors]; invalid units excluded by caller.
export function graphErrors(tasks) {
  const bad = new Map();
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
  return bad;
}

export function deadlineSecs(edge, up) {
  if (edge.deadline_secs) return edge.deadline_secs;
  const sch = up?.schedule;
  if (!sch || sch.kind === "daily") return 86400;
  if (sch.kind === "interval") return 2 * sch.every_secs;
  if (sch.kind === "weekly") return 2 * 7 * 86400;
  return 86400;
}

// assess downstream readiness; pure read.
// receiptsOf(unitName) -> receipts sorted by sequence.
// state: {consumed:{unit:{sequence,...}}}
export function assess(t, tasks, invalid, state, receiptsOf) {
  const consumedState = state.consumed || {};
  const out = { ready: true, stale: false, consumed: {}, blocked: [], skips: [] };
  for (const edge of depsOf(t)) {
    const upName = edge.unit, up = tasks.get(upName);
    const block = (reason) => { out.ready = false; out.blocked.push({ unit: upName, reason, deadline_secs: deadlineSecs(edge, up) }); };
    if (!up) { block(invalid?.has(upName) ? `dependency invalid: ${upName}` : `dependency missing: ${upName}`); continue; }
    if (!up.enabled) { block(`dependency disabled: ${upName}`); continue; }
    const wm = consumedState[upName]?.sequence || 0;
    const rs = receiptsOf(upName);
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
      const next = settled[0];
      if (next.status === "resolved") plan(next, false); else onFailure(next);
    } else {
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

export function applyConsumed(state, consumed) {
  state.consumed = { ...(state.consumed || {}), ...consumed };
  state.watermarks = Object.fromEntries(Object.entries(state.consumed).map(([k, v]) => [k, v.sequence]));
}

export function outputProblems(t, outputs) {
  const problems = [];
  for (const [cap, decl] of Object.entries(t.outputs || {})) {
    const v = outputs?.[cap];
    if (v === undefined) { if (!decl.optional) problems.push(`missing required output ${cap}`); }
    else if (!typeOk(v, decl.type)) problems.push(`output ${cap} wrong type: expected ${decl.type}`);
  }
  return problems;
}

// deterministic name-derived offset: fnv1a hash mod window.
export function nameOffsetSecs(name, windowSecs) {
  if (!(windowSecs > 0)) return 0;
  let h = 0x811c9dc5;
  for (const ch of String(name)) { h ^= ch.codePointAt(0); h = Math.imul(h, 0x01000193) >>> 0; }
  return h % Math.floor(windowSecs);
}
export function offsetSecs(t) {
  if (t.offset_secs !== undefined) return t.offset_secs;
  const sch = t.schedule;
  if (!sch) return 0;
  if (sch.kind === "interval") return nameOffsetSecs(t.name, Math.min(sch.every_secs, 3600));
  if (sch.kind === "daily" || sch.kind === "weekly") return nameOffsetSecs(t.name, 1800);
  return 0;
}
