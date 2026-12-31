#!/usr/bin/env bun
// bidipoqo api — wake-trigger poc, ec2 home. javascript (bun) port
// 2026-12-31 of service/app.py (fastapi/uvicorn); routes, auth,
// status codes, env names, sqlite schema, and wire shapes unchanged.
// mounted under /bidipoqo on https://api.casuconsulto.click (caddy
// strips the prefix), so public urls are
// https://api.casuconsulto.click/bidipoqo/api/bidipoqo/* and
// .../bidipoqo/health. submission page on bidipoqo.casuconsulto.click
// + casuconsulto.click/bidipoqo/; only the api lives here.
//
//   POST /api/bidipoqo/auth — passcode -> session cookie; DELETE out
//   POST /api/bidipoqo/auth/passkey/login/options|finish — webauthn
//        assertion -> identical session cookie. per-host rp: hub
//        origin rp casuconsulto.click, subdomain origin rp
//        bidipoqo.casuconsulto.click; enroll per host used.
//   POST /api/bidipoqo/auth/passkey/register/options|finish —
//        enrollment, gated by active ui session at both steps.
//        verifier/registry in service/passkey.mjs; credentials in
//        the shared ec2 registry (PASSKEY_STATE), partitioned rp_id.
//   POST /api/bidipoqo/submit — ui-authed freeform, text max 2000
//   POST /api/bidipoqo/submit-machine — machine bearer
//        (BIDIPOQO_SUBMIT_TOKEN, no session), text cap 20000.
//        both accept optional origin label (1-64 [A-Za-z0-9._-],
//        signed as manifest.origin, self-reported, absent=unknown,
//        malformed=400) and optional tighter chain policy request
//        {"chain":{"turn_cap":N,"deadline_seconds":N}} (tighten only).
//   GET  /api/bidipoqo/payload?id=bp-... — public stored payload
//   GET  /api/bidipoqo/status?id=bp-... — ui session or machine
//        bearer. legacy pending|ok|needs|error + chain_state
//        working|waiting-on-needs|done|failed, answer/needs/proof/
//        error, chain aggregation on the original id.
//   GET  /api/bidipoqo/pending — bridge. unclaimed signed events
//   GET  /api/bidipoqo/bridge/events (+ alias /bridge/events) —
//        bridge sse: pending frame per store, backlog on connect,
//        heartbeat comment (BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS, 15).
//   POST /api/bidipoqo/claim — bridge claim
//   POST /api/bidipoqo/result — bridge result push (re-posts replace)
//   POST /api/bidipoqo/chain-turn — bridge continuation started
//   GET  /health, GET / — smoke / identity
//
// chaining: every job is turn 1 of a chain named by its id;
// manifest.chain {id,turn,parent_id,turn_cap,started_at,deadline_at}
// + manifest.origin signed in. manifest.outputs names the handler
// spool dir ~/hooks/spool/<handler>/out/<id>.json (origin->handler
// table, BIDIPOQO_HANDLER_ORIGINS merges over defaults,
// BIDIPOQO_DEFAULT_HANDLER renames default). signing ed25519 over
// canonical json (sorted keys, tight separators, ascii-escaped like
// python json.dumps) — byte-identical to what the harness verifies.
// job type hardcoded "freeform", never from the client.
//
// config env (systemd EnvironmentFile /home/ubuntu/bidipoqo/.env):
//   BIDIPOQO_UI_PASSCODE_HASH sha256 hex (required, or
//   BIDIPOQO_UI_PASSCODE plaintext fallback), BIDIPOQO_UI_SECRET
//   (falls back passcode hash, then passcode), BIDIPOQO_BRIDGE_TOKEN
//   (required), BIDIPOQO_SUBMIT_TOKEN (optional machine bearer),
//   BIDIPOQO_PUBLISHER_PRIVATE_KEY (default ./publisher-private.pem),
//   BIDIPOQO_PUBLIC_BASE (default https://api.casuconsulto.click/bidipoqo),
//   BIDIPOQO_DATA_DIR (default ./data), PASSKEY_STATE (default
//   ./data/passkeys.json; prod shared /home/ubuntu/passkeys/passkeys.json),
//   BIDIPOQO_CHAIN_TURN_CAP (10), BIDIPOQO_CHAIN_DEADLINE_SECONDS
//   (3600), BIDIPOQO_CHAIN_ORIGIN_POLICY json per-origin ceilings,
//   BIDIPOQO_HANDLER_ORIGINS, BIDIPOQO_DEFAULT_HANDLER (bidipoqo),
//   BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS (15), BIDIPOQO_HOST /
//   BIDIPOQO_PORT (127.0.0.1:8004; caddy tls :443 proxies here).
// fails closed at startup when passcode/bridge token/publisher key
// missing or unreadable. cors allowlist ALLOWED_ORIGINS with
// credentials; session cookie Path=/bidipoqo.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Database } from "bun:sqlite";
import * as passkey from "./passkey.mjs";

