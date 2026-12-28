#!/usr/bin/env python3
"""wake-trigger harness — verifier / extractor + publisher signer.

python3 stdlib only. ed25519 sign/verify shells out to openssl.
curl downloads the payload. no pip installs, no cryptography module.

usage:
  harness.py sign --type freeform --manifest manifest.json \
    --payload-url https://test.casuconsulto.click/payload/<id>.json
  harness.py verify --event ~/hooks/spool/<handler>/in/<id>.json

verify order is the security model, do not reorder:
  1. host check first — payload_url host must be the configured
     trusted domain (default casuconsulto.click) or end with
     .<trusted domain> (suffix check, not contains). reject before
     any download.
  2. download the payload with curl. reject bodies over
     MAX_PAYLOAD_BYTES (100000) raw bytes.
  3. verify the ed25519 signature over canonical json of
     {id, type, timestamp, expires_at, manifest, payload_url}.
  4. check id / timestamp / expiry / replay (seen-ids list), that
     the manifest inputs/outputs are lists, that manifest.origin,
     when present, is a well-formed origin string (see valid_origin),
     and that manifest.chain, when present, is well-formed chain
     linkage (see valid_chain).
  5. print verified {id, type, manifest, payload, payload_url} on stdout.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

JOB_TYPES = {"freeform", "deploy-wordspace"}
DEFAULT_TRUSTED_DOMAIN = "casuconsulto.click"
TRUSTED_DOMAIN_ENV = "WAKE_TRUSTED_DOMAIN"
TRUSTED_DOMAIN_CONFIG = "~/.config/wake-trigger/config.json"
MAX_FUTURE_SKEW_SECONDS = 600
DEFAULT_TTL_SECONDS = 3600
MAX_PAYLOAD_BYTES = 100000
# manifest.origin: who/what submitted the job, declared by the
# submitter (dec 11, 2026 — jobs couldn't be attributed from the spool
# alone). self-reported, for tracking/debugging, NOT an auth signal:
# anyone who can submit can claim any origin. optional; absent reads
# as "unknown". the charset/length cap keeps it a label, not a payload.
ORIGIN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def valid_origin(value):
    """true iff value is a well-formed manifest.origin string.

    1-64 chars of letters, digits, dash, underscore, dot -- a short
    submitter label like "hardchats" or "bidipoqo-page". the same rule
    is enforced at every acceptance point (api submit, connector
    --origin, sign, verify) so a malformed origin is rejected where it
    is declared, not silently mangled.
    """
    return isinstance(value, str) and bool(ORIGIN_RE.match(value))


# manifest.chain: multi-turn linkage (dec 11, 2026 -- chaining is a
# bidipoqo service feature, not a consumer convention). every turn of
# a chain carries the same chain id (the original job's id, so the
# consumer polls one handle), its turn number, the previous turn's job
# id, and the chain policy resolved at creation (turn cap + total
# deadline). signed with the manifest, so linkage cannot be rewritten
# after signing. optional: a job without it is a legacy single-turn
# job and reads as turn 1 of a chain named by its own id.
CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CHAIN_KEYS = {"id", "turn", "parent_id", "turn_cap", "started_at", "deadline_at"}


def valid_chain(value):
    """true iff value is a well-formed manifest.chain object.

    required: id (the original job id) and turn (int >= 1). optional:
    parent_id (previous turn's job id, null on turn 1), turn_cap
    (int >= 1), started_at / deadline_at (iso 8601). unknown keys are
    rejected: chain is linkage metadata, not a payload channel. the
    same rule is enforced at sign and verify, and mirrored where the
    service/connector stamp chain into a manifest.
    """
    if not isinstance(value, dict) or not set(value) <= CHAIN_KEYS:
        return False
    if not isinstance(value.get("id"), str) or not CHAIN_ID_RE.match(value["id"]):
        return False
    turn = value.get("turn")
    if not isinstance(turn, int) or isinstance(turn, bool) or not 1 <= turn <= 1000:
        return False
    parent = value.get("parent_id")
    if parent is not None and not (isinstance(parent, str) and CHAIN_ID_RE.match(parent)):
        return False
    cap = value.get("turn_cap")
    if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool)
                            or not 1 <= cap <= 1000):
        return False
    for field in ("started_at", "deadline_at"):
        stamp = value.get(field)
        if stamp is not None:
            if not isinstance(stamp, str):
                return False
            try:
                parse_time(stamp)
            except Exception:
                return False
    return True


def eprint(*args):
    print(*args, file=sys.stderr)


def now_utc():
    return datetime.now(timezone.utc)


def fmt_time(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s):
    # iso 8601 utc, e.g. 2026-12-08T03:50:00Z
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def canonical_json(obj):
    """canonical bytes the signature covers: sorted keys, tight separators, utf-8.

    signer and verifier must produce byte-identical output or every
    signature fails, so this is the single definition both sides use
    (service/app.py mirrors it). changing it invalidates all events
    signed under the old form.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def repo_root():
    # harness/harness.py -> repo root is the parent of harness/
    """repo root derived from this file's location, so key defaults work from any cwd."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_private_key():
    """default publisher private key path (keys/publisher-private.pem, never committed)."""
    return os.path.join(repo_root(), "keys", "publisher-private.pem")


def default_public_key():
    """default publisher public key path (keys/publisher-public.pem, committed)."""
    return os.path.join(repo_root(), "keys", "publisher-public.pem")


def default_state_dir():
    """replay state dir: seen-ids lives here, append-only, one id per line."""
    return os.path.expanduser("~/hooks/state/wake-trigger")


def default_out_dir():
    """default spool-in dir: where sign drops events for the hook to claim."""
    return os.path.expanduser("~/hooks/spool/bidipoqo/in")


def normalize_domain(value):
    """lowercase, strip scheme, path, userinfo, port, leading/trailing dots.

    "https://Example.COM./payload" -> "example.com",
    ".casuconsulto.click" -> "casuconsulto.click", "" -> "".
    """
    if value is None:
        return ""
    v = str(value).strip().lower()
    if not v:
        return ""
    if "://" in v:
        v = v.split("://", 1)[1]
    v = v.split("/")[0]
    if "@" in v:
        v = v.rsplit("@", 1)[1]
    if ":" in v:
        v = v.split(":", 1)[0]
    return v.strip(".")


def trusted_domain():
    """priority: WAKE_TRUSTED_DOMAIN env, then the config file, then default.

    config file is ~/.config/wake-trigger/config.json, field
    "trusted_domain", e.g. {"trusted_domain": "example.com"}.
    a bad or missing config file just falls through to the default.
    """
    env_domain = normalize_domain(os.environ.get(TRUSTED_DOMAIN_ENV, ""))
    if env_domain:
        return env_domain
    try:
        path = os.path.expanduser(TRUSTED_DOMAIN_CONFIG)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                file_domain = normalize_domain(cfg.get("trusted_domain", ""))
                if file_domain:
                    return file_domain
    except Exception:
        pass
    return DEFAULT_TRUSTED_DOMAIN


def host_is_trusted(host, domain=None):
    """true iff host is the trusted domain or a subdomain of it.

    suffix check with a dot boundary, never a substring/contains check:
    evilcasuconsulto.click and casuconsulto.click.evil.com must both fail
    under the default domain. domain=None resolves the configured
    trusted domain (env, then config file, then default).
    """
    if not host:
        return False
    host = host.lower().strip(".")
    domain = normalize_domain(domain) if domain else trusted_domain()
    if not domain:
        return False
    return host == domain or host.endswith("." + domain)


def check_host_first(payload_url):
    """step 1. returns (host, error). error is None on success."""
    try:
        parsed = urlparse(payload_url)
    except Exception as exc:
        return None, "invalid payload_url: %s" % exc
    if parsed.scheme not in ("http", "https"):
        return None, "untrusted payload_url scheme: %r" % parsed.scheme
    host = (parsed.hostname or "").lower()
    domain = trusted_domain()
    if not host_is_trusted(host, domain):
        return host, "untrusted host: %r (must be %s or end with .%s)" % (host, domain, domain)
    return host, None


def run_openssl_sign(private_key, data_bytes):
    """ed25519-sign data_bytes with the private key via openssl pkeyutl -rawin.

    stdlib has no ed25519, hence the shell-out; pkeyutl needs a file of
    known size (-in), it cannot sign from stdin, so the message goes
    through a temp file that is always unlinked. raises RuntimeError on
    openssl failure. this is the only place the private key is read.
    """
    with tempfile.NamedTemporaryFile(delete=False) as msg_f:
        msg_f.write(data_bytes)
        msg_path = msg_f.name
    sig_path = msg_path + ".sig"
    try:
        result = subprocess.run(
            ["openssl", "pkeyutl", "-sign", "-inkey", private_key,
             "-rawin", "-in", msg_path, "-out", sig_path],
            capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError("openssl sign failed: %s" % result.stderr.strip())
        with open(sig_path, "rb") as f:
            return f.read()
    finally:
        for p in (msg_path, sig_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def run_openssl_verify(public_key, data_bytes, signature_bytes):
    """verify an ed25519 signature via openssl pkeyutl -verify -rawin.

    returns (ok, stderr). a bad signature is (False, ...), not an
    exception: rejection is a normal outcome of verification, and the
    caller turns it into a clean non-zero exit with no work done.
    """
    with tempfile.NamedTemporaryFile(delete=False) as msg_f:
        msg_f.write(data_bytes)
        msg_path = msg_f.name
    with tempfile.NamedTemporaryFile(delete=False) as sig_f:
        sig_f.write(signature_bytes)
        sig_path = sig_f.name
    try:
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", public_key,
             "-rawin", "-sigfile", sig_path, "-in", msg_path],
            capture_output=True, text=True)
        return result.returncode == 0, result.stderr.strip()
    finally:
        for p in (msg_path, sig_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def download_payload(payload_url):
    """step 2. returns (payload_bytes, error)."""
    cmd = ["curl", "--fail", "--silent", "--show-error", "--max-time", "10"]
    resolve = os.environ.get("WAKE_CURL_RESOLVE", "").strip()
    if resolve:
        # test mode only: the resolve maps a trusted hostname to
        # localhost, so bypass the egress proxy or it will try to fetch
        # the test hostname through the proxy and fail. production
        # downloads (no WAKE_CURL_RESOLVE) keep the normal proxy.
        cmd += ["--noproxy", "*", "--resolve", resolve]
    cmd.append(payload_url)
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        return None, "download failed: %s" % err
    return result.stdout, None


def load_manifest(arg):
    # path to a json file, or an inline json string
    """manifest from a json file path, or an inline json string.

    the manifest is the contract (inputs/outputs the job may touch) and
    lives in the signed event, not the payload, so tampering with it
    breaks the signature. raises on unreadable/invalid json.
    """
    if os.path.exists(arg):
        with open(arg, "r", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(arg)


def atomic_write_json(path, obj):
    """write json via temp file in the same dir, then rename into place.

    every spool write in this system is atomic for the same reason: a
    poller (hook, bridge, waiting script) must never read a half-written
    event or result.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.rename(tmp, path)


def cmd_sign(args):
    """publisher entry point: sign one event and drop it in the spool.

    validates the job type against the closed set and the manifest shape,
    and runs the host check at sign time too -- the publisher must not
    sign an untrusted payload url. the signature covers {id, type,
    timestamp, expires_at, manifest, payload_url}; the payload content
    itself is not signed, it is trusted by living on a trusted host.
    prints {"id", "path"} on stdout. returns 0 on success, 2 on any
    validation/signing failure (nothing written).
    """
    if args.type not in JOB_TYPES:
        eprint("error: unknown job type: %r (allowed: %s)" % (args.type, sorted(JOB_TYPES)))
        return 2
    try:
        manifest = load_manifest(args.manifest)
    except Exception as exc:
        eprint("error: bad manifest: %s" % exc)
        return 2
    if not isinstance(manifest, dict) or "inputs" not in manifest or "outputs" not in manifest:
        eprint("error: manifest must be an object with inputs and outputs lists")
        return 2
    if not isinstance(manifest["inputs"], list) or not isinstance(manifest["outputs"], list):
        eprint("error: manifest inputs and outputs must be lists")
        return 2
    if "origin" in manifest and not valid_origin(manifest["origin"]):
        eprint("error: manifest origin must be 1-64 chars of [A-Za-z0-9._-]")
        return 2
    if "chain" in manifest and not valid_chain(manifest["chain"]):
        eprint("error: manifest chain must be {id, turn, parent_id?, turn_cap?, started_at?, deadline_at?}")
        return 2

    # host check at sign time too — the publisher should not sign an
    # untrusted url. tests that need a bad-host event craft it by hand.
    _, host_err = check_host_first(args.payload_url)
    if host_err:
        eprint("error: %s" % host_err)
        return 2

    job_id = args.id or ("wt-%s-%s" % (fmt_time(now_utc()).replace(":", "").replace("-", "").replace("T", "-")[:15], uuid.uuid4().hex[:6]))
    if args.timestamp:
        ts = parse_time(args.timestamp)
    else:
        ts = now_utc()
    if args.expires_at:
        exp = parse_time(args.expires_at)
    else:
        exp = ts + timedelta(seconds=args.ttl_seconds)

    signed = {
        "id": job_id,
        "type": args.type,
        "timestamp": fmt_time(ts),
        "expires_at": fmt_time(exp),
        "manifest": manifest,
        "payload_url": args.payload_url,
    }
    try:
        sig_bytes = run_openssl_sign(args.private_key, canonical_json(signed))
    except Exception as exc:
        eprint("error: signing failed: %s" % exc)
        return 2
    event = dict(signed)
    event["signature"] = base64.b64encode(sig_bytes).decode("ascii")

    out_dir = os.path.expanduser(args.out_dir)
    out_path = os.path.join(out_dir, job_id + ".json")
    atomic_write_json(out_path, event)
    print(json.dumps({"id": job_id, "path": out_path}, sort_keys=True))
    return 0


def cmd_verify(args):
    """verifier entry point: prove an event is authentic, extract its payload.

    the step order is the security model (see module docstring / SPEC.md)
    and must not be reordered: host check before any download, then
    download (size-capped), signature, then type/time/expiry/replay.
    on success the id is recorded in seen-ids (unless --no-record, a
    test-only escape that bypasses replay protection -- the worker must
    never pass it) and the verified {id, type, manifest, payload,
    payload_url} is printed on stdout for the worker. note what this
    does not do: it does not sandbox the worker. it proves the message
    came from the key holder; the worker then acts on its own tools.
    returns 0 on success, 2 for an unreadable/incomplete event file,
    3 for any verification rejection.
    """
    try:
        with open(args.event, "r", encoding="utf-8") as f:
            event = json.load(f)
    except Exception as exc:
        eprint("error: cannot read event: %s" % exc)
        return 2
    for field in ("id", "type", "timestamp", "expires_at", "manifest", "payload_url", "signature"):
        if field not in event:
            eprint("error: missing field: %s" % field)
            return 2

    # step 1: host check FIRST, before any download.
    _, host_err = check_host_first(event["payload_url"])
    if host_err:
        eprint("error: %s" % host_err)
        return 3

    # step 2: download.
    payload_bytes, dl_err = download_payload(event["payload_url"])
    if dl_err:
        eprint("error: %s" % dl_err)
        return 3
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        eprint("error: payload too large: %d bytes (max %d)"
              % (len(payload_bytes), MAX_PAYLOAD_BYTES))
        return 3
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        eprint("error: payload is not valid json: %s" % exc)
        return 3

    # step 3: signature verify.
    signed = {
        "id": event["id"],
        "type": event["type"],
        "timestamp": event["timestamp"],
        "expires_at": event["expires_at"],
        "manifest": event["manifest"],
        "payload_url": event["payload_url"],
    }
    try:
        sig_bytes = base64.b64decode(event["signature"], validate=True)
    except Exception as exc:
        eprint("error: bad signature encoding: %s" % exc)
        return 3
    ok, openssl_err = run_openssl_verify(args.public_key, canonical_json(signed), sig_bytes)
    if not ok:
        eprint("error: bad signature: %s" % openssl_err)
        return 3

    # step 4: type, time, expiry, replay.
    if event["type"] not in JOB_TYPES:
        eprint("error: unknown job type: %r" % event["type"])
        return 3
    try:
        ts = parse_time(event["timestamp"])
        exp = parse_time(event["expires_at"])
    except Exception as exc:
        eprint("error: bad timestamp: %s" % exc)
        return 3
    now = now_utc()
    if (ts - now).total_seconds() > MAX_FUTURE_SKEW_SECONDS:
        eprint("error: timestamp too far in the future")
        return 3
    if exp <= now:
        eprint("error: event expired at %s" % event["expires_at"])
        return 3
    if ts >= exp:
        eprint("error: expires_at must be after timestamp")
        return 3
    if not isinstance(event["manifest"], dict) or "inputs" not in event["manifest"] or "outputs" not in event["manifest"]:
        eprint("error: manifest must have inputs and outputs")
        return 3
    if not isinstance(event["manifest"]["inputs"], list) or not isinstance(event["manifest"]["outputs"], list):
        eprint("error: manifest inputs and outputs must be lists")
        return 3
    if "origin" in event["manifest"] and not valid_origin(event["manifest"]["origin"]):
        eprint("error: manifest origin must be 1-64 chars of [A-Za-z0-9._-]")
        return 3
    if "chain" in event["manifest"] and not valid_chain(event["manifest"]["chain"]):
        eprint("error: manifest chain must be {id, turn, parent_id?, turn_cap?, started_at?, deadline_at?}")
        return 3

    state_dir = os.path.expanduser(args.state_dir)
    seen_path = os.path.join(state_dir, "seen-ids")
    seen = set()
    if os.path.exists(seen_path):
        with open(seen_path, "r", encoding="utf-8") as f:
            seen = {line.strip() for line in f if line.strip()}
    if event["id"] in seen:
        eprint("error: replay: id already seen: %s" % event["id"])
        return 3

    # step 5: record the id, then hand back verified payload + manifest.
    if args.record:
        os.makedirs(state_dir, exist_ok=True)
        with open(seen_path, "a", encoding="utf-8") as f:
            f.write(event["id"] + "\n")

    out = {
        "id": event["id"],
        "type": event["type"],
        "manifest": event["manifest"],
        "payload": payload,
        "payload_url": event["payload_url"],
    }
    print(json.dumps(out, sort_keys=True))
    return 0


def main():
    """cli entry point: sign | verify subcommands (see module docstring).

    key/state/out-dir defaults are filled in here rather than in the
    argparse defaults so --help stays honest about them being optional
    overrides. returns the subcommand's exit code.
    """
    parser = argparse.ArgumentParser(description="wake-trigger harness: sign + verify")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sign = sub.add_parser("sign", help="sign an event and write it to the spool")
    p_sign.add_argument("--type", required=True, help="job type, e.g. freeform")
    p_sign.add_argument("--manifest", required=True, help="path to manifest json, or inline json")
    p_sign.add_argument("--payload-url", required=True)
    p_sign.add_argument("--id", default=None)
    p_sign.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    p_sign.add_argument("--timestamp", default=None, help="override, for tests")
    p_sign.add_argument("--expires-at", default=None, help="override, for tests")
    p_sign.add_argument("--private-key", default=None)
    p_sign.add_argument("--out-dir", default=None)

    p_verify = sub.add_parser("verify", help="verify an event: host, download, signature, time, replay")
    p_verify.add_argument("--event", required=True)
    p_verify.add_argument("--public-key", default=None)
    p_verify.add_argument("--state-dir", default=None)
    p_verify.add_argument("--record", dest="record", action="store_true", default=True)
    p_verify.add_argument("--no-record", dest="record", action="store_false")

    args = parser.parse_args()
    if args.command == "sign":
        if args.private_key is None:
            args.private_key = default_private_key()
        if args.out_dir is None:
            args.out_dir = default_out_dir()
        return cmd_sign(args)
    if args.command == "verify":
        if args.public_key is None:
            args.public_key = default_public_key()
        if args.state_dir is None:
            args.state_dir = default_state_dir()
        return cmd_verify(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
