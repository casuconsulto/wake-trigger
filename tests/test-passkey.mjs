#!/usr/bin/env bun
// tests for bidipoqo passkey sign-in + enrollment (bun port).
// run: bun tests/test-passkey.mjs
// software authenticator (es256, hand-crafted clientData/authData/
// attestation) drives the real endpoints via handleRequest; mirrors
// tests/test-passkey.py cases. state in a temp dir.
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ROOT = path.dirname(path.dirname(new URL(import.meta.url).pathname));
const RP_ID = "casuconsulto.click";
const HUB_ORIGIN = "https://casuconsulto.click";
const SUB_ORIGIN = "https://bidipoqo.casuconsulto.click";
const PASSCODE = "4242";

let PASS = 0, FAIL = 0;
function check(name, cond, detail = "") {
  if (cond) { PASS++; console.log(`PASS: ${name}`); }
  else { FAIL++; console.log(`FAIL: ${name} ${detail}`); }
}
const b64 = (raw) => Buffer.from(raw).toString("base64url");

// minimal cbor encoder (test-side)
function cborHead(major, arg) {
  if (arg < 24) return Buffer.from([(major << 5) | arg]);
  if (arg < 256) return Buffer.from([(major << 5) | 24, arg]);
  if (arg < 65536) {
    const b = Buffer.alloc(3); b[0] = (major << 5) | 25; b.writeUInt16BE(arg, 1); return b;
  }
  const b = Buffer.alloc(5); b[0] = (major << 5) | 26; b.writeUInt32BE(arg, 1); return b;
}
function cbor(value) {
  if (value === null) return Buffer.from([0xf6]);
  if (value === true) return Buffer.from([0xf5]);
  if (value === false) return Buffer.from([0xf4]);
  if (typeof value === "number") {
    return value >= 0 ? cborHead(0, value) : cborHead(1, -1 - value);
  }
  if (Buffer.isBuffer(value)) return Buffer.concat([cborHead(2, value.length), value]);
  if (typeof value === "string") {
    const raw = Buffer.from(value);
    return Buffer.concat([cborHead(3, raw.length), raw]);
  }
  if (Array.isArray(value)) {
    return Buffer.concat([cborHead(4, value.length), ...value.map(cbor)]);
  }
  if (value instanceof Map) {
    const parts = [cborHead(5, value.size)];
    for (const [k, v] of value) parts.push(cbor(k), cbor(v));
    return Buffer.concat(parts);
  }
  throw new TypeError(String(value));
}

class Authenticator {
  constructor() {
    this.credentialId = crypto.randomBytes(32);
    this.signCount = 0;
    const { publicKey, privateKey } = crypto.generateKeyPairSync("ec", { namedCurve: "P-256" });
    this.key = privateKey;
    this.jwk = publicKey.export({ format: "jwk" });
  }
  coseKey() {
    return cbor(new Map([
      [1, 2], [3, -7], [-1, 1],
      [-2, Buffer.from(this.jwk.x, "base64url")],
      [-3, Buffer.from(this.jwk.y, "base64url")],
    ]));
  }
  sign(data) {
    return crypto.sign("sha256", data, { key: this.key, dsaEncoding: "der" });
  }
  clientData(kind, challenge, origin) {
    return Buffer.from(JSON.stringify(
      { type: kind, challenge, origin, crossOrigin: false }));
  }
  authData(rpId, flags, signCount, attested = false) {
    let data = Buffer.concat([
      crypto.createHash("sha256").update(rpId).digest(),
      Buffer.from([flags]),
      (() => { const b = Buffer.alloc(4); b.writeUInt32BE(signCount); return b; })(),
    ]);
    if (attested) {
      const len = Buffer.alloc(2); len.writeUInt16BE(this.credentialId.length);
      data = Buffer.concat([data, Buffer.alloc(16), len, this.credentialId, this.coseKey()]);
    }
    return data;
  }
  create(challenge, { origin = HUB_ORIGIN, fmt = "none", flags = 0x01 | 0x04 | 0x40 } = {}) {
    const clientData = this.clientData("webauthn.create", challenge, origin);
    const authData = this.authData(origin.replace("https://", ""), flags, 0, true);
    const attStmt = fmt === "packed"
      ? new Map([["alg", -7], ["sig", this.sign(Buffer.concat(
          [authData, crypto.createHash("sha256").update(clientData).digest()]))]])
      : new Map();
    return {
      id: b64(this.credentialId), rawId: b64(this.credentialId), type: "public-key",
      response: {
        clientDataJSON: b64(clientData),
        attestationObject: b64(cbor(new Map([
          ["fmt", fmt], ["attStmt", attStmt], ["authData", authData]]))),
        transports: ["internal"],
      },
    };
  }
  get(challenge, { origin = HUB_ORIGIN, flags = 0x01 | 0x04, signCount = null } = {}) {
    if (signCount === null) signCount = ++this.signCount;
    const clientData = this.clientData("webauthn.get", challenge, origin);
    const authData = this.authData(origin.replace("https://", ""), flags, signCount);
    const signature = this.sign(Buffer.concat(
      [authData, crypto.createHash("sha256").update(clientData).digest()]));
    return {
      id: b64(this.credentialId), rawId: b64(this.credentialId), type: "public-key",
      response: {
        clientDataJSON: b64(clientData),
        authenticatorData: b64(authData),
        signature: b64(signature),
      },
    };
  }
}

