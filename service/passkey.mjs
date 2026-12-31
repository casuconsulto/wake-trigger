// webauthn passkey verification + credential registry for bidipoqo.
// javascript port (bun, 2026-12-31) of service/passkey.py, itself
// vendor-adapted dec 17, 2026 from casu-mcp's webauthn.py. semantics
// unchanged: algorithms ES256 (-7), EdDSA (-8), RS256 (-257) only;
// attestation none + packed self only (x5c refused); clientData type,
// single-use 180s challenge bound to rp+purpose+surface, origin
// byte-exact against the allowlist, crossOrigin explicitly false;
// authenticatorData rpIdHash, UP+UV required, signCount clone check
// (synced passkeys reporting 0 stay usable); signature over
// authenticatorData || sha256(clientDataJSON); registry mode 600,
// atomic replace, corrupt file fails closed (RegistryError -> 503),
// never silently emptied. challenges in memory; options endpoints
// rate-damped per client. credential ids in allowCredentials are
// identifiers, not secrets.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const CHALLENGE_TTL = 180;
export const MAX_CREDENTIALS_PER_RP = 16;
export const ALGORITHMS = [-7, -8, -257]; // ES256, EdDSA, RS256
const B64URL_RE = /^[A-Za-z0-9_-]+$/;
const BASE_DIR = path.dirname(fileURLToPath(import.meta.url));

// clock is injectable for tests (seconds, like python time.time)
export let nowFn = () => Date.now() / 1000;
export function _setNowFn(fn) { nowFn = fn || (() => Date.now() / 1000); }

export class WebAuthnError extends Error {}
export class RegistryError extends Error {}

export const _challenges = new Map(); // challenge -> {rp_id,purpose,surface,context,expires}
const _optionsHits = new Map(); // ip -> [timestamps]

export function _resetForTests() {
  _challenges.clear();
  _optionsHits.clear();
}

export function optionsRateLimited(ip, perMin = 60) {
  const now = nowFn();
  let hits = (_optionsHits.get(ip) || []).filter((t) => now - t < 60);
  if (hits.length >= perMin) {
    _optionsHits.set(ip, hits);
    return true;
  }
  hits.push(now);
  _optionsHits.set(ip, hits);
  if (_optionsHits.size > 4096) {
    for (const [k, v] of _optionsHits) {
      if (!v.length || now - v[v.length - 1] >= 60) _optionsHits.delete(k);
    }
  }
  return false;
}

// --- base64url -------------------------------------------------------------

export function b64urlEncode(raw) {
  return Buffer.from(raw).toString("base64url");
}

export function b64urlDecode(value, what = "value") {
  if (typeof value !== "string" || !value || !B64URL_RE.test(value) || value.length > 65536) {
    throw new WebAuthnError(`${what} is not base64url`);
  }
  return Buffer.from(value, "base64url");
}

// --- minimal cbor ----------------------------------------------------------
// just enough for attestationObject + COSE keys: ints, bytes, text,
// lists, maps, tags (unwrapped), simple values, floats, indefinite
// lengths. depth/size capped; anything else is a refusal, not a guess.
// maps decode to JS Map (int keys preserved); callers normalize.

function cborSimple(arg) {
  if (arg === 20) return false;
  if (arg === 21) return true;
  if (arg === 22 || arg === 23) return null;
  throw new WebAuthnError("unsupported cbor simple value");
}

