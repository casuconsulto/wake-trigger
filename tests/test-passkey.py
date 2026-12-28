#!/usr/bin/env python3
"""tests for bidipoqo passkey sign-in + enrollment (dec 17, 2026).

spec: tests/spec/bidipoqo-passkey.ptest (feature capture; this file
is its translation, one check() per case, wake-trigger style).

run: <python with cryptography>=42> tests/test-passkey.py
  e.g. ~/workspace/casu-mcp/.venv/bin/python tests/test-passkey.py
(cryptography is a service requirement now — service/requirements.txt
— but is not in the vm system python, same as fastapi; fastapi is
stubbed here exactly as in test-service.py and the endpoint
coroutines are called directly with fake requests.)

a software authenticator (es256 keypair, hand-crafted
clientData/authData/attestation, adapted from
casu-mcp/tests/test_webauthn.py) drives the real endpoints:
enrollment gated by the ui session at both steps, login mints the
identical cookie the passcode mints, wrong origin / missing uv /
replay / signCount clone / expired challenge refused with a generic
401, corrupt registry 503 fail-closed, passcode fallback intact.
all state (sqlite + passkey registry) is in a temp dir.
"""
import asyncio
import base64
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import types

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:
    print("cryptography>=42 required (service/requirements.txt); "
          "run with a python that has it, e.g. "
          "~/workspace/casu-mcp/.venv/bin/python")
    sys.exit(2)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE_DIR = os.path.join(ROOT, "service")
APP_PY = os.path.join(SERVICE_DIR, "app.py")
RP_ID = "casuconsulto.click"
HUB_ORIGIN = "https://casuconsulto.click"
SUB_ORIGIN = "https://bidipoqo.casuconsulto.click"
PASSCODE = "4242"

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    """record one named assertion; main exits non-zero if any failed."""
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS: %s" % name)
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, detail))


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# --- minimal cbor encoder (test-side mirror of passkey.py's decoder) ---------

def cbor(value):
    if value is None:
        return b"\xf6"
    if value is True:
        return b"\xf5"
    if value is False:
        return b"\xf4"
    if isinstance(value, int):
        return _cbor_head(0, value) if value >= 0 else _cbor_head(1, -1 - value)
    if isinstance(value, bytes):
        return _cbor_head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return _cbor_head(3, len(raw)) + raw
    if isinstance(value, list):
        return _cbor_head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return _cbor_head(5, len(value)) + b"".join(
            cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(value)


def _cbor_head(major, arg):
    if arg < 24:
        return bytes([(major << 5) | arg])
    if arg < 256:
        return bytes([(major << 5) | 24, arg])
    if arg < 65536:
        return bytes([(major << 5) | 25]) + arg.to_bytes(2, "big")
    return bytes([(major << 5) | 26]) + arg.to_bytes(4, "big")


# --- software authenticator (es256; adapted from casu-mcp tests) ---------------

class Authenticator:
    def __init__(self):
        self.credential_id = os.urandom(32)
        self.sign_count = 0
        self.key = ec.generate_private_key(ec.SECP256R1())

    def cose_key(self):
        nums = self.key.public_key().public_numbers()
        return cbor({1: 2, 3: -7, -1: 1,
                     -2: nums.x.to_bytes(32, "big"),
                     -3: nums.y.to_bytes(32, "big")})

    def _sign(self, data):
        return self.key.sign(data, ec.ECDSA(hashes.SHA256()))

    def _client_data(self, kind, challenge, origin):
        return json.dumps({
            "type": kind, "challenge": challenge, "origin": origin,
            "crossOrigin": False,
        }, separators=(",", ":")).encode()

    def _auth_data(self, rp_id, flags, sign_count, attested=False):
        data = hashlib.sha256(rp_id.encode()).digest()
        data += bytes([flags]) + sign_count.to_bytes(4, "big")
        if attested:
            data += b"\x00" * 16
            data += len(self.credential_id).to_bytes(2, "big")
            data += self.credential_id + self.cose_key()
        return data

    def create(self, challenge, origin=HUB_ORIGIN, fmt="none",
               flags=0x01 | 0x04 | 0x40):
        client_data = self._client_data("webauthn.create", challenge, origin)
        auth_data = self._auth_data(origin.removeprefix("https://"), flags, 0, attested=True)
        if fmt == "packed":
            att_stmt = {"alg": -7, "sig": self._sign(
                auth_data + hashlib.sha256(client_data).digest())}
        else:
            att_stmt = {}
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "attestationObject": b64(cbor({
                    "fmt": fmt, "attStmt": att_stmt,
                    "authData": auth_data})),
                "transports": ["internal"],
            },
        }

    def get(self, challenge, origin=HUB_ORIGIN, flags=0x01 | 0x04,
            sign_count=None):
        if sign_count is None:
            self.sign_count += 1
            sign_count = self.sign_count
        client_data = self._client_data("webauthn.get", challenge, origin)
        auth_data = self._auth_data(origin.removeprefix("https://"), flags, sign_count)
        signature = self._sign(
            auth_data + hashlib.sha256(client_data).digest())
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "authenticatorData": b64(auth_data),
                "signature": b64(signature),
            },
        }