export const MAX_TEXT = 2000;
export const MAX_MACHINE_TEXT = 20000;
export const MAX_BODY_BYTES = 256 * 1024;
export const SESSION_TTL_MS = 24 * 60 * 60 * 1000;
export const EVENT_TTL_SECONDS = 3600;
export const SESSION_COOKIE_NAME = "bidipoqo_session";
export const SESSION_COOKIE_PATH = "/bidipoqo";
const ID_RE = /^bp-\d{8}-\d{6}-[0-9a-f]{6}$/;
const ORIGIN_RE = /^[A-Za-z0-9._-]{1,64}$/;
const CHAIN_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const CHAIN_KEYS = new Set(["id", "turn", "parent_id", "turn_cap", "started_at", "deadline_at"]);
const DEFAULT_CHAIN_TURN_CAP = 10;
const DEFAULT_CHAIN_DEADLINE_SECONDS = 3600;
const MAX_CHAIN_TURN_CAP = 1000;
const MAX_CHAIN_DEADLINE_SECONDS = 86400;
const CHAIN_RETENTION_GRACE_SECONDS = 3600;
// browser consumers, with credentials. standing rule (oz, dec 11,
// 2026): wiring a project up includes adding its origin (prod +
// preview) here and redeploying.
export const ALLOWED_ORIGINS = [
  "https://casuconsulto.click",
  "https://bidipoqo.casuconsulto.click",
  "https://tunes.casuconsulto.click",
  "https://tunes.preview.casuconsulto.click",
];
const BASE_DIR = path.dirname(fileURLToPath(import.meta.url));
const PASSKEY_RP_NAME = "bidipoqo";
const PASSKEY_SURFACE = "bidipoqo";
const PASSKEY_ORIGINS = [
  "https://casuconsulto.click",
  "https://bidipoqo.casuconsulto.click",
];

const env = (name, dflt = "") => process.env[name] ?? dflt;
const nowSec = () => Math.floor(Date.now() / 1000);
const isInt = (v) => typeof v === "number" && Number.isInteger(v);