export function _cborDecode(data, offset = 0, depth = 0) {
  if (depth > 16 || offset >= data.length) throw new WebAuthnError("malformed cbor");
  const initial = data[offset];
  offset += 1;
  const major = initial >> 5, info = initial & 0x1f;
  let arg;
  if (info < 24) {
    arg = info;
  } else if (info === 24) {
    if (offset >= data.length) throw new WebAuthnError("malformed cbor");
    arg = data[offset];
    offset += 1;
    if (major === 7) return [cborSimple(arg), offset];
  } else if (info === 25 || info === 26 || info === 27) {
    const width = { 25: 2, 26: 4, 27: 8 }[info];
    if (offset + width > data.length) throw new WebAuthnError("malformed cbor");
    const raw = data.subarray(offset, offset + width);
    offset += width;
    if (major === 7) {
      const view = new DataView(raw.buffer, raw.byteOffset, width);
      const v = info === 25 ? view.getFloat16(0, false)
        : info === 26 ? view.getFloat32(0, false) : view.getFloat64(0, false);
      return [v, offset];
    }
    arg = Number(BigInt("0x" + raw.toString("hex")));
    if (!Number.isSafeInteger(arg)) throw new WebAuthnError("malformed cbor");
  } else if (info === 31) {
    arg = null; // indefinite length
  } else {
    throw new WebAuthnError("malformed cbor");
  }

  if (major === 0) {
    if (arg === null) throw new WebAuthnError("malformed cbor");
    return [arg, offset];
  }
  if (major === 1) {
    if (arg === null) throw new WebAuthnError("malformed cbor");
    return [-1 - arg, offset];
  }
  if (major === 2 || major === 3) {
    if (arg === null) {
      const chunks = [];
      for (;;) {
        if (offset >= data.length) throw new WebAuthnError("malformed cbor");
        if (data[offset] === 0xff) { offset += 1; break; }
        const [chunk, next] = _cborDecode(data, offset, depth + 1);
        offset = next;
        if (major === 2 ? !Buffer.isBuffer(chunk) : typeof chunk !== "string") {
          throw new WebAuthnError("malformed cbor");
        }
        chunks.push(chunk);
      }
      return [major === 2 ? Buffer.concat(chunks) : chunks.join(""), offset];
    }
    if (offset + arg > data.length) throw new WebAuthnError("malformed cbor");
    const raw = data.subarray(offset, offset + arg);
    offset += arg;
    if (major === 2) return [Buffer.from(raw), offset];
    try {
      return [new TextDecoder("utf-8", { fatal: true }).decode(raw), offset];
    } catch {
      throw new WebAuthnError("malformed cbor text");
    }
  }
  if (major === 4) {
    const items = [];
    if (arg === null) {
      for (;;) {
        if (offset >= data.length) throw new WebAuthnError("malformed cbor");
        if (data[offset] === 0xff) { offset += 1; break; }
        const [item, next] = _cborDecode(data, offset, depth + 1);
        offset = next;
        items.push(item);
        if (items.length > 256) throw new WebAuthnError("cbor too large");
      }
      return [items, offset];
    }
    if (arg > 256) throw new WebAuthnError("cbor too large");
    for (let i = 0; i < arg; i++) {
      const [item, next] = _cborDecode(data, offset, depth + 1);
      offset = next;
      items.push(item);
    }
    return [items, offset];
  }
  if (major === 5) {
    const mapping = new Map();
    let seen = 0;
    while (arg === null || seen < arg) {
      if (arg === null) {
        if (offset >= data.length) throw new WebAuthnError("malformed cbor");
        if (data[offset] === 0xff) { offset += 1; break; }
      }
      const [key, kNext] = _cborDecode(data, offset, depth + 1);
      offset = kNext;
      if (typeof key !== "number" && typeof key !== "string") {
        throw new WebAuthnError("unsupported cbor map key");
      }
      const [value, vNext] = _cborDecode(data, offset, depth + 1);
      offset = vNext;
      mapping.set(key, value);
      seen += 1;
      if (seen > 256) throw new WebAuthnError("cbor too large");
    }
    return [mapping, offset];
  }
  if (major === 6) {
    return _cborDecode(data, offset, depth + 1); // tag: unwrap
  }
  return [cborSimple(arg), offset];
}

export function cborDecode(data) {
  const [value, offset] = _cborDecode(data);
  if (offset !== data.length) throw new WebAuthnError("trailing bytes after cbor");
  return value;
}