# --- fastapi stubs + fake request (same shape as test-service.py) --------------

class FakeJSONResponse:
    def __init__(self, status_code=200, content=None):
        self.status_code = status_code
        self.content = content
        self.headers = {}


class FakeStreamingResponse:
    def __init__(self, content=None, media_type=None, headers=None):
        self.status_code = 200
        self.body_iterator = content
        self.media_type = media_type
        self.headers = headers or {}


class FakeFastAPI:
    def __init__(self, **kwargs):
        pass

    def add_middleware(self, *args, **kwargs):
        pass

    def _route(self, *args, **kwargs):
        def deco(fn):
            return fn
        return deco

    get = post = api_route = middleware = on_event = _route


def install_stubs():
    fastapi = types.ModuleType("fastapi")
    fastapi.FastAPI = FakeFastAPI
    fastapi.Request = object
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = FakeJSONResponse
    responses.StreamingResponse = FakeStreamingResponse
    starlette = types.ModuleType("starlette")
    cors = types.ModuleType("starlette.middleware.cors")
    cors.CORSMiddleware = object
    middleware = types.ModuleType("starlette.middleware")
    sys.modules.update({
        "fastapi": fastapi,
        "fastapi.responses": responses,
        "starlette": starlette,
        "starlette.middleware": middleware,
        "starlette.middleware.cors": cors,
    })


class FakeRequest:
    """headers/cookies/query/body + url.scheme + client, as app reads them."""

    def __init__(self, headers=None, cookies=None, body=None):
        self.headers = {"x-forwarded-proto": "https"}
        self.headers.update({k.lower(): v for k, v in (headers or {}).items()})
        self.cookies = cookies or {}
        self.method = "POST"
        self.query_params = {}
        self.url = types.SimpleNamespace(scheme="https")
        self.client = None
        self._body = json.dumps(body).encode() if body is not None else b""

    async def body(self):
        return self._body