function passkeyOrigin(req) {
  const origin = req.headers.get("origin") || "";
  return PASSKEY_ORIGINS.includes(origin) ? origin : null;
}
const passkeyRpId = (origin) => origin.replace(/^https:\/\//, "");

export function publicBase() {
  return env("BIDIPOQO_PUBLIC_BASE", "https://api.casuconsulto.click/bidipoqo").replace(/\/+$/, "");
}

export function dataDir() {
  const d = env("BIDIPOQO_DATA_DIR", path.join(BASE_DIR, "data"));
  fs.mkdirSync(d, { recursive: true });
  return d;
}
const dbPath = () => path.join(dataDir(), "bidipoqo.db");

function sessionSecret() {
  return env("BIDIPOQO_UI_SECRET") || env("BIDIPOQO_UI_PASSCODE_HASH") || env("BIDIPOQO_UI_PASSCODE");
}

// canonical json the signature covers: sorted keys, tight separators,
// non-ascii \u-escaped (python json.dumps ensure_ascii default).
export function canonicalJson(obj) {
  if (obj === null) return "null";
  if (typeof obj === "number" || typeof obj === "boolean") return JSON.stringify(obj);
  if (typeof obj === "string") {
    return JSON.stringify(obj).replace(/[\u007f-\uffff]/g,
      (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  }
  if (Array.isArray(obj)) return "[" + obj.map(canonicalJson).join(",") + "]";
  const keys = Object.keys(obj).sort();
  return "{" + keys.map((k) => canonicalJson(k) + ":" + canonicalJson(obj[k])).join(",") + "}";
}

export const isoUtc = (ms) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");

export function newEventId(now = new Date()) {
  const stamp = now.toISOString().replace(/[-:]/g, "").replace("T", "-").slice(0, 15);
  return `bp-${stamp}-${crypto.randomBytes(3).toString("hex")}`;
}

export function cleanText(text, maxChars = MAX_TEXT) {
  if (typeof text !== "string") return null;
  const t = text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, "").trim();
  if (!t || [...t].length > maxChars) return null;
  return t;
}

// null absent, string well-formed, false malformed (caller 400)
export function cleanOrigin(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "string" && ORIGIN_RE.test(value)) return value;
  return false;
}

// handler routing: manifest outputs name ~/hooks/spool/<handler>/out/
const DEFAULT_HANDLER = "bidipoqo";
const DEFAULT_HANDLER_ORIGINS = {
  "bownser-mention": "bownser-mention",
  "pair-terminal": "pair-terminal",
};
const HANDLER_RE = /^[A-Za-z0-9._-]{1,64}$/;

export function handlerForOrigin(origin) {
  const table = { ...DEFAULT_HANDLER_ORIGINS };
  const raw = env("BIDIPOQO_HANDLER_ORIGINS");
  if (raw) {
    let extra = null;
    try { extra = JSON.parse(raw); } catch {}
    if (extra && typeof extra === "object" && !Array.isArray(extra)) {
      for (const [k, v] of Object.entries(extra)) {
        if (typeof v === "string" && HANDLER_RE.test(v)) table[k] = v;
      }
    }
  }
  const handler = origin ? table[origin] : null;
  if (handler && HANDLER_RE.test(handler)) return handler;
  const dflt = env("BIDIPOQO_DEFAULT_HANDLER", DEFAULT_HANDLER);
  return HANDLER_RE.test(dflt) ? dflt : DEFAULT_HANDLER;
}

export function parseIsoEpoch(stamp) {
  if (typeof stamp !== "string" || !stamp) return null;
  if (!/^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/.test(stamp)) {
    return null;
  }
  const ms = Date.parse(stamp.replace(" ", "T"));
  return Number.isNaN(ms) ? null : Math.floor(ms / 1000);
}

export function validChain(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  if (!Object.keys(value).every((k) => CHAIN_KEYS.has(k))) return false;
  if (typeof value.id !== "string" || !CHAIN_ID_RE.test(value.id)) return false;
  if (!isInt(value.turn) || value.turn < 1 || value.turn > 1000) return false;
  const parent = value.parent_id ?? null;
  if (parent !== null && !(typeof parent === "string" && CHAIN_ID_RE.test(parent))) return false;
  const cap = value.turn_cap ?? null;
  if (cap !== null && (!isInt(cap) || cap < 1 || cap > MAX_CHAIN_TURN_CAP)) return false;
  for (const field of ["started_at", "deadline_at"]) {
    const stamp = value[field] ?? null;
    if (stamp !== null && (typeof stamp !== "string" || parseIsoEpoch(stamp) === null)) return false;
  }
  return true;
}

function policyInt(value, dflt, maximum) {
  let number;
  if (typeof value === "boolean") number = value ? 1 : 0;
  else if (typeof value === "number") number = Math.trunc(value);
  else if (typeof value === "string" && /^[+-]?\d+$/.test(value.trim())) {
    number = parseInt(value.trim(), 10);
  } else return dflt;
  if (Number.isNaN(number) || number < 1) return dflt;
  return Math.min(number, maximum);
}

// {turn_cap, deadline_seconds} or false when request malformed/looser
export function chainPolicy(origin, requested = null) {
  let cap = policyInt(env("BIDIPOQO_CHAIN_TURN_CAP"), DEFAULT_CHAIN_TURN_CAP, MAX_CHAIN_TURN_CAP);
  let deadline = policyInt(env("BIDIPOQO_CHAIN_DEADLINE_SECONDS"),
    DEFAULT_CHAIN_DEADLINE_SECONDS, MAX_CHAIN_DEADLINE_SECONDS);
  let overrides = {};
  try { overrides = JSON.parse(env("BIDIPOQO_CHAIN_ORIGIN_POLICY") || "{}"); } catch {}
  if (overrides && typeof overrides === "object"
      && overrides[origin] && typeof overrides[origin] === "object") {
    const own = overrides[origin];
    if ("turn_cap" in own) cap = Math.min(cap, policyInt(own.turn_cap, cap, MAX_CHAIN_TURN_CAP));
    if ("deadline_seconds" in own) {
      deadline = Math.min(deadline,
        policyInt(own.deadline_seconds, deadline, MAX_CHAIN_DEADLINE_SECONDS));
    }
  }
  if (requested !== null && requested !== undefined) {
    if (typeof requested !== "object" || Array.isArray(requested)
        || !Object.keys(requested).every((k) => k === "turn_cap" || k === "deadline_seconds")) {
      return false;
    }
    for (const [field, ceiling] of [["turn_cap", cap], ["deadline_seconds", deadline]]) {
      if (field in requested) {
        const v = requested[field];
        if (!isInt(v) || v < 1 || v > ceiling) return false;
      }
    }
    cap = requested.turn_cap ?? cap;
    deadline = requested.deadline_seconds ?? deadline;
  }
  return { turn_cap: cap, deadline_seconds: deadline };
}

function timingSafeEqual(a, b) {
  const ba = Buffer.from(String(a)), bb = Buffer.from(String(b));
  if (ba.length !== bb.length) {
    crypto.timingSafeEqual(ba, ba); // keep the compare cost shape
    return false;
  }
  return crypto.timingSafeEqual(ba, bb);
}

// ------------------------------------------------------------------ store

let _db = null, _dbFile = null;
export function db() {
  const file = dbPath();
  if (_db && _dbFile === file) return _db;
  if (_db) try { _db.close(); } catch {}
  const conn = new Database(file);
  conn.exec(`
    CREATE TABLE IF NOT EXISTS payloads
      (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS events
      (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS results
      (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS claimed (id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS chains
      (chain_id TEXT PRIMARY KEY, origin TEXT, turn_cap INTEGER,
       started_at INTEGER, deadline_at INTEGER,
       updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS chain_turns
      (job_id TEXT PRIMARY KEY, chain_id TEXT NOT NULL,
       turn INTEGER NOT NULL, result TEXT,
       updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
  `);
  _db = conn;
  _dbFile = file;
  return conn;
}

export function prune(conn) {
  const now = nowSec();
  for (const table of ["payloads", "events", "results", "chains", "chain_turns"]) {
    conn.query(`DELETE FROM ${table} WHERE expires_at <= ?`).run(now);
  }
}

export function kvGet(conn, table, key) {
  prune(conn);
  const row = conn.query(`SELECT body FROM ${table} WHERE id = ?`).get(key);
  return row ? row.body : null;
}

export function kvSet(conn, table, key, body, ttl = EVENT_TTL_SECONDS) {
  conn.query(`INSERT OR REPLACE INTO ${table} (id, body, expires_at) VALUES (?, ?, ?)`)
    .run(key, body, nowSec() + ttl);
}

// ------------------------------------------------------------------ chains

function chainExpiry(deadlineEpoch) {
  const base = deadlineEpoch || nowSec();
  return Math.max(base + CHAIN_RETENTION_GRACE_SECONDS, nowSec() + 86400);
}

export function recordChain(conn, chain, origin = null) {
  if (!validChain(chain)) return;
  const now = nowSec();
  let started = parseIsoEpoch(chain.started_at || "");
  let deadline = parseIsoEpoch(chain.deadline_at || "");
  let cap;
  const row = conn.query(
    "SELECT origin, turn_cap, started_at, deadline_at FROM chains WHERE chain_id = ?")
    .get(chain.id);
  if (row) {
    origin = origin || row.origin;
    cap = chain.turn_cap || row.turn_cap;
    started = started || row.started_at;
    deadline = deadline || row.deadline_at;
  } else {
    cap = chain.turn_cap ?? null;
  }
  conn.query(`INSERT OR REPLACE INTO chains
    (chain_id, origin, turn_cap, started_at, deadline_at, updated_at, expires_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)`)
    .run(chain.id, origin, cap, started, deadline, now, chainExpiry(deadline));
}

export function recordChainTurn(conn, jobId, chain, origin = null, result = null) {
  if (!validChain(chain)) chain = { id: jobId, turn: 1 };
  recordChain(conn, chain, origin);
  const deadline = parseIsoEpoch(chain.deadline_at || "");
  const existing = conn.query("SELECT result FROM chain_turns WHERE job_id = ?").get(jobId);
  const body = result !== null ? JSON.stringify(result) : (existing ? existing.result : null);
  conn.query(`INSERT OR REPLACE INTO chain_turns
    (job_id, chain_id, turn, result, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)`)
    .run(jobId, chain.id, chain.turn, body, nowSec(), chainExpiry(deadline));
}

function turnDetails(result) {
  return result && typeof result === "object" && !Array.isArray(result)
    && result.details && typeof result.details === "object" && !Array.isArray(result.details)
    ? result.details : {};
}

// chain_row: {chain_id,origin,turn_cap,started_at,deadline_at}|null
// turns: [{job_id,turn,result,updated_at}]
export function aggregateChain(chainRow, turns, now = null) {
  now = now === null ? nowSec() : now;
  const cap = chainRow ? chainRow.turn_cap : null;
  const deadline = chainRow ? chainRow.deadline_at : null;
  const ordered = [...turns].sort((a, b) => a.turn - b.turn || a.updated_at - b.updated_at);
  const out = {
    state: "working", turn: ordered.length ? ordered[ordered.length - 1].turn : 1,
    answer: null, needs: null, proof: null, error: null, result: null,
  };
  for (const t of ordered) {
    if (!t.result || typeof t.result !== "object" || t.result.status !== "ok") continue;
    const details = turnDetails(t.result);
    if (details.done === true || !("done" in details)) {
      return { ...out, state: "done", turn: t.turn, result: t.result,
               answer: "answer" in details ? details.answer : (t.result.summary ?? null) };
    }
  }
  if (!ordered.length) {
    if (deadline && now > deadline) {
      out.state = "failed";
      out.error = "chain deadline exceeded waiting for turn 1 result";
    }
    return out;
  }
  const last = ordered[ordered.length - 1];
  out.result = [...ordered].reverse().find((t) => t.result !== null)?.result ?? null;
  if (last.result === null) {
    if (deadline && now > deadline) {
      out.state = "failed";
      out.error = `chain deadline exceeded while turn ${last.turn} was working`;
    }
    return out;
  }
  if (typeof last.result === "object" && last.result.status === "error") {
    out.state = "failed";
    out.error = last.result.summary || `turn ${last.turn} failed`;
    return out;
  }
  const details = turnDetails(last.result);
  if (details.done === false) {
    out.needs = details.needs ?? null;
    out.proof = details.proof ?? null;
    if (cap && last.turn >= cap) {
      out.state = "failed";
      out.error = `chain turn cap ${cap} reached at turn ${last.turn}; stalled on needs`;
    } else if (deadline && now > deadline) {
      out.state = "failed";
      out.error = `chain deadline exceeded at turn ${last.turn}; stalled on needs`;
    } else {
      out.state = "waiting-on-needs";
    }
    return out;
  }
  return out;
}

export function chainView(conn, eventId) {
  prune(conn);
  let row = conn.query(
    "SELECT chain_id, origin, turn_cap, started_at, deadline_at FROM chains WHERE chain_id = ?")
    .get(eventId);
  let chainId = eventId;
  if (!row) {
    const turnRow = conn.query("SELECT chain_id FROM chain_turns WHERE job_id = ?").get(eventId);
    if (turnRow) {
      chainId = turnRow.chain_id;
      row = conn.query(
        "SELECT chain_id, origin, turn_cap, started_at, deadline_at FROM chains WHERE chain_id = ?")
        .get(chainId);
    }
  }
  const turns = conn.query(
    "SELECT job_id, turn, result, updated_at FROM chain_turns WHERE chain_id = ?")
    .all(chainId)
    .map((r) => {
      let result = null;
      if (r.result) {
        try { result = JSON.parse(r.result); } catch { result = { raw: r.result }; }
      }
      return { job_id: r.job_id, turn: r.turn, result, updated_at: r.updated_at };
    });
  if (!row && !turns.length) return null;
  const agg = aggregateChain(row, turns);
  let origin = row ? row.origin : null;
  if (!origin && agg.result) origin = turnDetails(agg.result).origin;
  const chain = {
    id: chainId,
    origin: origin || "unknown",
    turn: agg.turn,
    turn_cap: row ? row.turn_cap : null,
    deadline_at: row && row.deadline_at ? isoUtc(row.deadline_at * 1000) : null,
    state: agg.state,
  };
  return { chain, state: agg.state, answer: agg.answer, needs: agg.needs,
           proof: agg.proof, error: agg.error, result: agg.result };
}

// ------------------------------------------------------------------- auth

export function signSession(expMs) {
  const payload = Buffer.from(JSON.stringify({ v: 1, exp: expMs })).toString("base64url");
  const sig = crypto.createHmac("sha256", sessionSecret()).update(payload).digest();
  return `${payload}.${sig.toString("base64url")}`;
}

export function verifySession(token) {
  const secret = sessionSecret();
  if (!token || !secret) return false;
  const dot = String(token).indexOf(".");
  if (dot < 0) return false;
  const payload = String(token).slice(0, dot);
  const sig = String(token).slice(dot + 1);
  const want = crypto.createHmac("sha256", secret).update(payload).digest().toString("base64url");
  if (!timingSafeEqual(sig, want)) return false;
  try {
    const data = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    return data.v === 1 && isInt(data.exp) && data.exp > Date.now();
  } catch {
    return false;
  }
}

function cookieValue(req, name) {
  const header = req.headers.get("cookie") || "";
  for (const part of header.split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq).trim() === name) {
      let v = part.slice(eq + 1).trim();
      if (v.startsWith('"') && v.endsWith('"')) v = v.slice(1, -1);
      return v;
    }
  }
  return "";
}