// --- cose keys + signatures --------------------------------------------------

// p-256 curve check, mirroring cryptography's point validation
const P256_P = BigInt("0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff");
const P256_B = BigInt("0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b");
function onP256(x, y) {
  const xi = BigInt("0x" + x.toString("hex"));
  const yi = BigInt("0x" + y.toString("hex"));
  if (xi >= P256_P || yi >= P256_P) return false;
  const lhs = (yi * yi) % P256_P;
  const rhs = (((xi * xi) % P256_P) * xi - 3n * xi + P256_B) % P256_P;
  return lhs === ((rhs % P256_P) + P256_P) % P256_P;
}

function publicKeyFromCose(cose) {
  if (!(cose instanceof Map)) throw new WebAuthnError("credential public key is not a cose map");
  const kty = cose.get(1), alg = cose.get(3);
  if (!ALGORITHMS.includes(alg)) throw new WebAuthnError("unsupported credential algorithm");
  try {
    if (kty === 2 && alg === -7) { // EC2 / ES256
      if (cose.get(-1) !== 1) throw new WebAuthnError("es256 key is not p-256");
      const x = cose.get(-2), y = cose.get(-3);
      if (!Buffer.isBuffer(x) || x.length !== 32 || !Buffer.isBuffer(y) || y.length !== 32) {
        throw new WebAuthnError("es256 key coordinates malformed");
      }
      if (!onP256(x, y)) throw new WebAuthnError("es256 key point not on curve");
      const key = crypto.createPublicKey({
        key: { kty: "EC", crv: "P-256", x: b64urlEncode(x), y: b64urlEncode(y) },
        format: "jwk",
      });
      return [key, alg];
    }
    if (kty === 1 && alg === -8) { // OKP / EdDSA
      if (cose.get(-1) !== 6) throw new WebAuthnError("eddsa key is not ed25519");
      const x = cose.get(-2);
      if (!Buffer.isBuffer(x) || x.length !== 32) throw new WebAuthnError("ed25519 key malformed");
      const key = crypto.createPublicKey({
        key: { kty: "OKP", crv: "Ed25519", x: b64urlEncode(x) },
        format: "jwk",
      });
      return [key, alg];
    }
    if (kty === 3 && alg === -257) { // RSA / RS256
      const n = cose.get(-1), e = cose.get(-2);
      if (!Buffer.isBuffer(n) || n.length < 256 || n.length > 512
          || !Buffer.isBuffer(e) || e.length < 1 || e.length > 8) {
        throw new WebAuthnError("rsa key malformed");
      }
      const exponent = BigInt("0x" + e.toString("hex"));
      if (exponent < 3n || exponent % 2n === 0n) throw new WebAuthnError("rsa exponent malformed");
      const key = crypto.createPublicKey({
        key: { kty: "RSA", n: b64urlEncode(n), e: b64urlEncode(e) },
        format: "jwk",
      });
      return [key, alg];
    }
  } catch (err) {
    if (err instanceof WebAuthnError) throw err;
    throw new WebAuthnError("credential public key malformed");
  }
  throw new WebAuthnError("credential key type/algorithm mismatch");
}

function verifySignature(key, alg, signature, signed) {
  let ok = false;
  try {
    if (alg === -7) ok = crypto.verify("sha256", signed, { key, dsaEncoding: "der" }, signature);
    else if (alg === -8) ok = crypto.verify(null, signed, key, signature);
    else if (alg === -257) {
      ok = crypto.verify("sha256", signed,
        { key, padding: crypto.constants.RSA_PKCS1_PADDING }, signature);
    } else throw new WebAuthnError("unsupported credential algorithm");
  } catch (err) {
    if (err instanceof WebAuthnError) throw err;
    ok = false;
  }
  if (!ok) throw new WebAuthnError("signature verification failed");
}

// --- registry ----------------------------------------------------------------

