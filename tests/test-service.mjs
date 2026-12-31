#!/usr/bin/env bun
// tests for the bidipoqo api service (service/app.mjs, bun port of
// app.py). run: bun tests/test-service.mjs
// drives handleRequest with real Request objects; state in a temp
// dir via BIDIPOQO_DATA_DIR. mirrors tests/test-service.py cases.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ROOT = path.dirname(path.dirname(new URL(import.meta.url).pathname));
const MACHINE_TOKEN = "test-machine-token";
const BRIDGE_TOKEN = "test-bridge-token";
const JOB_ID = "bp-20261212-011511-dac5e4";

let PASS = 0, FAIL = 0;
function check(name, cond, detail = "") {
  if (cond) { PASS++; console.log(`PASS: ${name}`); }
  else { FAIL++; console.log(`FAIL: ${name} ${detail}`); }
}

const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "bidipoqo-test-"));
process.env.BIDIPOQO_DATA_DIR = dataDir;
process.env.BIDIPOQO_SUBMIT_TOKEN = MACHINE_TOKEN;
process.env.BIDIPOQO_BRIDGE_TOKEN = BRIDGE_TOKEN;
process.env.BIDIPOQO_UI_SECRET = "test-ui-secret";

const app = await import(path.join(ROOT, "service", "app.mjs"));

