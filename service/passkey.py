"""webauthn passkey verification + credential registry for bidipoqo.

provenance: vendor-adapted dec 17, 2026 from
casu-mcp/casu_mcp/webauthn.py (the proven shared verifier behind
deck phone auth / oauth consent / token minter, same day). kept
verbatim where possible; adaptations for this service:

- one surface: surface="bidipoqo", rp_id casuconsulto.click, exact
  origin allowlist https://casuconsulto.click (hub page) +
  https://bidipoqo.casuconsulto.click (submission page) — one rp
  covers both, and a passkey enrolled on either page signs in on
  both. finish_* therefore take an origin allowlist (tuple) instead
  of casu-mcp's single origin; clientData origin must byte-match
  one entry exactly.
- registry default path is data/passkeys.json beside this file
  (casu-mcp defaults to state/passkeys.json); PASSKEY_STATE
  overrides — production points it at the shared ec2 registry
  /home/ubuntu/passkeys/passkeys.json (see deploy.sh), partitioned
  by rp_id so bidipoqo credentials live alongside the other
  surfaces' without colliding.
- enrollment gating is the surface layer's job (app.py: an active
  ui session at both register steps; the passcode-minted session
  is the bootstrap trust root). login finish mints exactly what
  the passcode path mints — this module only verifies and
  remembers credentials, app.py owns sessions.
- the PASSKEY_JS browser helper is not vendored: the hub page
  carries its own inline ceremony js (deploy-page.sh copies that
  one file plus a fixed asset list, no new asset files).

verification, deliberately narrow (no attestation library;
``cryptography`` is the one added dependency, requirements.txt):

- algorithms ES256 (-7), EdDSA (-8), RS256 (-257) only.
- attestation ``none`` and packed *self* only. packed with an x5c
  chain is refused: no chain validation here, and none is needed
  when enrollment itself is session-gated — the session is the
  trust root, attestation would only prove authenticator model.
  creation options request ``attestation: "none"``; packed-self
  verification exists for authenticators that answer packed anyway.
- clientData: type must match the ceremony, challenge must be a
  live server-issued one (single-use, 180s, bound to rp + purpose
  + surface + caller context), origin byte-exact against the
  allowlist, ``crossOrigin`` explicitly false.
- authenticatorData: rpIdHash must be sha256(rp_id), UP and UV
  both required (a touch without user verification is not a
  login), signCount clone check (a presented count that does not
  advance past a nonzero stored count is refused; synced passkeys
  that always report 0 stay usable).
- signature over ``authenticatorData || sha256(clientDataJSON)``.
- registry: mode 600, atomic replace; a corrupt file fails closed
  (RegistryError -> 503 at the surface), never silently emptied.

challenges live in memory: minutes-lived, a restart dropping them
fails closed and the ceremony just restarts. credential ids in
login options (allowCredentials) are identifiers, not secrets —
the private key + UV still gate every assertion; listing them
keeps non-discoverable security keys usable alongside synced
passkeys. options endpoints are rate-damped per client
(options_rate_limited) so challenge spam cannot fill the
pending-ceremony store.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

CHALLENGE_TTL = 180
MAX_CREDENTIALS_PER_RP = 16
ALGORITHMS = (-7, -8, -257)  # ES256, EdDSA, RS256
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# clock is injectable for tests
now_fn = time.time

_lock = threading.Lock()
_challenges = {}  # challenge b64url -> {rp_id, purpose, surface, context, expires}
_options_hits = {}  # ip -> [timestamps], options-endpoint damping


class WebAuthnError(Exception):
    """verification refused; message is safe to show oz."""


class RegistryError(Exception):
    """registry unreadable/corrupt; surfaces answer 503, fail closed."""


def _reset_for_tests():
    with _lock:
        _challenges.clear()
        _options_hits.clear()


def options_rate_limited(ip, per_min=60):
    """Damping for options endpoints: without it, challenge spam
    fills the pending-ceremony store and legit logins refuse for
    a TTL."""
    now = now_fn()
    with _lock:
        hits = [t for t in _options_hits.get(ip, []) if now - t < 60]
        if len(hits) >= per_min:
            _options_hits[ip] = hits
            return True
        hits.append(now)
        _options_hits[ip] = hits
        if len(_options_hits) > 4096:
            for key in [k for k, v in _options_hits.items()
                        if not v or now - v[-1] >= 60]:
                del _options_hits[key]
    return False


# --- base64url -------------------------------------------------------------

def b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(value, what="value"):
    if not isinstance(value, str) or not value \
            or not _B64URL_RE.match(value) or len(value) > 65536:
        raise WebAuthnError("%s is not base64url" % what)
    try:
        return base64.urlsafe_b64decode(
            value + "=" * (-len(value) % 4))
    except Exception:
        raise WebAuthnError("%s is not base64url" % what)


# --- minimal cbor ----------------------------------------------------------
# just enough for attestationObject + COSE keys: ints, bytes, text,
# lists, maps, tags (unwrapped), simple values, floats, indefinite
# lengths. depth/size capped; anything else is a refusal, not a guess.

def _cbor_decode(data, offset=0, depth=0):
    if depth > 16 or offset >= len(data):
        raise WebAuthnError("malformed cbor")
    initial = data[offset]
    offset += 1
    major, info = initial >> 5, initial & 0x1F
    if info < 24:
        arg = info
    elif info == 24:
        if offset >= len(data):
            raise WebAuthnError("malformed cbor")
        arg = data[offset]
        offset += 1
        if major == 7:  # simple value, unassigned ones refused below
            return _cbor_simple(arg), offset
    elif info in (25, 26, 27):
        width = {25: 2, 26: 4, 27: 8}[info]
        if offset + width > len(data):
            raise WebAuthnError("malformed cbor")
        raw = data[offset:offset + width]
        offset += width
        if major == 7:
            fmt = {25: ">e", 26: ">f", 27: ">d"}[info]
            return struct.unpack(fmt, raw)[0], offset
        arg = int.from_bytes(raw, "big")
    elif info == 31:
        arg = None  # indefinite length
    else:
        raise WebAuthnError("malformed cbor")

    if major == 0:
        if arg is None:
            raise WebAuthnError("malformed cbor")
        return arg, offset
    if major == 1:
        if arg is None:
            raise WebAuthnError("malformed cbor")
        return -1 - arg, offset
    if major in (2, 3):
        if arg is None:
            chunks = []
            while True:
                if offset >= len(data):
                    raise WebAuthnError("malformed cbor")
                if data[offset] == 0xFF:
                    offset += 1
                    break
                chunk, offset = _cbor_decode(data, offset, depth + 1)
                if type(chunk) is not (bytes if major == 2 else str):
                    raise WebAuthnError("malformed cbor")
                chunks.append(chunk)
            return (b"".join(chunks) if major == 2
                    else "".join(chunks)), offset
        if offset + arg > len(data):
            raise WebAuthnError("malformed cbor")
        raw = data[offset:offset + arg]
        offset += arg
        if major == 2:
            return raw, offset
        try:
            return raw.decode("utf-8"), offset
        except UnicodeDecodeError:
            raise WebAuthnError("malformed cbor text")
    if major == 4:
        items = []
        if arg is None:
            while True:
                if offset >= len(data):
                    raise WebAuthnError("malformed cbor")
                if data[offset] == 0xFF:
                    offset += 1
                    break
                item, offset = _cbor_decode(data, offset, depth + 1)
                items.append(item)
                if len(items) > 256:
                    raise WebAuthnError("cbor too large")
            return items, offset
        if arg > 256:
            raise WebAuthnError("cbor too large")
        for _ in range(arg):
            item, offset = _cbor_decode(data, offset, depth + 1)
            items.append(item)
        return items, offset
    if major == 5:
        mapping = {}
        count = arg
        seen = 0
        while count is None or seen < count:
            if count is None:
                if offset >= len(data):
                    raise WebAuthnError("malformed cbor")
                if data[offset] == 0xFF:
                    offset += 1
                    break
            key, offset = _cbor_decode(data, offset, depth + 1)
            if not isinstance(key, (int, str)):
                raise WebAuthnError("unsupported cbor map key")
            value, offset = _cbor_decode(data, offset, depth + 1)
            mapping[key] = value
            seen += 1
            if seen > 256:
                raise WebAuthnError("cbor too large")
        return mapping, offset
    if major == 6:
        # tag: unwrap; the tagged value is what webauthn carries
        return _cbor_decode(data, offset, depth + 1)
    # major 7, info < 24
    return _cbor_simple(arg), offset


def _cbor_simple(arg):
    if arg == 20:
        return False
    if arg == 21:
        return True
    if arg in (22, 23):
        return None
    raise WebAuthnError("unsupported cbor simple value")


def cbor_decode(data):
    value, offset = _cbor_decode(data)
    if offset != len(data):
        raise WebAuthnError("trailing bytes after cbor")
    return value


# --- cose keys + signatures --------------------------------------------------

def _public_key_from_cose(cose):
    """(public_key, alg) from a decoded COSE_Key map, or refusal."""
    if not isinstance(cose, dict):
        raise WebAuthnError("credential public key is not a cose map")
    kty, alg = cose.get(1), cose.get(3)
    if alg not in ALGORITHMS:
        raise WebAuthnError("unsupported credential algorithm")
    if kty == 2 and alg == -7:  # EC2 / ES256
        if cose.get(-1) != 1:
            raise WebAuthnError("es256 key is not p-256")
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and len(x) == 32
                and isinstance(y, bytes) and len(y) == 32):
            raise WebAuthnError("es256 key coordinates malformed")
        try:
            key = ec.EllipticCurvePublicNumbers(
                int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                ec.SECP256R1()).public_key()
        except ValueError:
            raise WebAuthnError("es256 key point not on curve")
        return key, alg
    if kty == 1 and alg == -8:  # OKP / EdDSA
        if cose.get(-1) != 6:
            raise WebAuthnError("eddsa key is not ed25519")
        x = cose.get(-2)
        if not (isinstance(x, bytes) and len(x) == 32):
            raise WebAuthnError("ed25519 key malformed")
        return ed25519.Ed25519PublicKey.from_public_bytes(x), alg
    if kty == 3 and alg == -257:  # RSA / RS256
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and 256 <= len(n) <= 512
                and isinstance(e, bytes) and 1 <= len(e) <= 8):
            raise WebAuthnError("rsa key malformed")
        exponent = int.from_bytes(e, "big")
        if exponent < 3 or exponent % 2 == 0:
            raise WebAuthnError("rsa exponent malformed")
        key = rsa.RSAPublicNumbers(
            exponent, int.from_bytes(n, "big")).public_key()
        return key, alg
    raise WebAuthnError("credential key type/algorithm mismatch")


def _verify_signature(key, alg, signature, signed):
    try:
        if alg == -7:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif alg == -8:
            key.verify(signature, signed)
        elif alg == -257:
            key.verify(signature, signed, padding.PKCS1v15(),
                       hashes.SHA256())
        else:  # unreachable via _public_key_from_cose
            raise WebAuthnError("unsupported credential algorithm")
    except InvalidSignature:
        raise WebAuthnError("signature verification failed")


# --- registry ----------------------------------------------------------------

def _state_path():
    return os.environ.get(
        "PASSKEY_STATE",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "data", "passkeys.json"))


def _load_registry():
    path = _state_path()
    if not os.path.exists(path):
        return {"version": 1, "credentials": {}}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise RegistryError("passkey registry unreadable: %s" % exc)
    if not isinstance(data, dict) or data.get("version") != 1 \
            or not isinstance(data.get("credentials"), dict):
        raise RegistryError("passkey registry malformed")
    for rp_id, records in data["credentials"].items():
        if not isinstance(rp_id, str) or not isinstance(records, list) \
                or any(not isinstance(r, dict)
                       or not isinstance(r.get("credential_id"), str)
                       or not isinstance(r.get("public_key_cose"), str)
                       for r in records):
            raise RegistryError("passkey registry malformed")
    return data


def _save_registry(data):
    path = _state_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = os.path.join(parent, ".passkeys.json.tmp-%s"
                       % secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def credentials_for(rp_id):
    return list(_load_registry()["credentials"].get(rp_id, []))


def enrolled_count(rp_id):
    return len(credentials_for(rp_id))


# --- challenges --------------------------------------------------------------

def _issue_challenge(rp_id, purpose, surface, context):
    challenge = b64url_encode(secrets.token_bytes(32))
    now = now_fn()
    with _lock:
        for key in [k for k, v in _challenges.items()
                    if v["expires"] <= now]:
            del _challenges[key]
        if len(_challenges) >= 1024:
            raise WebAuthnError("too many pending passkey ceremonies")
        _challenges[challenge] = {
            "rp_id": rp_id, "purpose": purpose, "surface": surface,
            "context": context or {}, "expires": now + CHALLENGE_TTL,
        }
    return challenge


def _consume_challenge(challenge, rp_id, purpose, surface):
    """Single-use: popped on presentation, valid or not."""
    with _lock:
        entry = _challenges.pop(challenge, None)
    if entry is None:
        raise WebAuthnError("unknown or already-used challenge")
    if entry["expires"] <= now_fn():
        raise WebAuthnError("challenge expired — start again")
    if entry["rp_id"] != rp_id or entry["purpose"] != purpose \
            or entry["surface"] != surface:
        raise WebAuthnError("challenge was issued for another ceremony")
    return entry["context"]


# --- options -------------------------------------------------------------------

def creation_options(rp_id, rp_name, surface, context=None):
    """PublicKeyCredentialCreationOptions (json shape, b64url fields)
    for navigator.credentials.create. Caller has already gated on
    the passcode; the challenge binds rp/purpose/surface/context."""
    existing = credentials_for(rp_id)
    challenge = _issue_challenge(rp_id, "enroll", surface, context)
    return {
        "challenge": challenge,
        "rp": {"id": rp_id, "name": rp_name},
        "user": {
            # stable per-rp user handle; one user (oz) by design
            "id": b64url_encode(hashlib.sha256(
                ("oz:" + rp_id).encode()).digest()[:16]),
            "name": "oz",
            "displayName": "oz",
        },
        "pubKeyCredParams": [{"type": "public-key", "alg": alg}
                             for alg in ALGORITHMS],
        "timeout": CHALLENGE_TTL * 1000,
        "attestation": "none",
        "excludeCredentials": [
            {"type": "public-key", "id": r["credential_id"]}
            for r in existing],
        "authenticatorSelection": {
            "residentKey": "preferred",
            "userVerification": "required",
        },
    }


def request_options(rp_id, surface, context=None):
    """PublicKeyCredentialRequestOptions for credentials.get."""
    existing = credentials_for(rp_id)
    challenge = _issue_challenge(rp_id, "login", surface, context)
    allow = []
    for record in existing:
        entry = {"type": "public-key", "id": record["credential_id"]}
        transports = record.get("transports")
        if isinstance(transports, list) and transports:
            entry["transports"] = transports
        allow.append(entry)
    return {
        "challenge": challenge,
        "rpId": rp_id,
        "timeout": CHALLENGE_TTL * 1000,
        "userVerification": "required",
        "allowCredentials": allow,
    }


# --- ceremony verification -----------------------------------------------------

def _parse_client_data(raw, expected_type, origins):
    # origins: one exact origin string, or a tuple allowlist of them
    # (bidipoqo serves two pages under one rp). byte-exact either way.
    if isinstance(origins, str):
        origins = (origins,)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise WebAuthnError("clientDataJSON is not json")
    if not isinstance(data, dict):
        raise WebAuthnError("clientDataJSON is not an object")
    if data.get("type") != expected_type:
        raise WebAuthnError("clientData type mismatch")
    if data.get("origin") not in origins:
        raise WebAuthnError("clientData origin mismatch")
    if data.get("crossOrigin") is not False:
        raise WebAuthnError("cross-origin ceremony refused")
    challenge = data.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise WebAuthnError("clientData challenge missing")
    return challenge


def _parse_auth_data(raw, rp_id, require_attested):
    if len(raw) < 37:
        raise WebAuthnError("authenticatorData too short")
    rp_hash, flags = raw[:32], raw[32]
    if not hmac.compare_digest(
            rp_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("rpIdHash mismatch")
    if not flags & 0x01:
        raise WebAuthnError("user presence not asserted")
    if not flags & 0x04:
        raise WebAuthnError("user verification required")
    sign_count = int.from_bytes(raw[33:37], "big")
    offset = 37
    credential_id = None
    cose_raw = None
    if flags & 0x40:  # AT: attested credential data follows
        if len(raw) < offset + 18:
            raise WebAuthnError("attested credential data truncated")
        offset += 16  # aaguid, not trusted or recorded
        cred_len = int.from_bytes(raw[offset:offset + 2], "big")
        offset += 2
        if cred_len == 0 or offset + cred_len > len(raw):
            raise WebAuthnError("credential id truncated")
        credential_id = raw[offset:offset + cred_len]
        offset += cred_len
        cose, consumed = _cbor_decode(raw, offset)
        cose_raw = raw[offset:consumed]
        offset = consumed
        _public_key_from_cose(cose)  # validate now, refuse early
    elif require_attested:
        raise WebAuthnError("attested credential data missing")
    if offset != len(raw) and not flags & 0x80:
        raise WebAuthnError("trailing bytes in authenticatorData")
    return {
        "flags": flags, "sign_count": sign_count,
        "credential_id": credential_id, "cose_raw": cose_raw,
    }


def _credential_parts(credential):
    if not isinstance(credential, dict) \
            or credential.get("type") != "public-key":
        raise WebAuthnError("credential must be a public-key credential")
    cred_id = credential.get("id")
    raw_id = credential.get("rawId", cred_id)
    if not isinstance(cred_id, str) or raw_id != cred_id:
        raise WebAuthnError("credential id mismatch")
    b64url_decode(cred_id, "credential id")
    response = credential.get("response")
    if not isinstance(response, dict):
        raise WebAuthnError("credential response missing")
    return cred_id, response


def finish_enrollment(rp_id, origins, surface, credential):
    """Verify an attestation and persist the credential. Returns
    the stored record. Raises WebAuthnError / RegistryError."""
    cred_id, response = _credential_parts(credential)
    client_data = b64url_decode(response.get("clientDataJSON"),
                                "clientDataJSON")
    challenge = _parse_client_data(client_data, "webauthn.create", origins)
    _consume_challenge(challenge, rp_id, "enroll", surface)
    attestation = cbor_decode(b64url_decode(
        response.get("attestationObject"), "attestationObject"))
    if not isinstance(attestation, dict):
        raise WebAuthnError("attestationObject is not a map")
    fmt = attestation.get("fmt")
    att_stmt = attestation.get("attStmt")
    auth_data = attestation.get("authData")
    if not isinstance(att_stmt, dict) or not isinstance(auth_data, bytes):
        raise WebAuthnError("attestationObject malformed")
    parsed = _parse_auth_data(auth_data, rp_id, require_attested=True)
    if b64url_encode(parsed["credential_id"]) != cred_id:
        raise WebAuthnError("credential id does not match attestation")
    cose = cbor_decode(parsed["cose_raw"])
    key, alg = _public_key_from_cose(cose)
    if fmt == "none":
        if att_stmt:
            raise WebAuthnError("none attestation with a statement")
    elif fmt == "packed":
        if "x5c" in att_stmt:
            raise WebAuthnError(
                "packed attestation with certificate chain refused "
                "(self attestation only)")
        if att_stmt.get("alg") != alg:
            raise WebAuthnError("packed attestation algorithm mismatch")
        signature = att_stmt.get("sig")
        if not isinstance(signature, bytes):
            raise WebAuthnError("packed attestation signature missing")
        _verify_signature(key, alg, signature,
                          auth_data + hashlib.sha256(client_data).digest())
    else:
        raise WebAuthnError("unsupported attestation format %r" % (fmt,))
    transports = response.get("transports")
    if not isinstance(transports, list) or len(transports) > 8 \
            or any(not isinstance(t, str) or len(t) > 32
                   for t in transports):
        transports = []
    record = {
        "credential_id": cred_id,
        "public_key_cose": b64url_encode(parsed["cose_raw"]),
        "alg": alg,
        "sign_count": parsed["sign_count"],
        "transports": transports,
        "created_at": datetime.fromtimestamp(
            now_fn(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with _lock:
        registry = _load_registry()
        records = registry["credentials"].setdefault(rp_id, [])
        if any(r["credential_id"] == cred_id for r in records):
            raise WebAuthnError("this passkey is already enrolled")
        if len(records) >= MAX_CREDENTIALS_PER_RP:
            raise WebAuthnError("too many enrolled passkeys for this rp")
        records.append(record)
        _save_registry(registry)
    return record


def finish_login(rp_id, origins, surface, credential):
    """Verify an assertion against the registry. Returns
    (record, context) where context is what the surface bound into
    the challenge at options time. Updates the stored signCount."""
    cred_id, response = _credential_parts(credential)
    client_data = b64url_decode(response.get("clientDataJSON"),
                                "clientDataJSON")
    challenge = _parse_client_data(client_data, "webauthn.get", origins)
    context = _consume_challenge(challenge, rp_id, "login", surface)
    auth_data = b64url_decode(response.get("authenticatorData"),
                              "authenticatorData")
    signature = b64url_decode(response.get("signature"), "signature")
    parsed = _parse_auth_data(auth_data, rp_id, require_attested=False)
    with _lock:
        registry = _load_registry()
        records = registry["credentials"].get(rp_id, [])
        record = next((r for r in records
                       if r["credential_id"] == cred_id), None)
        if record is None:
            raise WebAuthnError("passkey not enrolled for this surface")
        cose = cbor_decode(b64url_decode(record["public_key_cose"],
                                         "stored public key"))
        key, alg = _public_key_from_cose(cose)
        _verify_signature(key, alg, signature,
                          auth_data + hashlib.sha256(client_data).digest())
        stored_count = record.get("sign_count") or 0
        presented = parsed["sign_count"]
        if stored_count and presented <= stored_count:
            raise WebAuthnError(
                "signCount did not advance — possible cloned "
                "authenticator, refused")
        if presented > stored_count:
            record["sign_count"] = presented
            _save_registry(registry)
        return dict(record), context