function statePath() {
  return process.env.PASSKEY_STATE || path.join(BASE_DIR, "data", "passkeys.json");
}

function loadRegistry() {
  const file = statePath();
  if (!fs.existsSync(file)) return { version: 1, credentials: {} };
  let data;
  try {
    data = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    throw new RegistryError(`passkey registry unreadable: ${err.message}`);
  }
  if (!data || typeof data !== "object" || Array.isArray(data)
      || data.version !== 1 || !data.credentials
      || typeof data.credentials !== "object" || Array.isArray(data.credentials)) {
    throw new RegistryError("passkey registry malformed");
  }
  for (const [rpId, records] of Object.entries(data.credentials)) {
    if (typeof rpId !== "string" || !Array.isArray(records)
        || records.some((r) => !r || typeof r !== "object"
            || typeof r.credential_id !== "string"
            || typeof r.public_key_cose !== "string")) {
      throw new RegistryError("passkey registry malformed");
    }
  }
  return data;
}

function saveRegistry(data) {
  const file = statePath();
  const parent = path.dirname(path.resolve(file));
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  const tmp = path.join(parent, `.passkeys.json.tmp-${crypto.randomBytes(6).toString("hex")}`);
  // sorted keys, like python json.dump(sort_keys=True) + newline
  const sortDeep = (v) => {
    if (Array.isArray(v)) return v.map(sortDeep);
    if (v && typeof v === "object") {
      return Object.fromEntries(Object.keys(v).sort().map((k) => [k, sortDeep(v[k])]));
    }
    return v;
  };
  try {
    const fd = fs.openSync(tmp, "wx", 0o600);
    try {
      fs.writeSync(fd, JSON.stringify(sortDeep(data)) + "\n");
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(tmp, file);
    fs.chmodSync(file, 0o600);
  } catch (err) {
    try { fs.unlinkSync(tmp); } catch {}
    throw err;
  }
}

export function credentialsFor(rpId) {
  return [...(loadRegistry().credentials[rpId] || [])];
}

export function enrolledCount(rpId) {
  return credentialsFor(rpId).length;
}

// --- challenges --------------------------------------------------------------

function issueChallenge(rpId, purpose, surface, context) {
  const challenge = b64urlEncode(crypto.randomBytes(32));
  const now = nowFn();
  for (const [key, v] of _challenges) {
    if (v.expires <= now) _challenges.delete(key);
  }
  if (_challenges.size >= 1024) throw new WebAuthnError("too many pending passkey ceremonies");
  _challenges.set(challenge, {
    rp_id: rpId, purpose, surface, context: context || {}, expires: now + CHALLENGE_TTL,
  });
  return challenge;
}

function consumeChallenge(challenge, rpId, purpose, surface) {
  // single-use: popped on presentation, valid or not
  const entry = _challenges.get(challenge);
  _challenges.delete(challenge);
  if (!entry) throw new WebAuthnError("unknown or already-used challenge");
  if (entry.expires <= nowFn()) throw new WebAuthnError("challenge expired — start again");
  if (entry.rp_id !== rpId || entry.purpose !== purpose || entry.surface !== surface) {
    throw new WebAuthnError("challenge was issued for another ceremony");
  }
  return entry.context;
}

// --- options -------------------------------------------------------------------

export function creationOptions(rpId, rpName, surface, context = null) {
  const existing = credentialsFor(rpId);
  const challenge = issueChallenge(rpId, "enroll", surface, context);
  return {
    challenge,
    rp: { id: rpId, name: rpName },
    user: {
      // stable per-rp user handle; one user (oz) by design
      id: b64urlEncode(crypto.createHash("sha256").update("oz:" + rpId).digest().subarray(0, 16)),
      name: "oz",
      displayName: "oz",
    },
    pubKeyCredParams: ALGORITHMS.map((alg) => ({ type: "public-key", alg })),
    timeout: CHALLENGE_TTL * 1000,
    attestation: "none",
    excludeCredentials: existing.map((r) => ({ type: "public-key", id: r.credential_id })),
    authenticatorSelection: { residentKey: "preferred", userVerification: "required" },
  };
}

export function requestOptions(rpId, surface, context = null) {
  const existing = credentialsFor(rpId);
  const challenge = issueChallenge(rpId, "login", surface, context);
  const allow = existing.map((record) => {
    const entry = { type: "public-key", id: record.credential_id };
    if (Array.isArray(record.transports) && record.transports.length) {
      entry.transports = record.transports;
    }
    return entry;
  });
  return {
    challenge,
    rpId,
    timeout: CHALLENGE_TTL * 1000,
    userVerification: "required",
    allowCredentials: allow,
  };
}

// --- ceremony verification -----------------------------------------------------

function parseClientData(raw, expectedType, origins) {
  const allowed = typeof origins === "string" ? [origins] : origins;
  let data;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  } catch {
    throw new WebAuthnError("clientDataJSON is not json");
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new WebAuthnError("clientDataJSON is not an object");
  }
  if (data.type !== expectedType) throw new WebAuthnError("clientData type mismatch");
  if (!allowed.includes(data.origin)) throw new WebAuthnError("clientData origin mismatch");
  if (data.crossOrigin !== false) throw new WebAuthnError("cross-origin ceremony refused");
  if (typeof data.challenge !== "string" || !data.challenge) {
    throw new WebAuthnError("clientData challenge missing");
  }
  return data.challenge;
}