def load_app(data_dir, passkey_state):
    os.environ["BIDIPOQO_DATA_DIR"] = data_dir
    os.environ["PASSKEY_STATE"] = passkey_state
    os.environ["BIDIPOQO_UI_PASSCODE_HASH"] = hashlib.sha256(
        PASSCODE.encode()).hexdigest()
    os.environ["BIDIPOQO_UI_SECRET"] = "test-ui-secret"
    os.environ["BIDIPOQO_BRIDGE_TOKEN"] = "test-bridge-token"
    os.environ["BIDIPOQO_SUBMIT_TOKEN"] = "test-machine-token"
    install_stubs()
    if SERVICE_DIR not in sys.path:
        sys.path.insert(0, SERVICE_DIR)
    spec = importlib.util.spec_from_file_location("bidipoqo_service_app_pk",
                                                  APP_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cookie_attrs(set_cookie):
    """Set-Cookie -> (name, value, {attr: value-or-True})."""
    parts = [p.strip() for p in set_cookie.split(";")]
    name, _, value = parts[0].partition("=")
    attrs = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        attrs[key] = val if val else True
    return name, value, attrs


def main():
    with tempfile.TemporaryDirectory() as data_dir:
        passkey_state = os.path.join(data_dir, "passkeys", "passkeys.json")
        app = load_app(data_dir, passkey_state)

        def call(fn_name, cookies=None, body=None, headers=None,
                 origin=HUB_ORIGIN):
            fn = getattr(app, fn_name, None)
            if fn is None:
                return None
            # per-host rp (dec 24): passkey endpoints key rp off the
            # Origin header, as a browser sends it on POST.
            merged = {"origin": origin}
            merged.update(headers or {})
            req = FakeRequest(headers=merged, cookies=cookies,
                              body=body if body is not None else {})
            return asyncio.run(fn(req))

        def status_of(resp):
            return resp.status_code if resp is not None else None

        # passcode fallback first: wrong 401, right 200 + cookie.
        # (also mints the session enrollment is gated by.)
        resp = call("auth", body={"passcode": "0000"})
        check("wrong passcode: 401", status_of(resp) == 401,
              repr(getattr(resp, "content", resp)))
        resp = call("auth", body={"passcode": PASSCODE})
        check("passcode login still works: 200",
              status_of(resp) == 200, repr(getattr(resp, "content", resp)))
        pc_name, pc_token, pc_attrs = cookie_attrs(
            resp.headers.get("Set-Cookie", "="))
        check("passcode cookie shape",
              pc_name == "bidipoqo_session"
              and pc_attrs.get("Path") == "/bidipoqo"
              and pc_attrs.get("Max-Age") == "86400"
              and pc_attrs.get("HttpOnly") is True
              and pc_attrs.get("SameSite") == "Strict"
              and pc_attrs.get("Secure") is True,
              repr(pc_attrs))
        session_cookies = {"bidipoqo_session": pc_token}

        authn = Authenticator()

        # enrollment gated at BOTH steps
        resp = call("passkey_register_options")
        check("register options without session: 401",
              status_of(resp) == 401, repr(getattr(resp, "content", resp)))
        resp = call("passkey_register_options", cookies=session_cookies)
        check("register options with session: 200",
              status_of(resp) == 200, repr(getattr(resp, "content", resp)))
        options = (resp.content or {}).get("publicKey", {}) if resp else {}
        check("register options shape: rp/uv/resident/attestation/challenge",
              options.get("rp", {}).get("id") == RP_ID
              and options.get("attestation") == "none"
              and options.get("authenticatorSelection", {}).get(
                  "userVerification") == "required"
              and options.get("authenticatorSelection", {}).get(
                  "residentKey") == "preferred"
              and bool(options.get("challenge")),
              repr(options))
        cred = authn.create(options.get("challenge", ""))
        resp = call("passkey_register_finish", body={"credential": cred})
        check("register finish without session: 401",
              status_of(resp) == 401, repr(getattr(resp, "content", resp)))
        resp = call("passkey_register_finish", cookies=session_cookies,
                    body={"credential": cred})
        check("register finish with session enrolls (challenge survived "
              "the unauthed attempt)",
              status_of(resp) == 200
              and (resp.content or {}).get("enrolled") is True,
              repr(getattr(resp, "content", resp)))
        check("registry persisted at PASSKEY_STATE, mode 600",
              os.path.isfile(passkey_state)
              and (os.stat(passkey_state).st_mode & 0o777) == 0o600
              and len(json.load(open(passkey_state))["credentials"]
                      [RP_ID]) == 1)

        # login options shape
        resp = call("passkey_login_options")
        options = (resp.content or {}).get("publicKey", {}) if resp else {}
        check("login options shape: rpId/uv/allowCredentials/enrolled",
              status_of(resp) == 200
              and (resp.content or {}).get("enrolled") is True
              and options.get("rpId") == RP_ID
              and options.get("userVerification") == "required"
              and [c.get("id") for c in options.get(
                  "allowCredentials", [])] == [b64(authn.credential_id)],
              repr(getattr(resp, "content", resp)))

        # login mints the identical cookie the passcode mints
        assertion = authn.get(options.get("challenge", ""))
        stored_sign_count = authn.sign_count
        resp = call("passkey_login_finish", body={"credential": assertion})
        check("passkey login (hub origin): 200",
              status_of(resp) == 200, repr(getattr(resp, "content", resp)))
        pk_name, pk_token, pk_attrs = cookie_attrs(
            resp.headers.get("Set-Cookie", "=") if resp else "=")
        check("passkey cookie identical attrs to passcode cookie",
              pk_name == pc_name and pk_attrs == pc_attrs,
              "%r vs %r" % (pk_attrs, pc_attrs))
        check("passkey-minted token verifies as ui session",
              bool(pk_token) and app.verify_session(pk_token))

        # replay of the identical assertion refused
        resp = call("passkey_login_finish", body={"credential": assertion})
        check("replay: 401 generic",
              status_of(resp) == 401
              and (resp.content or {}).get("error") == "unauthorized",
              repr(getattr(resp, "content", resp)))

        def login_attempt(**over):
            origin = over.get("origin", HUB_ORIGIN)
            r = call("passkey_login_options", origin=origin)
            challenge = ((r.content or {}).get("publicKey", {})
                         .get("challenge", "")) if r else ""
            return call("passkey_login_finish", origin=origin,
                        body={"credential": authn.get(challenge, **over)})

        # per-host rp (dec 24): hub credential does not exist under
        # the subdomain rp; subdomain login options say not enrolled
        # and the hub assertion refuses there. enroll per host used.
        resp = call("passkey_login_options", origin=SUB_ORIGIN)
        sub_options = (resp.content or {}).get("publicKey", {}) if resp else {}
        check("subdomain login options: own rp, not enrolled",
              status_of(resp) == 200
              and (resp.content or {}).get("enrolled") is False
              and sub_options.get("rpId") == "bidipoqo.casuconsulto.click",
              repr(getattr(resp, "content", resp)))
        resp = login_attempt(origin=SUB_ORIGIN)
        check("passkey login (subdomain origin, hub credential): 401",
              status_of(resp) == 401, repr(getattr(resp, "content", resp)))

        # signCount clone: the last successful login stored
        # authn.sign_count; presenting it again on a fresh
        # challenge refuses (checked before the failing attempts
        # below, which advance the authenticator counter without
        # storing anything)
        resp = login_attempt(sign_count=stored_sign_count)
        check("signCount clone: 401", status_of(resp) == 401,
              repr(getattr(resp, "content", resp)))

        # wrong origin / missing uv: generic 401, no detail leak
        resp = login_attempt(origin="https://evil.example")
        check("wrong origin: 401 generic",
              status_of(resp) == 401
              and (resp.content or {}).get("error") == "unauthorized",
              repr(getattr(resp, "content", resp)))
        resp = login_attempt(flags=0x01)
        check("missing uv: 401 generic",
              status_of(resp) == 401
              and (resp.content or {}).get("error") == "unauthorized",
              repr(getattr(resp, "content", resp)))

        # expired challenge refused (age it past the 180s ttl)
        try:
            import passkey as passkey_mod
        except ImportError:
            passkey_mod = None
        resp = call("passkey_login_options")
        challenge = ((resp.content or {}).get("publicKey", {})
                     .get("challenge", "")) if resp else ""
        if passkey_mod is not None and challenge in passkey_mod._challenges:
            passkey_mod._challenges[challenge]["expires"] = time.time() - 1
        resp = call("passkey_login_finish",
                    body={"credential": authn.get(challenge)})
        check("expired challenge: 401", status_of(resp) == 401,
              repr(getattr(resp, "content", resp)))

        # login challenge cannot enroll (purpose binding), even authed
        resp = call("passkey_login_options")
        challenge = ((resp.content or {}).get("publicKey", {})
                     .get("challenge", "")) if resp else ""
        resp = call("passkey_register_finish", cookies=session_cookies,
                    body={"credential": Authenticator().create(challenge)})
        check("login challenge at register finish: 401",
              status_of(resp) == 401, repr(getattr(resp, "content", resp)))

        # packed self-attestation enrolls a second authenticator
        authn2 = Authenticator()
        resp = call("passkey_register_options", cookies=session_cookies,
                    origin=SUB_ORIGIN)
        challenge = ((resp.content or {}).get("publicKey", {})
                     .get("challenge", "")) if resp else ""
        resp = call("passkey_register_finish", cookies=session_cookies,
                    origin=SUB_ORIGIN,
                    body={"credential": authn2.create(
                        challenge, origin=SUB_ORIGIN, fmt="packed")})
        check("packed-self enrollment (subdomain origin): 200",
              status_of(resp) == 200, repr(getattr(resp, "content", resp)))

        # corrupt registry fails closed 503; passcode unaffected
        os.makedirs(os.path.dirname(passkey_state), exist_ok=True)
        with open(passkey_state, "w") as f:
            f.write("{not json")
        resp = call("passkey_login_options")
        check("corrupt registry: login options 503",
              status_of(resp) == 503, repr(getattr(resp, "content", resp)))
        resp = call("auth", body={"passcode": PASSCODE})
        check("corrupt registry: passcode login still 200",
              status_of(resp) == 200, repr(getattr(resp, "content", resp)))
        if os.path.exists(passkey_state):
            os.unlink(passkey_state)

        # options rate damping: >60/min from one client -> 429
        # (distinct forwarded ip so earlier checks don't count)
        if passkey_mod is not None:
            passkey_mod._reset_for_tests()
        limited = None
        for _ in range(65):
            limited = call("passkey_login_options",
                           headers={"x-forwarded-for": "203.0.113.9"})
            if status_of(limited) == 429:
                break
        check("options rate damping: 429 after 60/min",
              status_of(limited) == 429,
              repr(getattr(limited, "content", limited)))

    print("%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