function bearer(req) {
  const auth = req.headers.get("authorization") || "";
  return auth.startsWith("Bearer ") ? auth.slice(7).trim() : null;
}

export function authedUi(req) {
  if (verifySession(cookieValue(req, SESSION_COOKIE_NAME))) return true;
  const token = bearer(req);
  return token !== null && verifySession(token);
}

export function authedBridge(req) {
  const token = env("BIDIPOQO_BRIDGE_TOKEN");
  if (!token) return false;
  const presented = bearer(req);
  return presented !== null && timingSafeEqual(presented, token);
}

export function authedMachine(req) {
  const token = env("BIDIPOQO_SUBMIT_TOKEN");
  if (!token) return false;
  const presented = bearer(req);
  return presented !== null && timingSafeEqual(presented, token);
}

export function passcodeMatches(passcode) {
  if (typeof passcode !== "string" || !passcode) return false;
  const h = env("BIDIPOQO_UI_PASSCODE_HASH");
  if (h) {
    const digest = crypto.createHash("sha256").update(passcode).digest("hex");
    return timingSafeEqual(digest, h.toLowerCase());
  }
  const plain = env("BIDIPOQO_UI_PASSCODE");
  if (!plain) return false;
  return timingSafeEqual(passcode, plain);
}

function isHttps(req) {
  return req.headers.get("x-forwarded-proto") === "https"
    || new URL(req.url).protocol === "https:";
}