function parseAuthData(raw, rpId, requireAttested) {
  if (raw.length < 37) throw new WebAuthnError("authenticatorData too short");
  const rpHash = raw.subarray(0, 32), flags = raw[32];
  const want = crypto.createHash("sha256").update(rpId).digest();
  if (!crypto.timingSafeEqual(rpHash, want)) throw new WebAuthnError("rpIdHash mismatch");
  if (!(flags & 0x01)) throw new WebAuthnError("user presence not asserted");
  if (!(flags & 0x04)) throw new WebAuthnError("user verification required");
  const signCount = raw.readUInt32BE(33);
  let offset = 37;
  let credentialId = null, coseRaw = null;
  if (flags & 0x40) { // AT: attested credential data follows
    if (raw.length < offset + 18) throw new WebAuthnError("attested credential data truncated");
    offset += 16; // aaguid, not trusted or recorded
    const credLen = raw.readUInt16BE(offset);
    offset += 2;
    if (credLen === 0 || offset + credLen > raw.length) {
      throw new WebAuthnError("credential id truncated");
    }
    credentialId = raw.subarray(offset, offset + credLen);
    offset += credLen;
    const [cose, consumed] = _cborDecode(raw, offset);
    coseRaw = raw.subarray(offset, consumed);
    offset = consumed;
    publicKeyFromCose(cose); // validate now, refuse early
  } else if (requireAttested) {
    throw new WebAuthnError("attested credential data missing");
  }
  if (offset !== raw.length && !(flags & 0x80)) {
    throw new WebAuthnError("trailing bytes in authenticatorData");
  }
  return { flags, sign_count: signCount, credential_id: credentialId, cose_raw: coseRaw };
}

function credentialParts(credential) {
  if (!credential || typeof credential !== "object" || credential.type !== "public-key") {
    throw new WebAuthnError("credential must be a public-key credential");
  }
  const credId = credential.id;
  const rawId = "rawId" in credential ? credential.rawId : credId;
  if (typeof credId !== "string" || rawId !== credId) {
    throw new WebAuthnError("credential id mismatch");
  }
  b64urlDecode(credId, "credential id");
  if (!credential.response || typeof credential.response !== "object") {
    throw new WebAuthnError("credential response missing");
  }
  return [credId, credential.response];
}

