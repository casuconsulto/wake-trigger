#!/usr/bin/env bun
// task flows scheduler service (ec2). resident: blocks to earliest
// deadline via monotonic timer, watchdog poll recomputes from
// persisted store. transport: long-poll claim (outbound from
// subscriber; survives proxies that buffer SSE, reconnect replays
// unacked from durable queue). auth: bearer TASK_FLOWS_TOKEN,
// fails closed when unset.
import { Scheduler } from "./scheduler.mjs";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { homedir } from "node:os";

export function createHandler(sched, token) {
  const json = (obj, status = 200) => new Response(JSON.stringify(obj),
    { status, headers: { "content-type": "application/json" } });
  return async (req) => {
    const url = new URL(req.url);
    const path = url.pathname.replace(/^\/task-flows/, "") || "/";
    if (path === "/health") return json({ ok: true, service: "task-flows-scheduler",
      counts: sched.status().counts });
    if (path === "/.deploy-token") {
      // driver proof-of-deploy nonce, public by design (not a secret)
      try {
        const f = process.env.TASK_FLOWS_DEPLOY_TOKEN_FILE ||
          join(import.meta.dir, ".deploy-token");
        return new Response(readFileSync(f, "utf8"),
          { headers: { "content-type": "text/plain" } });
      } catch { return json({ ok: false, error: "no deploy token" }, 404); }
    }
    if (!token) return json({ ok: false, error: "TASK_FLOWS_TOKEN unset: failing closed" }, 503);
    if (req.headers.get("authorization") !== `Bearer ${token}`)
      return json({ ok: false, error: "unauthorized" }, 401);
    const body = req.method === "POST" ? await req.json().catch(() => null) : null;
    if (req.method === "POST" && body === null) return json({ ok: false, error: "json body required" }, 400);

    if (path === "/status" && req.method === "GET") { sched.tick(); return json(sched.status()); }
    if (path === "/units" && req.method === "POST") {
      const r = sched.registerUnit(body.unit || body);
      return json(r, r.ok ? 200 : 400);
    }
    if (path === "/enqueue" && req.method === "POST") {
      // payload trust enforced in core: registered unit + validated
      // args; command/shell fields refused there, not just here.
      const r = sched.enqueue(body.unit, { args: body.args || {}, reason: "manual" });
      return json(r, r.ok ? 200 : 400);
    }
    if (path === "/claim" && req.method === "GET") {
      const sub = url.searchParams.get("subscriber");
      const caps = (url.searchParams.get("caps") || "").split(",").filter(Boolean);
      const waitMs = Math.min(Number(url.searchParams.get("wait_ms") || 0), 55000);
      if (!sub) return json({ ok: false, error: "subscriber required" }, 400);
      let r = sched.claim(sub, caps);
      if (!r.event && waitMs > 0) {
        await new Promise((resolve) => {
          const t = setTimeout(resolve, waitMs);
          sched.waiters.add(() => { clearTimeout(t); resolve(); });
        });
        r = sched.claim(sub, caps);
      }
      return json(r);
    }
    const m = path.match(/^\/events\/([^/]+)\/(heartbeat|ack)$/);
    if (m && req.method === "POST") {
      const r = m[2] === "heartbeat"
        ? sched.heartbeat(m[1], body.subscriber)
        : sched.ack(m[1], body.subscriber, body.receipt);
      return json(r, r.ok ? 200 : 400);
    }
    if (path === "/tick" && req.method === "POST") return json(sched.tick());
    return json({ ok: false, error: "unknown route" }, 404);
  };
}

// block-to-deadline loop: sleep until earliest deadline (monotonic
// performance clock), watchdog cap inside nextDeadlineMs recomputes
// from persisted state each wake — wedges/clock jumps self-heal.
export function startSchedulerLoop(sched, { onTick = null } = {}) {
  let stopped = false, timer = null;
  const arm = () => {
    if (stopped) return;
    const nowMs = Date.now();
    const deadline = sched.nextDeadlineMs(nowMs);
    const delay = Math.max(0, Math.min(deadline - nowMs, 2147483647));
    const started = performance.now();
    timer = setTimeout(() => {
      const elapsed = performance.now() - started;
      const result = sched.tick();
      if (onTick) onTick({ ...result, slept_ms: Math.round(elapsed), delay_ms: delay });
      arm();
    }, delay);
    if (timer.unref) timer.unref();
  };
  sched.tick(); arm();
  return { stop() { stopped = true; if (timer) clearTimeout(timer); } };
}

if (import.meta.main) {
  const storePath = process.env.TASK_FLOWS_STORE ||
    join(homedir(), "task-flows", "store.json");
  const sched = new Scheduler({ storePath });
  const token = process.env.TASK_FLOWS_TOKEN || "";
  const port = Number(process.env.TASK_FLOWS_PORT || 8477);
  const host = process.env.TASK_FLOWS_HOST || "127.0.0.1";
  startSchedulerLoop(sched);
  Bun.serve({ hostname: host, port, idleTimeout: 0, fetch: createHandler(sched, token) });
  console.log(`task-flows-scheduler ${host}:${port} store=${storePath} auth=${token ? "bearer" : "FAIL-CLOSED"}`);
}