const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "bidipoqo-pk-test-"));
const passkeyState = path.join(dataDir, "passkeys", "passkeys.json");
process.env.BIDIPOQO_DATA_DIR = dataDir;
process.env.PASSKEY_STATE = passkeyState;
process.env.BIDIPOQO_UI_PASSCODE_HASH =
  crypto.createHash("sha256").update(PASSCODE).digest("hex");
process.env.BIDIPOQO_UI_SECRET = "test-ui-secret";
process.env.BIDIPOQO_BRIDGE_TOKEN = "test-bridge-token";
process.env.BIDIPOQO_SUBMIT_TOKEN = "test-machine-token";

const app = await import(path.join(ROOT, "service", "app.mjs"));
const passkey = await import(path.join(ROOT, "service", "passkey.mjs"));

async function call(p, { cookies = null, body = {}, headers = {}, origin = HUB_ORIGIN } = {}) {
  const req = new Request(`http://127.0.0.1:8004${p}`, {
    method: "POST",
    headers: {
      origin, "x-forwarded-proto": "https", ...headers,
      ...(cookies ? { cookie: cookies } : {}),
    },
    body: JSON.stringify(body),
  });
  const resp = await app.handleRequest(req);
  let content = null;
  try { content = await resp.clone().json(); } catch {}
  return { status: resp.status, content, headers: resp.headers };
}
const AUTH = "/api/bidipoqo/auth";
const LOGIN_OPTS = `${AUTH}/passkey/login/options`;
const LOGIN_FIN = `${AUTH}/passkey/login/finish`;
const REG_OPTS = `${AUTH}/passkey/register/options`;
const REG_FIN = `${AUTH}/passkey/register/finish`;

function cookieAttrs(setCookie) {
  const parts = (setCookie || "=").split(";").map((p) => p.trim());
  const eq = parts[0].indexOf("=");
  const attrs = {};
  for (const part of parts.slice(1)) {
    const i = part.indexOf("=");
    attrs[i < 0 ? part : part.slice(0, i)] = i < 0 ? true : part.slice(i + 1);
  }
  return [parts[0].slice(0, eq), parts[0].slice(eq + 1), attrs];
}

let resp = await call(AUTH, { body: { passcode: "0000" } });
check("wrong passcode: 401", resp.status === 401, JSON.stringify(resp.content));
resp = await call(AUTH, { body: { passcode: PASSCODE } });
check("passcode login still works: 200", resp.status === 200);
const [pcName, pcToken, pcAttrs] = cookieAttrs(resp.headers.get("set-cookie"));
check("passcode cookie shape",
  pcName === "bidipoqo_session" && pcAttrs.Path === "/bidipoqo"
  && pcAttrs["Max-Age"] === "86400" && pcAttrs.HttpOnly === true
  && pcAttrs.SameSite === "Strict" && pcAttrs.Secure === true,
  JSON.stringify(pcAttrs));
const sessionCookies = `bidipoqo_session=${pcToken}`;

const authn = new Authenticator();

resp = await call(REG_OPTS);
check("register options without session: 401", resp.status === 401);
resp = await call(REG_OPTS, { cookies: sessionCookies });
check("register options with session: 200", resp.status === 200, JSON.stringify(resp.content));
let options = resp.content?.publicKey || {};
check("register options shape: rp/uv/resident/attestation/challenge",
  options.rp?.id === RP_ID && options.attestation === "none"
  && options.authenticatorSelection?.userVerification === "required"
  && options.authenticatorSelection?.residentKey === "preferred"
  && Boolean(options.challenge), JSON.stringify(options));
const cred = authn.create(options.challenge || "");
resp = await call(REG_FIN, { body: { credential: cred } });
check("register finish without session: 401", resp.status === 401);
resp = await call(REG_FIN, { cookies: sessionCookies, body: { credential: cred } });
check("register finish with session enrolls (challenge survived the unauthed attempt)",
  resp.status === 200 && resp.content?.enrolled === true, JSON.stringify(resp.content));
check("registry persisted at PASSKEY_STATE, mode 600",
  fs.existsSync(passkeyState)
  && (fs.statSync(passkeyState).mode & 0o777) === 0o600
  && JSON.parse(fs.readFileSync(passkeyState, "utf8")).credentials[RP_ID].length === 1);