function sessionCookieValue(req, token, maxAge) {
  const secure = isHttps(req) ? "; Secure" : "";
  return `${SESSION_COOKIE_NAME}=${token}; HttpOnly; SameSite=Strict; `
    + `Path=${SESSION_COOKIE_PATH}; Max-Age=${maxAge}${secure}`;
}

function sessionResponse(req) {
  const exp = Date.now() + SESSION_TTL_MS;
  const token = signSession(exp);
  return json(200, { ok: true, exp },
    { "set-cookie": sessionCookieValue(req, token, SESSION_TTL_MS / 1000) });
}

function clientIp(req, server) {
  const xff = req.headers.get("x-forwarded-for") || "";
  if (xff) return xff.split(",").pop().trim();
  return server?.requestIP?.(req)?.address || "unknown";
}

// ------------------------------------------------------------------ signing

export function publisherKeyPath() {
  return env("BIDIPOQO_PUBLISHER_PRIVATE_KEY", path.join(BASE_DIR, "publisher-private.pem"));
}

let _keyCache = null;
function publisherKey() {
  const file = publisherKeyPath();
  const stat = fs.statSync(file);
  const stamp = `${file}:${stat.mtimeMs}:${stat.size}`;
  if (_keyCache?.stamp === stamp) return _keyCache.key;
  const key = crypto.createPrivateKey(fs.readFileSync(file, "utf8"));
  _keyCache = { stamp, key };
  return key;
}

export function signEvent(fields) {
  const data = Buffer.from(canonicalJson(fields), "utf8");
  try {
    return crypto.sign(null, data, publisherKey()).toString("base64");
  } catch (err) {
    throw new Error(`sign failed: ${err.message}`);
  }
}

// ------------------------------------------------------- bridge push (sse)
// single-process fan-out, same as python: subscribers in memory,
// storeEvent notifies after commit, sqlite pending/claimed is truth.
export const _bridgeSubscribers = new Set();

export function notifyPending(eventId) {
  for (const sub of [..._bridgeSubscribers]) {
    try { sub.push(eventId); } catch { _bridgeSubscribers.delete(sub); }
  }
}

function pendingEventIds() {
  const conn = db();
  prune(conn);
  const claimed = new Set(conn.query("SELECT id FROM claimed").all().map((r) => r.id));
  const ids = [];
  for (const { id } of conn.query("SELECT id FROM pending").all()) {
    if (claimed.has(id)) continue;
    if (kvGet(conn, "events", id)) ids.push(id);
  }
  return ids;
}

function bridgeHeartbeatSeconds() {
  const value = parseFloat(env("BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS") || "15");
  return Number.isFinite(value) && value > 0 ? value : 15;
}

const ssePending = (eventId) => `event: pending\ndata: ${JSON.stringify({ id: eventId })}\n\n`;