export function finishEnrollment(rpId, origins, surface, credential) {
  const [credId, response] = credentialParts(credential);
  const clientData = b64urlDecode(response.clientDataJSON, "clientDataJSON");
  const challenge = parseClientData(clientData, "webauthn.create", origins);
  consumeChallenge(challenge, rpId, "enroll", surface);
  const attestation = cborDecode(b64urlDecode(response.attestationObject, "attestationObject"));
  if (!(attestation instanceof Map)) throw new WebAuthnError("attestationObject is not a map");
  const fmt = attestation.get("fmt");
  const attStmt = attestation.get("attStmt");
  const authData = attestation.get("authData");
  if (!(attStmt instanceof Map) || !Buffer.isBuffer(authData)) {
    throw new WebAuthnError("attestationObject malformed");
  }
  const parsed = parseAuthData(authData, rpId, true);
  if (b64urlEncode(parsed.credential_id) !== credId) {
    throw new WebAuthnError("credential id does not match attestation");
  }
  const [key, alg] = publicKeyFromCose(cborDecode(parsed.cose_raw));
  if (fmt === "none") {
    if (attStmt.size) throw new WebAuthnError("none attestation with a statement");
  } else if (fmt === "packed") {
    if (attStmt.has("x5c")) {
      throw new WebAuthnError(
        "packed attestation with certificate chain refused (self attestation only)");
    }
    if (attStmt.get("alg") !== alg) throw new WebAuthnError("packed attestation algorithm mismatch");
    const signature = attStmt.get("sig");
    if (!Buffer.isBuffer(signature)) throw new WebAuthnError("packed attestation signature missing");
    verifySignature(key, alg, signature,
      Buffer.concat([authData, crypto.createHash("sha256").update(clientData).digest()]));
  } else {
    throw new WebAuthnError(`unsupported attestation format ${JSON.stringify(fmt)}`);
  }
  let transports = response.transports;
  if (!Array.isArray(transports) || transports.length > 8
      || transports.some((t) => typeof t !== "string" || t.length > 32)) {
    transports = [];
  }
  const record = {
    credential_id: credId,
    public_key_cose: b64urlEncode(parsed.cose_raw),
    alg,
    sign_count: parsed.sign_count,
    transports,
    created_at: new Date(nowFn() * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"),
  };
  const registry = loadRegistry();
  const records = registry.credentials[rpId] ||= [];
  if (records.some((r) => r.credential_id === credId)) {
    throw new WebAuthnError("this passkey is already enrolled");
  }
  if (records.length >= MAX_CREDENTIALS_PER_RP) {
    throw new WebAuthnError("too many enrolled passkeys for this rp");
  }
  records.push(record);
  saveRegistry(registry);
  return record;
}

export function finishLogin(rpId, origins, surface, credential) {
  const [credId, response] = credentialParts(credential);
  const clientData = b64urlDecode(response.clientDataJSON, "clientDataJSON");
  const challenge = parseClientData(clientData, "webauthn.get", origins);
  const context = consumeChallenge(challenge, rpId, "login", surface);
  const authData = b64urlDecode(response.authenticatorData, "authenticatorData");
  const signature = b64urlDecode(response.signature, "signature");
  const parsed = parseAuthData(authData, rpId, false);
  const registry = loadRegistry();
  const records = registry.credentials[rpId] || [];
  const record = records.find((r) => r.credential_id === credId);
  if (!record) throw new WebAuthnError("passkey not enrolled for this surface");
  const [key, alg] = publicKeyFromCose(
    cborDecode(b64urlDecode(record.public_key_cose, "stored public key")));
  verifySignature(key, alg, signature,
    Buffer.concat([authData, crypto.createHash("sha256").update(clientData).digest()]));
  const storedCount = record.sign_count || 0;
  const presented = parsed.sign_count;
  if (storedCount && presented <= storedCount) {
    throw new WebAuthnError(
      "signCount did not advance — possible cloned authenticator, refused");
  }
  if (presented > storedCount) {
    record.sign_count = presented;
    saveRegistry(registry);
  }
  return [{ ...record }, context];
}