resp = await call(LOGIN_OPTS);
options = resp.content?.publicKey || {};
check("login options shape: rpId/uv/allowCredentials/enrolled",
  resp.status === 200 && resp.content?.enrolled === true
  && options.rpId === RP_ID && options.userVerification === "required"
  && JSON.stringify((options.allowCredentials || []).map((c) => c.id))
     === JSON.stringify([b64(authn.credentialId)]),
  JSON.stringify(resp.content));

const assertion = authn.get(options.challenge || "");
const storedSignCount = authn.signCount;
resp = await call(LOGIN_FIN, { body: { credential: assertion } });
check("passkey login (hub origin): 200", resp.status === 200, JSON.stringify(resp.content));
const [pkName, pkToken, pkAttrs] = cookieAttrs(resp.headers.get("set-cookie"));
check("passkey cookie identical attrs to passcode cookie",
  pkName === pcName && JSON.stringify(pkAttrs) === JSON.stringify(pcAttrs),
  `${JSON.stringify(pkAttrs)} vs ${JSON.stringify(pcAttrs)}`);
check("passkey-minted token verifies as ui session",
  Boolean(pkToken) && app.verifySession(pkToken));

resp = await call(LOGIN_FIN, { body: { credential: assertion } });
check("replay: 401 generic",
  resp.status === 401 && resp.content?.error === "unauthorized");

async function loginAttempt(over = {}) {
  const origin = over.origin || HUB_ORIGIN;
  const r = await call(LOGIN_OPTS, { origin });
  const challenge = r.content?.publicKey?.challenge || "";
  return call(LOGIN_FIN, { origin, body: { credential: authn.get(challenge, over) } });
}

resp = await call(LOGIN_OPTS, { origin: SUB_ORIGIN });
const subOptions = resp.content?.publicKey || {};
check("subdomain login options: own rp, not enrolled",
  resp.status === 200 && resp.content?.enrolled === false
  && subOptions.rpId === "bidipoqo.casuconsulto.click", JSON.stringify(resp.content));
resp = await loginAttempt({ origin: SUB_ORIGIN });
check("passkey login (subdomain origin, hub credential): 401", resp.status === 401);

resp = await loginAttempt({ signCount: storedSignCount });
check("signCount clone: 401", resp.status === 401);

resp = await loginAttempt({ origin: "https://evil.example" });
check("wrong origin: 401 generic",
  resp.status === 401 && resp.content?.error === "unauthorized");
resp = await loginAttempt({ flags: 0x01 });
check("missing uv: 401 generic",
  resp.status === 401 && resp.content?.error === "unauthorized");

resp = await call(LOGIN_OPTS);
const expChallenge = resp.content?.publicKey?.challenge || "";
if (passkey._challenges.has(expChallenge)) {
  passkey._challenges.get(expChallenge).expires = Date.now() / 1000 - 1;
}
resp = await call(LOGIN_FIN, { body: { credential: authn.get(expChallenge) } });
check("expired challenge: 401", resp.status === 401);

resp = await call(LOGIN_OPTS);
const loginChallenge = resp.content?.publicKey?.challenge || "";
resp = await call(REG_FIN, { cookies: sessionCookies,
  body: { credential: new Authenticator().create(loginChallenge) } });
check("login challenge at register finish: 401", resp.status === 401);

const authn2 = new Authenticator();
resp = await call(REG_OPTS, { cookies: sessionCookies, origin: SUB_ORIGIN });
const regChallenge = resp.content?.publicKey?.challenge || "";
resp = await call(REG_FIN, { cookies: sessionCookies, origin: SUB_ORIGIN,
  body: { credential: authn2.create(regChallenge, { origin: SUB_ORIGIN, fmt: "packed" }) } });
check("packed-self enrollment (subdomain origin): 200",
  resp.status === 200, JSON.stringify(resp.content));

fs.mkdirSync(path.dirname(passkeyState), { recursive: true });
fs.writeFileSync(passkeyState, "{not json");
resp = await call(LOGIN_OPTS);
check("corrupt registry: login options 503", resp.status === 503);
resp = await call(AUTH, { body: { passcode: PASSCODE } });
check("corrupt registry: passcode login still 200", resp.status === 200);
fs.unlinkSync(passkeyState);

passkey._resetForTests();
let limited = null;
for (let i = 0; i < 65; i++) {
  limited = await call(LOGIN_OPTS, { headers: { "x-forwarded-for": "203.0.113.9" } });
  if (limited.status === 429) break;
}
check("options rate damping: 429 after 60/min", limited.status === 429);

console.log(`${PASS} passed, ${FAIL} failed`);
process.exit(FAIL ? 1 : 0);