function bridgeEventStream() {
  const queue = [];
  let wake = null;
  const sub = {
    push(id) { queue.push(id); wake?.(); },
  };
  _bridgeSubscribers.add(sub);
  const heartbeatMs = bridgeHeartbeatSeconds() * 1000;
  let cancelled = false;
  return new ReadableStream({
    async start(controller) {
      const enc = new TextEncoder();
      try {
        controller.enqueue(enc.encode(": connected\n\n"));
        for (const id of pendingEventIds()) controller.enqueue(enc.encode(ssePending(id)));
        while (!cancelled) {
          if (!queue.length) {
            await Promise.race([
              new Promise((resolve) => { wake = resolve; }),
              new Promise((resolve) => setTimeout(resolve, heartbeatMs)),
            ]);
            wake = null;
          }
          if (cancelled) break;
          if (queue.length) {
            while (queue.length) controller.enqueue(enc.encode(ssePending(queue.shift())));
          } else {
            controller.enqueue(enc.encode(": heartbeat\n\n"));
          }
        }
      } catch {
        // client went away mid-enqueue; cleanup below
      } finally {
        _bridgeSubscribers.delete(sub);
        try { controller.close(); } catch {}
      }
    },
    cancel() {
      cancelled = true;
      _bridgeSubscribers.delete(sub);
      wake?.();
    },
  });
}

// ---------------------------------------------------------------------- http

function json(status, content, headers = {}) {
  return new Response(JSON.stringify(content), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}
const err = (status, message) => json(status, { ok: false, error: message });
const ok = (content) => json(200, { ok: true, ...content });

async function readJson(req) {
  const raw = Buffer.from(await req.arrayBuffer());
  if (raw.length > MAX_BODY_BYTES) throw new Error("body too large");
  if (!raw.length) return {};
  const body = JSON.parse(raw.toString("utf8"));
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new Error("body is not an object");
  }
  return body;
}

export const validId = (v) => typeof v === "string" && ID_RE.test(v);

export function storeEvent(text, origin = null, policy = null) {
  if (policy === null) policy = chainPolicy(origin);
  const now = new Date();
  const eventId = newEventId(now);
  const timestamp = isoUtc(now.getTime());
  const expiresAt = isoUtc(now.getTime() + EVENT_TTL_SECONDS * 1000);
  const deadlineAt = isoUtc(now.getTime() + policy.deadline_seconds * 1000);
  const payloadUrl = `${publicBase()}/api/bidipoqo/payload?id=${eventId}`;
  const chain = {
    id: eventId, turn: 1, parent_id: null, turn_cap: policy.turn_cap,
    started_at: timestamp, deadline_at: deadlineAt,
  };
  const manifest = {
    inputs: [payloadUrl],
    outputs: [`~/hooks/spool/${handlerForOrigin(origin)}/out/${eventId}.json`],
    chain,
  };
  if (origin !== null) manifest.origin = origin;
  const fields = {
    id: eventId, type: "freeform", timestamp, expires_at: expiresAt,
    manifest, payload_url: payloadUrl,
  };
  const event = { ...fields, signature: signEvent(fields) };
  const conn = db();
  kvSet(conn, "payloads", eventId, JSON.stringify({ message: text }));
  kvSet(conn, "events", eventId, JSON.stringify(event));
  conn.query("INSERT OR IGNORE INTO pending (id) VALUES (?)").run(eventId);
  recordChain(conn, chain, origin);
  notifyPending(eventId);
  return eventId;
}

async function submitCommon(req, maxChars, maxLabel) {
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  const text = cleanText(body.text, maxChars);
  if (text === null) return err(400, `text is required, max ${maxLabel} chars`);
  const origin = cleanOrigin(body.origin);
  if (origin === false) return err(400, "origin must be 1-64 chars of [A-Za-z0-9._-]");
  const policy = chainPolicy(origin, body.chain ?? null);
  if (policy === false) {
    return err(400, "chain policy request malformed or looser than service config");
  }
  try {
    return ok({ id: storeEvent(text, origin, policy) });
  } catch (e) {
    return err(503, e.message);
  }
}

const routes = new Map(); // "METHOD path" -> handler(req, url, server)
const route = (method, p, fn) => routes.set(`${method} ${p}`, fn);

route("GET", "/health", () => json(200, { ok: true, service: "bidipoqo" }));
route("GET", "/", () => json(200, { ok: true, service: "bidipoqo" }));

route("POST", "/api/bidipoqo/auth", async (req) => {
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  if (!passcodeMatches(body.passcode)) return err(401, "unauthorized");
  return sessionResponse(req);
});
route("DELETE", "/api/bidipoqo/auth", (req) =>
  json(200, { ok: true }, { "set-cookie": sessionCookieValue(req, "", 0) }));

route("POST", "/api/bidipoqo/auth/passkey/login/options", (req, _url, server) => {
  if (passkey.optionsRateLimited(clientIp(req, server))) {
    return err(429, "too many attempts — wait a bit");
  }
  const origin = passkeyOrigin(req);
  if (origin === null) return err(403, "origin not allowed");
  try {
    const rpId = passkeyRpId(origin);
    const options = passkey.requestOptions(rpId, PASSKEY_SURFACE);
    return ok({ enrolled: passkey.enrolledCount(rpId) > 0, publicKey: options });
  } catch (e) {
    if (e instanceof passkey.RegistryError) return err(503, "passkey registry unavailable");
    throw e;
  }
});

route("POST", "/api/bidipoqo/auth/passkey/login/finish", async (req) => {
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  try {
    const origin = passkeyOrigin(req);
    if (origin === null) return err(401, "unauthorized");
    passkey.finishLogin(passkeyRpId(origin), [origin], PASSKEY_SURFACE, body.credential);
  } catch (e) {
    if (e instanceof passkey.RegistryError) return err(503, "passkey registry unavailable");
    if (e instanceof passkey.WebAuthnError) return err(401, "unauthorized");
    throw e;
  }
  return sessionResponse(req);
});