async function call(method, p, { headers = {}, body } = {}) {
  const req = new Request(`http://127.0.0.1:8004${p}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const resp = await app.handleRequest(req);
  const text = await resp.text();
  let content = null;
  try { content = JSON.parse(text); } catch {}
  return { status: resp.status, content, headers: resp.headers, text };
}
const machine = { authorization: `Bearer ${MACHINE_TOKEN}` };
const bridge = { authorization: `Bearer ${BRIDGE_TOKEN}` };
const status = (headers, jobId = JOB_ID) =>
  call("GET", `/api/bidipoqo/status?id=${jobId}`, { headers });

// handler routing
check("handler: pair-terminal routes to pair dir",
  app.handlerForOrigin("pair-terminal") === "pair-terminal");
check("handler: bownser-mention routes to its dir",
  app.handlerForOrigin("bownser-mention") === "bownser-mention");
check("handler: unknown origin defaults", app.handlerForOrigin("hardchats") === "bidipoqo");
check("handler: absent origin defaults", app.handlerForOrigin(null) === "bidipoqo");
process.env.BIDIPOQO_HANDLER_ORIGINS = JSON.stringify({ hardchats: "hardchats", bad: "../escape" });
check("handler: env table merges over defaults",
  app.handlerForOrigin("hardchats") === "hardchats"
  && app.handlerForOrigin("pair-terminal") === "pair-terminal");
check("handler: malformed env handler refused", app.handlerForOrigin("bad") === "bidipoqo");
delete process.env.BIDIPOQO_HANDLER_ORIGINS;

let resp = await status(machine);
check("machine bearer: status pending",
  resp.status === 200 && resp.content.status === "pending"
  && resp.content.result === null && resp.content.chain_state === "working",
  JSON.stringify(resp.content));
resp = await status({ authorization: "Bearer wrong-token" });
check("wrong bearer: 401", resp.status === 401);
resp = await status({});
check("no auth: 401", resp.status === 401);
resp = await status({ cookie: "bidipoqo_session=not-a-session" });
check("bogus session cookie: 401", resp.status === 401);

const session = app.signSession(Date.now() + 60_000);
resp = await status({ cookie: `bidipoqo_session=${session}` });
check("ui session cookie: status pending", resp.status === 200 && resp.content.status === "pending");
resp = await status({ authorization: `Bearer ${session}` });
check("ui session bearer: status pending", resp.status === 200 && resp.content.status === "pending");
resp = await status(machine, "not-an-id");
check("machine bearer + bad id: 400", resp.status === 400);

const errResult = { status: "error", summary: "safety check refused", details: {} };
app.kvSet(app.db(), "results", JOB_ID, JSON.stringify(errResult));
resp = await status(machine);
check("machine bearer: error result returned",
  resp.status === 200 && resp.content.status === "error"
  && JSON.stringify(resp.content.result) === JSON.stringify(errResult));

const okId = "bp-20261212-020000-abc123";
app.kvSet(app.db(), "results", okId, JSON.stringify({
  status: "ok", summary: "the answer", details: { answer: "the answer", done: true },
}));
resp = await status(machine, okId);
check("machine bearer: ok result with details.answer",
  resp.status === 200 && resp.content.status === "ok"
  && resp.content.result.details.answer === "the answer");

check("clean_origin absent/null is null", app.cleanOrigin(null) === null);
check("clean_origin well-formed passes",
  app.cleanOrigin("hardchats") === "hardchats"
  && app.cleanOrigin("bidipoqo-page") === "bidipoqo-page");
check("clean_origin malformed is false",
  app.cleanOrigin("") === false && app.cleanOrigin("has space") === false
  && app.cleanOrigin("x".repeat(65)) === false && app.cleanOrigin(42) === false);

const keyPath = path.join(ROOT, "keys", "publisher-private.pem");
const haveKey = fs.existsSync(keyPath);
if (haveKey) {
  process.env.BIDIPOQO_PUBLISHER_PRIVATE_KEY = keyPath;
  const machineSubmit = (body) =>
    call("POST", "/api/bidipoqo/submit-machine", { headers: machine, body });
  const storedManifest = (eventId) =>
    JSON.parse(app.kvGet(app.db(), "events", eventId)).manifest;

  resp = await machineSubmit({ text: "hello", origin: "hardchats" });
  check("submit-machine with origin: ok, manifest carries it",
    resp.status === 200 && storedManifest(resp.content.id).origin === "hardchats",
    JSON.stringify(resp.content));
  check("manifest outputs handler dir",
    storedManifest(resp.content.id).outputs[0]
      === `~/hooks/spool/bidipoqo/out/${resp.content.id}.json`);
  resp = await machineSubmit({ text: "hello again" });
  check("submit-machine without origin: ok, no origin field",
    resp.status === 200 && !("origin" in storedManifest(resp.content.id)));
  resp = await machineSubmit({ text: "hello", origin: "bad origin!" });
  check("submit-machine malformed origin: 400, nothing queued", resp.status === 400);

  // chaining
  resp = await machineSubmit({ text: "chain me", origin: "hardchats" });
  const chainId = resp.content.id;
  const manifest = storedManifest(chainId);
  check("submit stamps manifest.chain turn 1, cap 10",
    manifest.chain.id === chainId && manifest.chain.turn === 1
    && manifest.chain.parent_id === null && manifest.chain.turn_cap === 10
    && manifest.chain.deadline_at > manifest.chain.started_at,
    JSON.stringify(manifest));
  resp = await status(machine, chainId);
  check("status on original id: working, chain labeled by origin",
    resp.content.chain_state === "working" && resp.content.status === "pending"
    && resp.content.chain.origin === "hardchats" && resp.content.chain.turn === 1,
    JSON.stringify(resp.content));
  const chain1 = manifest.chain;
  const needsResult = {
    id: chainId, status: "ok", summary: "needs delivery",
    details: { origin: "hardchats", chain: chain1, done: false,
               needs: { deliver: { chat: "bidipoqo", message: "hi" } },
               proof: "message appears in chat" },
  };
  resp = await call("POST", "/api/bidipoqo/result",
    { headers: bridge, body: { id: chainId, result: needsResult, chain: chain1, origin: "hardchats" } });
  check("bridge result post with chain: ok", resp.status === 200);
  resp = await status(machine, chainId);
  check("needs turn: waiting-on-needs, legacy needs, needs+proof surfaced",
    resp.content.chain_state === "waiting-on-needs" && resp.content.status === "needs"
    && resp.content.needs.deliver.message === "hi"
    && resp.content.proof === "message appears in chat" && resp.content.answer === null,
    JSON.stringify(resp.content));
  const contId = "bp-20261212-030000-def456";
  const chain2 = { ...chain1, turn: 2, parent_id: chainId };
  resp = await call("POST", "/api/bidipoqo/chain-turn",
    { headers: bridge, body: { id: contId, chain: chain2, origin: "hardchats" } });
  check("bridge chain-turn report: ok", resp.status === 200);
  resp = await status(machine, chainId);
  check("continuation working: chain_state working, legacy needs",
    resp.content.chain_state === "working" && resp.content.status === "needs"
    && resp.content.chain.turn === 2, JSON.stringify(resp.content));
  const doneResult = {
    id: contId, status: "ok", summary: "done",
    details: { origin: "hardchats", chain: chain2, done: true, answer: "final answer" },
  };
  await call("POST", "/api/bidipoqo/result",
    { headers: bridge, body: { id: contId, result: doneResult, chain: chain2, origin: "hardchats" } });
  resp = await status(machine, chainId);
  check("continuation done: done + final answer on original id",
    resp.content.chain_state === "done" && resp.content.status === "ok"
    && resp.content.answer === "final answer" && resp.content.result.id === contId,
    JSON.stringify(resp.content));
  resp = await status(machine, contId);
  check("status by turn id resolves to the chain",
    resp.content.chain_state === "done" && resp.content.chain.id === chainId);
  const lateId = "bp-20261212-030100-aaa111";
  const chain3 = { ...chain1, turn: 3, parent_id: contId };
  await call("POST", "/api/bidipoqo/result", { headers: bridge, body: {
    id: lateId, chain: chain3, origin: "hardchats",
    result: { id: lateId, status: "ok", summary: "late", details: { done: true, answer: "wrong" } },
  } });
  resp = await status(machine, chainId);
  check("earliest done wins over later done turn", resp.content.answer === "final answer");

  resp = await machineSubmit({ text: "repost me", origin: "hardchats",
                               chain: { turn_cap: 3, deadline_seconds: 600 } });
  const repostId = resp.content.id;
  const rmanifest = storedManifest(repostId);
  check("requested tighter chain policy honored", rmanifest.chain.turn_cap === 3);
  const rchain = rmanifest.chain;
  await call("POST", "/api/bidipoqo/result", { headers: bridge, body: {
    id: repostId, chain: rchain, origin: "hardchats",
    result: { id: repostId, status: "ok", summary: "v1", details: { done: false, needs: { x: 1 } } },
  } });
  await call("POST", "/api/bidipoqo/result", { headers: bridge, body: {
    id: repostId, chain: rchain, origin: "hardchats",
    result: { id: repostId, status: "ok", summary: "v2", details: { done: true, answer: "v2 answer" } },
  } });
  resp = await status(machine, repostId);
  check("re-posted result replaces turn (bridge hash re-post)",
    resp.content.chain_state === "done" && resp.content.answer === "v2 answer");
  resp = await machineSubmit({ text: "too loose", chain: { turn_cap: 999 } });
  check("looser chain policy request: 400", resp.status === 400);
  process.env.BIDIPOQO_CHAIN_ORIGIN_POLICY =
    JSON.stringify({ hardchats: { turn_cap: 3, deadline_seconds: 900 } });
  resp = await machineSubmit({ text: "policy", origin: "hardchats" });
  check("per-origin policy: hardchats cap 3 from service config",
    storedManifest(resp.content.id).chain.turn_cap === 3);
  resp = await machineSubmit({ text: "policy", origin: "hardchats", chain: { turn_cap: 5 } });
  check("request above per-origin ceiling: 400", resp.status === 400);
  delete process.env.BIDIPOQO_CHAIN_ORIGIN_POLICY;
} else {
  console.log("SKIP: submit-machine origin signing (no publisher key)");
}

async function bridgeResult(id, chain, result) {
  return call("POST", "/api/bidipoqo/result",
    { headers: bridge, body: { id, chain, origin: "hardchats", result } });
}
const capId = "bp-20261212-040000-ca9001";
await bridgeResult(capId,
  { id: capId, turn: 1, parent_id: null, turn_cap: 1,
    started_at: "2026-12-12T04:00:00Z", deadline_at: "2999-01-01T00:00:00Z" },
  { id: capId, status: "ok", summary: "needs", details: { done: false, needs: { x: 1 } } });
resp = await status(machine, capId);
check("cap expiry: failed naming turn cap stall, legacy error",
  resp.content.chain_state === "failed" && resp.content.status === "error"
  && resp.content.error.includes("turn cap 1"), JSON.stringify(resp.content));

const dlId = "bp-20261212-040100-d10001";
await bridgeResult(dlId,
  { id: dlId, turn: 1, parent_id: null, turn_cap: 10,
    started_at: "2020-01-01T00:00:00Z", deadline_at: "2020-01-01T01:00:00Z" },
  { id: dlId, status: "ok", summary: "needs", details: { done: false, needs: { x: 1 } } });
resp = await status(machine, dlId);
check("deadline expiry: failed naming deadline stall",
  resp.content.chain_state === "failed" && resp.content.error.includes("deadline"));

const errId = "bp-20261212-040200-e44001";
await bridgeResult(errId,
  { id: errId, turn: 1, parent_id: null, turn_cap: 10,
    started_at: "2026-12-12T04:02:00Z", deadline_at: "2999-01-01T00:00:00Z" },
  { id: errId, status: "error", summary: "worker refused", details: {} });
resp = await status(machine, errId);
check("error turn: failed with summary",
  resp.content.chain_state === "failed" && resp.content.error === "worker refused");

resp = await call("POST", "/api/bidipoqo/result", { headers: bridge, body: {
  id: "bp-20261212-040300-bad001", chain: { id: "bad id!", turn: 1 },
  result: { status: "ok", details: { done: true } },
} });
check("invalid chain on result post: 400", resp.status === 400);

const agg = app.aggregateChain(
  { chain_id: "bp-x", origin: "hardchats", turn_cap: 10, started_at: 1000, deadline_at: 2000 },
  [{ job_id: "bp-x", turn: 1, result: { status: "ok", details: { done: false, needs: {} } }, updated_at: 1500 },
   { job_id: "bp-y", turn: 2, result: null, updated_at: 1600 }],
  3000);
check("aggregate: working turn past deadline failed naming turn",
  agg.state === "failed" && agg.error.includes("turn 2"), JSON.stringify(agg));

// bridge sse
resp = await call("GET", "/api/bidipoqo/bridge/events");
check("bridge events no auth: 401", resp.status === 401);
resp = await call("GET", "/api/bidipoqo/bridge/events",
  { headers: { authorization: "Bearer wrong-token" } });
check("bridge events wrong token: 401", resp.status === 401);

{
  process.env.BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS = "0.05";
  const req = new Request("http://127.0.0.1:8004/api/bidipoqo/bridge/events", { headers: bridge });
  const sseResp = await app.handleRequest(req);
  check("bridge events: 200 text/event-stream",
    sseResp.status === 200
    && (sseResp.headers.get("content-type") || "").includes("text/event-stream"));
  const reader = sseResp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  const readUntil = async (needle, timeoutMs = 3000) => {
    const deadline = Date.now() + timeoutMs;
    while (!buf.includes(needle) && Date.now() < deadline) {
      const { value, done } = await Promise.race([
        reader.read(),
        new Promise((r) => setTimeout(() => r({ done: true }), deadline - Date.now())),
      ]);
      if (done) break;
      buf += dec.decode(value);
    }
    return buf.includes(needle);
  };
  check("sse connected frame", await readUntil(": connected"));
  check("sse heartbeat frame", await readUntil(": heartbeat"));
  app.notifyPending("bp-20261212-050000-live01");
  check("sse live pending frame", await readUntil("bp-20261212-050000-live01"));
  await reader.cancel();
  await new Promise((r) => setTimeout(r, 50));
  check("sse disconnect unregisters", app._bridgeSubscribers.size === 0);
  delete process.env.BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS;
}

// health / cors / no-store / 404 shape
resp = await call("GET", "/health");
check("health ok + no-store",
  resp.status === 200 && resp.content.ok === true
  && resp.headers.get("cache-control") === "no-store");
resp = await call("GET", "/health", { headers: { origin: "https://casuconsulto.click" } });
check("cors allowlisted origin echoed with credentials",
  resp.headers.get("access-control-allow-origin") === "https://casuconsulto.click"
  && resp.headers.get("access-control-allow-credentials") === "true");
resp = await call("GET", "/health", { headers: { origin: "https://evil.example" } });
check("cors non-allowlisted origin not echoed",
  resp.headers.get("access-control-allow-origin") === null);
resp = await call("OPTIONS", "/api/bidipoqo/submit", { headers: {
  origin: "https://bidipoqo.casuconsulto.click",
  "access-control-request-method": "POST",
  "access-control-request-headers": "content-type",
} });
check("cors preflight ok", resp.status === 200
  && resp.headers.get("access-control-allow-origin") === "https://bidipoqo.casuconsulto.click");
resp = await call("GET", "/nope");
check("unknown route 404 detail shape", resp.status === 404 && resp.content.detail === "Not Found");

// machine token unset fails closed, ui unaffected
delete process.env.BIDIPOQO_SUBMIT_TOKEN;
resp = await status(machine);
check("machine token unset: 401", resp.status === 401);
resp = await status({ cookie: `bidipoqo_session=${session}` });
check("machine token unset: ui still works", resp.status === 200);

console.log(`${PASS} passed, ${FAIL} failed`);
process.exit(FAIL ? 1 : 0);