route("POST", "/api/bidipoqo/auth/passkey/register/options", (req, _url, server) => {
  if (!authedUi(req)) return err(401, "unauthorized");
  if (passkey.optionsRateLimited(clientIp(req, server))) {
    return err(429, "too many attempts — wait a bit");
  }
  try {
    const origin = passkeyOrigin(req);
    if (origin === null) return err(403, "origin not allowed");
    const options = passkey.creationOptions(passkeyRpId(origin), PASSKEY_RP_NAME, PASSKEY_SURFACE);
    return ok({ publicKey: options });
  } catch (e) {
    if (e instanceof passkey.RegistryError) return err(503, "passkey registry unavailable");
    throw e;
  }
});

route("POST", "/api/bidipoqo/auth/passkey/register/finish", async (req) => {
  if (!authedUi(req)) return err(401, "unauthorized");
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  try {
    const origin = passkeyOrigin(req);
    if (origin === null) return err(401, "unauthorized");
    const record = passkey.finishEnrollment(
      passkeyRpId(origin), [origin], PASSKEY_SURFACE, body.credential);
    return ok({ enrolled: true, credential_id: record.credential_id });
  } catch (e) {
    if (e instanceof passkey.RegistryError) return err(503, "passkey registry unavailable");
    if (e instanceof passkey.WebAuthnError) return err(401, "unauthorized");
    throw e;
  }
});

route("POST", "/api/bidipoqo/submit", (req) =>
  authedUi(req) ? submitCommon(req, MAX_TEXT, "2000") : err(401, "unauthorized"));
route("POST", "/api/bidipoqo/submit-machine", (req) =>
  authedMachine(req) ? submitCommon(req, MAX_MACHINE_TEXT, "20000") : err(401, "unauthorized"));

route("GET", "/api/bidipoqo/payload", (_req, url) => {
  const eventId = url.searchParams.get("id") || "";
  if (!validId(eventId)) return err(400, "invalid id");
  const raw = kvGet(db(), "payloads", eventId);
  if (!raw) return err(404, "not found");
  try {
    return json(200, JSON.parse(raw));
  } catch {
    return err(502, "stored payload is not json");
  }
});

route("GET", "/api/bidipoqo/status", (req, url) => {
  if (!authedUi(req) && !authedMachine(req)) return err(401, "unauthorized");
  const eventId = url.searchParams.get("id") || "";
  if (!validId(eventId)) return err(400, "invalid id");
  const conn = db();
  const view = chainView(conn, eventId);
  if (view === null) {
    const raw = kvGet(conn, "results", eventId);
    if (!raw) {
      return ok({ id: eventId, status: "pending", result: null,
                  chain_state: "working", chain: null, answer: null });
    }
    let result;
    try { result = JSON.parse(raw); } catch { result = { raw }; }
    const details = turnDetails(result);
    let legacy, state;
    if (result && typeof result === "object" && result.status === "error") {
      legacy = "error"; state = "failed";
    } else if (details.done === false) {
      legacy = "needs"; state = "waiting-on-needs";
    } else {
      legacy = "ok"; state = "done";
    }
    return ok({ id: eventId, status: legacy, result, chain_state: state, chain: null,
                answer: state === "done" ? (details.answer ?? null) : null });
  }
  let legacy = { working: "pending", "waiting-on-needs": "needs",
                 done: "ok", failed: "error" }[view.state];
  if (view.state === "working" && view.result !== null) legacy = "needs";
  return ok({ id: eventId, status: legacy, result: view.result,
              chain_state: view.state, chain: view.chain, answer: view.answer,
              needs: view.needs, proof: view.proof, error: view.error });
});

const bridgeEvents = (req) => {
  if (!authedBridge(req)) return err(401, "unauthorized");
  return new Response(bridgeEventStream(), {
    status: 200,
    headers: {
      "content-type": "text/event-stream",
      "cache-control": "no-store",
      "x-accel-buffering": "no",
    },
  });
};
route("GET", "/api/bidipoqo/bridge/events", bridgeEvents);
route("GET", "/bridge/events", bridgeEvents);

route("GET", "/api/bidipoqo/pending", (req) => {
  if (!authedBridge(req)) return err(401, "unauthorized");
  const conn = db();
  prune(conn);
  const ids = conn.query("SELECT id FROM pending").all().map((r) => r.id);
  const claimed = new Set(conn.query("SELECT id FROM claimed").all().map((r) => r.id));
  const events = [];
  for (const eventId of ids) {
    if (claimed.has(eventId)) continue;
    const raw = kvGet(conn, "events", eventId);
    if (!raw) continue;
    try { events.push(JSON.parse(raw)); } catch { continue; }
  }
  return ok({ events });
});

route("POST", "/api/bidipoqo/claim", async (req) => {
  if (!authedBridge(req)) return err(401, "unauthorized");
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  if (!validId(body.id)) return err(400, "invalid id");
  const conn = db();
  conn.query("INSERT OR IGNORE INTO claimed (id) VALUES (?)").run(body.id);
  conn.query("DELETE FROM pending WHERE id = ?").run(body.id);
  return ok({ id: body.id });
});

route("POST", "/api/bidipoqo/result", async (req) => {
  if (!authedBridge(req)) return err(401, "unauthorized");
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  if (!validId(body.id)) return err(400, "invalid id");
  if (!body.result || typeof body.result !== "object" || Array.isArray(body.result)) {
    return err(400, "result is required");
  }
  let chain = body.chain ?? null;
  if (chain !== null && !validChain(chain)) return err(400, "invalid chain");
  let origin = cleanOrigin(body.origin);
  if (origin === false) return err(400, "invalid origin");
  const resultObj = body.result;
  if (chain === null && validChain(turnDetails(resultObj).chain)) {
    chain = turnDetails(resultObj).chain;
  }
  if (origin === null) {
    const declared = turnDetails(resultObj).origin;
    origin = cleanOrigin(declared) ? declared : null;
  }
  const conn = db();
  if (chain !== null) {
    const deadline = parseIsoEpoch(chain.deadline_at || "");
    const ttl = Math.max(EVENT_TTL_SECONDS, chainExpiry(deadline) - nowSec());
    kvSet(conn, "results", body.id, JSON.stringify(resultObj), ttl);
    recordChainTurn(conn, body.id, chain, origin, resultObj);
  } else {
    kvSet(conn, "results", body.id, JSON.stringify(resultObj));
  }
  return ok({ id: body.id });
});

route("POST", "/api/bidipoqo/chain-turn", async (req) => {
  if (!authedBridge(req)) return err(401, "unauthorized");
  let body;
  try { body = await readJson(req); } catch { return err(400, "invalid json"); }
  if (!validId(body.id)) return err(400, "invalid id");
  if (!validChain(body.chain)) return err(400, "invalid chain");
  const origin = cleanOrigin(body.origin);
  if (origin === false) return err(400, "invalid origin");
  recordChainTurn(db(), body.id, body.chain, origin, null);
  return ok({ id: body.id });
});

// cors (starlette CORSMiddleware shape) + no-store on every response
function corsHeaders(req) {
  const origin = req.headers.get("origin");
  if (!origin || !ALLOWED_ORIGINS.includes(origin)) return {};
  return {
    "access-control-allow-origin": origin,
    "access-control-allow-credentials": "true",
    vary: "Origin",
  };
}

function preflight(req) {
  const origin = req.headers.get("origin");
  const requestedMethod = req.headers.get("access-control-request-method");
  if (!origin || !ALLOWED_ORIGINS.includes(origin)
      || !["GET", "POST", "DELETE", "OPTIONS"].includes(requestedMethod)) {
    return new Response("Disallowed CORS preflight", { status: 400 });
  }
  const headers = {
    ...corsHeaders(req),
    "access-control-allow-methods": "DELETE, GET, OPTIONS, POST",
    "access-control-max-age": "600",
  };
  const requestedHeaders = req.headers.get("access-control-request-headers");
  if (requestedHeaders) {
    const allowed = ["content-type", "authorization"];
    const asked = requestedHeaders.split(",").map((h) => h.trim().toLowerCase());
    if (!asked.every((h) => allowed.includes(h))) {
      return new Response("Disallowed CORS headers", { status: 400 });
    }
    headers["access-control-allow-headers"] = asked.join(", ");
  }
  return new Response("OK", { status: 200, headers });
}

export async function handleRequest(req, server = null) {
  let response;
  try {
    if (req.method === "OPTIONS" && req.headers.get("origin")
        && req.headers.get("access-control-request-method")) {
      response = preflight(req);
    } else {
      const url = new URL(req.url);
      const method = req.method === "HEAD" ? "GET" : req.method;
      const handler = routes.get(`${method} ${url.pathname}`);
      if (handler) {
        response = await handler(req, url, server);
      } else if ([...routes.keys()].some((k) => k.endsWith(" " + url.pathname))) {
        response = json(405, { detail: "Method Not Allowed" });
      } else {
        response = json(404, { detail: "Not Found" });
      }
    }
  } catch (e) {
    console.error("bidipoqo: unhandled", e);
    response = json(500, { detail: "Internal Server Error" });
  }
  const headers = new Headers(response.headers);
  for (const [k, v] of Object.entries(corsHeaders(req))) {
    if (!headers.has(k)) headers.set(k, v);
  }
  headers.set("cache-control", "no-store");
  return new Response(req.method === "HEAD" ? null : response.body,
    { status: response.status, headers });
}

export function checkConfig() {
  const missing = [];
  if (!env("BIDIPOQO_UI_PASSCODE_HASH") && !env("BIDIPOQO_UI_PASSCODE")) {
    missing.push("BIDIPOQO_UI_PASSCODE_HASH (or BIDIPOQO_UI_PASSCODE)");
  }
  if (!env("BIDIPOQO_BRIDGE_TOKEN")) missing.push("BIDIPOQO_BRIDGE_TOKEN");
  const keyPath = publisherKeyPath();
  if (!fs.existsSync(keyPath)) {
    missing.push(`publisher private key file: ${keyPath}`);
  } else {
    try {
      const key = crypto.createPrivateKey(fs.readFileSync(keyPath, "utf8"));
      if (key.asymmetricKeyType !== "ed25519") throw new Error("not ed25519");
    } catch {
      missing.push(`publisher private key unreadable: ${keyPath}`);
    }
  }
  if (missing.length) {
    for (const item of missing) console.error(`bidipoqo: missing config: ${item}`);
    process.exit(1);
  }
}

if (import.meta.main) {
  checkConfig();
  prune(db());
  const hostname = env("BIDIPOQO_HOST", "127.0.0.1");
  const port = parseInt(env("BIDIPOQO_PORT", "8004"), 10);
  Bun.serve({
    hostname,
    port,
    idleTimeout: 0, // bridge sse is deliberately long-lived; heartbeat keeps it honest
    fetch: (req, server) => handleRequest(req, server),
  });
  console.log(`bidipoqo listening on ${hostname}:${port}`);
}
